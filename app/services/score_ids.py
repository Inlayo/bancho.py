"""Synthetic score IDs used to route official osu! scores to their replay source."""

from __future__ import annotations

OSU_GLOBAL_SCORE_ID_PREFIX = 1 << 62
_OSU_GLOBAL_SCORE_ID_MASK = OSU_GLOBAL_SCORE_ID_PREFIX - 1
_MAX_SIGNED_INT64 = (1 << 63) - 1


def encode_osu_global_score_id(score_id: int) -> int:
    if not 0 <= score_id <= _OSU_GLOBAL_SCORE_ID_MASK:
        raise ValueError("osu! global score ID is out of range")
    return OSU_GLOBAL_SCORE_ID_PREFIX | score_id


def decode_osu_global_score_id(score_id: int) -> int | None:
    if not OSU_GLOBAL_SCORE_ID_PREFIX <= score_id <= _MAX_SIGNED_INT64:
        return None
    return score_id & _OSU_GLOBAL_SCORE_ID_MASK
