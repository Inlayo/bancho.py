from __future__ import annotations

from collections import OrderedDict
from collections.abc import MutableMapping
from collections.abc import MutableSet
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.objects.beatmap import Beatmap
    from app.objects.beatmap import BeatmapSet


bcrypt: OrderedDict[bytes, bytes] = OrderedDict()  # {bcrypt: md5, ...}
beatmap: OrderedDict[str | int, Beatmap] = OrderedDict()  # {md5: map, id: map, ...}
beatmapset: OrderedDict[int, BeatmapSet] = OrderedDict()  # {bsid: map_set}
direct_search_cursors: dict[tuple[str, int, int, str], dict[int, str]] = {}
osu_api_v2_access_token: str | None = None
osu_api_v2_token_expires_at = 0.0
unsubmitted: set[str] = set()  # {md5, ...}
needs_update: set[str] = set()  # {md5, ...}

MAX_PASSWORD_CACHE_ENTRIES = 4096
MAX_MAP_MD5_CACHE_ENTRIES = 8192


def cache_password(
    password_cache: MutableMapping[bytes, bytes],
    password_hash: bytes,
    password_md5: bytes,
) -> None:
    """Remember password checks without allowing account churn to grow RAM forever."""
    password_cache[password_hash] = password_md5
    if isinstance(password_cache, OrderedDict):
        password_cache.move_to_end(password_hash)
        while len(password_cache) > MAX_PASSWORD_CACHE_ENTRIES:
            password_cache.popitem(last=False)
    else:
        while len(password_cache) > MAX_PASSWORD_CACHE_ENTRIES:
            password_cache.pop(next(iter(password_cache)))


def cache_map_md5(map_cache: MutableSet[str], map_md5: str) -> None:
    """Bound process-lifetime sets used to avoid repeating map lookups."""
    if map_md5 in map_cache:
        return
    if len(map_cache) >= MAX_MAP_MD5_CACHE_ENTRIES:
        map_cache.pop()
    map_cache.add(map_md5)
