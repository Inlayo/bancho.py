from __future__ import annotations

import hashlib
import struct
from collections.abc import Awaitable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

import app.packets
from app.constants.gamemodes import GameMode
from app.objects.score import Score
from app.repositories.scores import ReplayHeader
from app.services.visibility import PlayerIdentity
from app.services.visibility import can_view_player

DATETIME_OFFSET = 0x89F7FF5F7B58000


class ScoreFetcher(Protocol):
    def __call__(self, score_id: int) -> Awaitable[Score | None]: ...


class ReplayHeaderFetcher(Protocol):
    def __call__(self, score_id: int) -> Awaitable[ReplayHeader | None]: ...


class OfficialReplayFetcher(Protocol):
    def __call__(self, score_id: int, ruleset: str) -> Awaitable[bytes | None]: ...


class ReplayViewScheduler(Protocol):
    def __call__(self, score: Score) -> None: ...


class ReplayResultCode(StrEnum):
    FOUND = "found"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class ReplayResult:
    code: ReplayResultCode
    path: Path | None = None


@dataclass(frozen=True)
class FullReplay:
    data: bytes
    filename: str


@dataclass(frozen=True)
class ReplayService:
    replays_path: Path
    fetch_score: ScoreFetcher
    fetch_replay_header: ReplayHeaderFetcher
    schedule_replay_view_increment: ReplayViewScheduler
    fetch_official_replay: OfficialReplayFetcher | None = None

    async def fetch_osu_global_replay(
        self,
        *,
        score_id: int,
        mode: int,
    ) -> bytes | None:
        if self.fetch_official_replay is None:
            return None
        ruleset = ("osu", "taiko", "fruits", "mania")[mode]
        osr_data = await self.fetch_official_replay(score_id, ruleset)
        if osr_data is None:
            return None
        return extract_osr_replay_data(osr_data)

    async def build_full_replay(
        self,
        score_id: int,
        *,
        viewer: PlayerIdentity | None,
    ) -> FullReplay | None:
        """Build a complete .osr file (headers + frames) for a score,
        as the osu! client exports them.

        Replays of hidden (restricted or unverified) players are only
        available to staff and to the players themselves."""
        replay_path = self.replays_path / f"{score_id}.osr"
        if not replay_path.exists():
            return None
        raw_replay_data = replay_path.read_bytes()

        row = await self.fetch_replay_header(score_id)
        if row is None:
            return None

        if not can_view_player(
            viewer=viewer,
            target_id=row.user_id,
            target_priv=row.user_priv,
        ):
            return None

        replay_md5 = hashlib.md5(
            "{}p{}o{}o{}t{}a{}r{}e{}y{}o{}u{}{}{}".format(
                row.n100 + row.n300,
                row.n50,
                row.ngeki,
                row.nkatu,
                row.nmiss,
                row.map_md5,
                row.max_combo,
                str(row.perfect == 1),
                row.username,
                row.score,
                0,  # TODO: rank
                row.mods,
                "True",  # TODO: ??
            ).encode(),
        ).hexdigest()

        replay_data = bytearray()
        replay_data += struct.pack(
            "<Bi",
            GameMode(row.mode).as_vanilla,
            20200207,
        )  # TODO: osuver
        replay_data += app.packets.write_string(row.map_md5)
        replay_data += app.packets.write_string(row.username)
        replay_data += app.packets.write_string(replay_md5)
        replay_data += struct.pack(
            "<hhhhhhihBi",
            row.n300,
            row.n100,
            row.n50,
            row.ngeki,
            row.nkatu,
            row.nmiss,
            row.score,
            row.max_combo,
            row.perfect,
            row.mods,
        )
        replay_data += b"\x00"  # TODO: hp graph
        timestamp = int(row.play_time.timestamp() * 1e7)
        replay_data += struct.pack("<q", timestamp + DATETIME_OFFSET)
        replay_data += struct.pack("<i", len(raw_replay_data))
        replay_data += raw_replay_data
        replay_data += struct.pack("<q", score_id)
        # NOTE: target practice sends extra mods, but
        # can't submit scores so should not be a problem.

        filename = (
            f"{row.username} - {row.artist} - {row.title} "
            f"[{row.version}] ({row.play_time:%Y-%m-%d}).osr"
        )
        return FullReplay(data=bytes(replay_data), filename=filename)

    async def fetch_raw_replay(
        self,
        score_id: int,
        *,
        viewer: PlayerIdentity | None,
    ) -> bytes | None:
        """Fetch a replay's raw frame data (no .osr headers), subject to
        the same visibility rules as full replays."""
        row = await self.fetch_replay_header(score_id)
        if row is None or not can_view_player(
            viewer=viewer,
            target_id=row.user_id,
            target_priv=row.user_priv,
        ):
            return None

        replay_path = self.replays_path / f"{score_id}.osr"
        if not replay_path.exists():
            return None
        return replay_path.read_bytes()

    async def fetch_replay_file(
        self,
        *,
        viewer: PlayerIdentity,
        score_id: int,
    ) -> ReplayResult:
        score = await self.fetch_score(score_id)
        if score is None:
            return ReplayResult(code=ReplayResultCode.NOT_FOUND)

        replay_path = self.replays_path / f"{score_id}.osr"
        if not replay_path.exists():
            return ReplayResult(code=ReplayResultCode.NOT_FOUND)

        player = score.player
        if player is not None and not can_view_player(
            viewer=viewer,
            target_id=player.id,
            target_priv=int(player.priv),
        ):
            return ReplayResult(code=ReplayResultCode.NOT_FOUND)

        if player is not None and viewer.id != player.id:
            self.schedule_replay_view_increment(score)

        return ReplayResult(code=ReplayResultCode.FOUND, path=replay_path)


def extract_osr_replay_data(osr_data: bytes) -> bytes | None:
    """Extract compressed replay frames from a downloaded .osr container."""
    offset = 5  # ruleset byte and client version

    def skip_osu_string(data: bytes, start: int) -> int | None:
        if start >= len(data):
            return None
        marker = data[start]
        if marker == 0:
            return start + 1
        if marker != 0x0B:
            return None
        pos = start + 1
        length = 0
        shift = 0
        while pos < len(data) and shift <= 28:
            byte = data[pos]
            pos += 1
            length |= (byte & 0x7F) << shift
            if not byte & 0x80:
                end = pos + length
                return end if end <= len(data) else None
            shift += 7
        return None

    for _ in range(3):
        next_offset = skip_osu_string(osr_data, offset)
        if next_offset is None:
            return None
        offset = next_offset

    # six hit counts, score, combo, perfect flag and mods
    offset += struct.calcsize("<hhhhhhihBi")
    next_offset = skip_osu_string(osr_data, offset)  # HP graph
    if next_offset is None:
        return None
    offset = next_offset + 8  # timestamp
    if offset + 4 > len(osr_data):
        return None
    replay_length = struct.unpack_from("<i", osr_data, offset)[0]
    offset += 4
    if replay_length <= 0 or offset + replay_length > len(osr_data):
        return None
    return osr_data[offset : offset + replay_length]
