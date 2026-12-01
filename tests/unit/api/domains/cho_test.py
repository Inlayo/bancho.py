from __future__ import annotations

import asyncio
import re
from datetime import date
from ipaddress import IPv4Address
from typing import cast

import httpx
import pytest

from app.api.domains import cho
from app.constants.privileges import Privileges
from app.objects.beatmap import Beatmap
from app.objects.player import WINE_ADAPTER_SENTINEL
from app.objects.player import ClientDetails
from app.objects.player import OsuStream
from app.objects.player import OsuVersion
from app.objects.player import Player
from app.packets import MultiplayerMatch


def _np_match(beatmap_id: int) -> re.Match[str]:
    message = (
        "\x01ACTION is playing "
        f"[https://osu.ppy.sh/beatmapsets/1#osu/{beatmap_id} Artist - Title]\x01"
    )
    match = cho.NOW_PLAYING_RGX.match(message)
    assert match is not None
    return match


@pytest.mark.asyncio
async def test_latest_np_replaces_map_even_if_older_lookup_finishes_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_lookup_started = asyncio.Event()
    finish_first_lookup = asyncio.Event()
    first_map = cast(Beatmap, object())
    second_map = cast(Beatmap, object())

    async def fake_from_bid(cls: type[Beatmap], beatmap_id: int) -> Beatmap:
        if beatmap_id == 101:
            first_lookup_started.set()
            await finish_first_lookup.wait()
            return first_map
        return second_map

    monkeypatch.setattr(Beatmap, "from_bid", classmethod(fake_from_bid))

    player = Player(
        id=3,
        name="test player",
        priv=Privileges.UNRESTRICTED | Privileges.VERIFIED,
        pw_bcrypt=None,
        token=Player.generate_token(),
    )
    first_request = asyncio.create_task(
        cho._update_last_np(player, _np_match(101)),
    )
    await first_lookup_started.wait()
    assert player.last_np is not None
    assert player.last_np["bid"] == 101

    is_current, updated_map = await cho._update_last_np(player, _np_match(202))
    assert is_current
    assert updated_map is second_map
    assert player.last_np is not None
    assert player.last_np["bid"] == 202
    assert player.last_np["bmap"] is second_map

    finish_first_lookup.set()
    assert await first_request == (False, None)
    assert player.last_np["bmap"] is second_map


def test_parse_login_data_handles_protocol_trailing_newline() -> None:
    login_data = (
        b"cmyui\n"
        b"password-md5\n"
        b"b20230814.2cuttingedge|-5|1|"
        b"osu-path.adapt:1.2.3.:adapters:uninstall:disk:|1\n"
    )

    parsed = cho.parse_login_data(login_data)

    assert parsed == {
        "username": "cmyui",
        "password_md5": b"password-md5",
        "osu_version": "b20230814.2cuttingedge",
        "utc_offset": -5,
        "display_city": True,
        "pm_private": True,
        "osu_path_md5": "osu-path.adapt",
        "adapters_str": "1.2.3.",
        "adapters_md5": "adapters",
        "uninstall_md5": "uninstall",
        "disk_signature_md5": "disk",
    }


@pytest.mark.parametrize(
    ("raw_version", "expected_date", "expected_revision", "expected_stream"),
    [
        ("b20230814", date(2023, 8, 14), None, OsuStream.STABLE),
        ("b20230814.2cuttingedge", date(2023, 8, 14), 2, OsuStream.CUTTINGEDGE),
        ("b20230814beta", date(2023, 8, 14), None, OsuStream.BETA),
    ],
)
def test_parse_osu_version_string(
    raw_version: str,
    expected_date: date,
    expected_revision: int | None,
    expected_stream: OsuStream,
) -> None:
    parsed = cho.parse_osu_version_string(raw_version)

    assert parsed is not None
    assert parsed.date == expected_date
    assert parsed.revision == expected_revision
    assert parsed.stream is expected_stream


def test_parse_osu_version_string_rejects_invalid_versions() -> None:
    assert cho.parse_osu_version_string("definitely-not-osu") is None


@pytest.mark.asyncio
async def test_allowed_client_versions_fail_open_on_upstream_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    log_messages: list[str] = []

    class _TimeoutHttpClient:
        async def get(self, url: str, **kwargs: object) -> httpx.Response:
            calls.append((url, kwargs))
            raise httpx.ConnectTimeout("upstream connection timed out")

    monkeypatch.setattr(cho.services, "http_client", _TimeoutHttpClient())
    monkeypatch.setattr(
        cho,
        "log",
        lambda message, *args, **kwargs: log_messages.append(message),
    )

    versions = await cho.get_allowed_client_versions(OsuStream.STABLE)

    assert versions is None
    assert calls == [
        (
            cho.OSU_API_V2_CHANGELOG_URL,
            {"params": {"stream": "stable40"}, "timeout": 5.0},
        ),
    ]
    assert log_messages == [
        "Could not check osu! client versions for stable40; "
        "allowing the client to connect: "
        "upstream connection timed out",
    ]


def test_parse_adapters_string() -> None:
    adapters, running_under_wine = cho.parse_adapters_string("1.2.3.")

    assert adapters == ["1", "2", "3"]
    assert running_under_wine is False


def test_parse_adapters_string_detects_wine() -> None:
    adapters, running_under_wine = cho.parse_adapters_string(WINE_ADAPTER_SENTINEL)

    assert adapters == [WINE_ADAPTER_SENTINEL]
    assert running_under_wine is True


def test_parse_adapters_string_rejects_non_wine_without_trailing_delimiter() -> None:
    with pytest.raises(ValueError):
        cho.parse_adapters_string("1.2.3")


def test_client_details_client_hash_preserves_wine_adapter_sentinel() -> None:
    client_details = ClientDetails(
        osu_version=OsuVersion(
            date=date(2026, 6, 22),
            revision=None,
            stream=OsuStream.STABLE,
        ),
        osu_path_md5="osu-path",
        adapters=[WINE_ADAPTER_SENTINEL],
        adapters_md5="adapters",
        uninstall_md5="uninstall",
        disk_signature_md5="disk",
        ip=IPv4Address("127.0.0.1"),
    )

    assert (
        client_details.client_hash
        == "osu-path:runningunderwine:adapters:uninstall:disk:"
    )


def test_validate_match_data_accepts_expected_host_and_reasonable_name() -> None:
    match_data = MultiplayerMatch()
    match_data.host_id = 32
    match_data.name = "friendly lobby"

    assert cho.validate_match_data(match_data, expected_host_id=32) is True


@pytest.mark.parametrize(
    ("host_id", "name", "expected_host_id"),
    [
        (99, "friendly lobby", 32),
        (32, "x" * (cho.MAX_MATCH_NAME_LENGTH + 1), 32),
    ],
)
def test_validate_match_data_rejects_untrusted_fields(
    host_id: int,
    name: str,
    expected_host_id: int,
) -> None:
    match_data = MultiplayerMatch()
    match_data.host_id = host_id
    match_data.name = name

    assert cho.validate_match_data(match_data, expected_host_id) is False
