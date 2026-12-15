from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone
from typing import Any

from app.constants.leaderboard_types import LeaderboardType
from app.constants.mods import Mods
from app.constants.scoring_metrics import ScoringMetric
from app.logging import Ansi
from app.logging import log
from app.objects.player import Player
from app.repositories.scores import BeatmapLeaderboardScoreRow
from app.repositories.scores import PersonalBestLeaderboardScoreRow
from app.repositories.scores import ScoresRepository
from app.services.score_ids import encode_osu_global_score_id


@dataclass(frozen=True)
class PersonalBestLeaderboardScoreListing:
    id: int
    leaderboard_value: int | float
    max_combo: int
    n50: int
    n100: int
    n300: int
    nmiss: int
    nkatu: int
    ngeki: int
    perfect: int
    mods: int
    time: int
    rank: int


@dataclass(frozen=True)
class LeaderboardScores:
    score_rows: list[BeatmapLeaderboardScoreRow]
    personal_best_score_row: PersonalBestLeaderboardScoreListing | None


class OsuGlobalLeaderboardUnavailable(Exception):
    """The official osu! global beatmap leaderboard could not be fetched."""


@dataclass(frozen=True)
class ScoreLeaderboardsService:
    scores: ScoresRepository
    fetch_osu_global_scores: Callable[
        [int, str],
        Awaitable[list[dict[str, Any]]],
    ] | None = None

    async def fetch_leaderboard_scores(
        self,
        *,
        leaderboard_type: LeaderboardType | int,
        map_md5: str,
        mode: int,
        beatmap_id: int,
        mods: Mods,
        player: Player,
        scoring_metric: ScoringMetric,
    ) -> LeaderboardScores:
        mods_filter = mods.value if leaderboard_type == LeaderboardType.Mods else None
        friend_ids = None
        country = (
            player.geoloc["country"]["acronym"]
            if leaderboard_type == LeaderboardType.Country
            else None
        )

        if leaderboard_type == LeaderboardType.Friends:
            try:
                if self.fetch_osu_global_scores is None:
                    raise OsuGlobalLeaderboardUnavailable
                ruleset = ("osu", "taiko", "fruits", "mania")[mode % 4]
                global_scores, personal_best_score_row = await asyncio.gather(
                    self.fetch_osu_global_scores(beatmap_id, ruleset),
                    self.scores.fetch_personal_best_leaderboard_score(
                        map_md5=map_md5,
                        mode=mode,
                        user_id=player.id,
                        scoring_metric=scoring_metric,
                    ),
                )
                score_rows = [
                    self._deserialize_osu_global_score(
                        score,
                        scoring_metric=scoring_metric,
                    )
                    for score in global_scores
                ]
                score_rows.sort(
                    key=lambda row: row.leaderboard_value,
                    reverse=True,
                )
            except (OsuGlobalLeaderboardUnavailable, KeyError, TypeError, ValueError) as exc:
                log(
                    f"Could not load osu! global scores for beatmap {beatmap_id}: {exc}",
                    Ansi.LYELLOW,
                )
                # Keep the Friends tab a valid, empty osu.ppy.sh leaderboard
                # when the official API is unavailable. Never substitute
                # local server scores for this leaderboard type.
                score_rows = []
                personal_best_score_row = None
        else:
            score_rows = list(
                await self.scores.fetch_beatmap_leaderboard_scores(
                    map_md5=map_md5,
                    mode=mode,
                    user_id=player.id,
                    scoring_metric=scoring_metric,
                    mods=mods_filter,
                    friend_ids=friend_ids,
                    country=country,
                ),
            )

        ranked_personal_best_score_row = None

        if leaderboard_type != LeaderboardType.Friends:
            personal_best_score_row = (
                await self.scores.fetch_personal_best_leaderboard_score(
                    map_md5=map_md5,
                    mode=mode,
                    user_id=player.id,
                    scoring_metric=scoring_metric,
                )
            )

        if leaderboard_type == LeaderboardType.Friends:
            if personal_best_score_row is not None:
                rank = sum(
                    row.leaderboard_value > personal_best_score_row.leaderboard_value
                    for row in score_rows
                ) + 1
                if rank <= 50:
                    ranked_personal_best_score_row = PersonalBestLeaderboardScoreListing(
                        id=personal_best_score_row.id,
                        leaderboard_value=personal_best_score_row.leaderboard_value,
                        max_combo=personal_best_score_row.max_combo,
                        n50=personal_best_score_row.n50,
                        n100=personal_best_score_row.n100,
                        n300=personal_best_score_row.n300,
                        nmiss=personal_best_score_row.nmiss,
                        nkatu=personal_best_score_row.nkatu,
                        ngeki=personal_best_score_row.ngeki,
                        perfect=personal_best_score_row.perfect,
                        mods=personal_best_score_row.mods,
                        time=personal_best_score_row.time,
                        rank=rank,
                    )
                    own_score_row = BeatmapLeaderboardScoreRow(
                        id=personal_best_score_row.id,
                        leaderboard_value=personal_best_score_row.leaderboard_value,
                        max_combo=personal_best_score_row.max_combo,
                        n50=personal_best_score_row.n50,
                        n100=personal_best_score_row.n100,
                        n300=personal_best_score_row.n300,
                        nmiss=personal_best_score_row.nmiss,
                        nkatu=personal_best_score_row.nkatu,
                        ngeki=personal_best_score_row.ngeki,
                        perfect=personal_best_score_row.perfect,
                        mods=personal_best_score_row.mods,
                        time=personal_best_score_row.time,
                        userid=player.id,
                        name=player.name,
                    )
                    score_rows.insert(rank - 1, own_score_row)
                    score_rows = score_rows[:50]
                else:
                    # Stable derives the displayed personal-best placement
                    # from this special row and appends it as #51 even when
                    # rank=0. Omit the row outside the top 50 so the client
                    # reports 0 of 0 rather than inventing a 51st place.
                    ranked_personal_best_score_row = None
            else:
                score_rows = score_rows[:50]
            score_rows = score_rows[:50]
        else:
            ranked_personal_best_score_row: PersonalBestLeaderboardScoreListing | None = (
                None
            )
            if personal_best_score_row is not None:
                rank = await self.scores.fetch_personal_best_leaderboard_rank(
                    map_md5=map_md5,
                    mode=mode,
                    scoring_metric=scoring_metric,
                    score=personal_best_score_row.leaderboard_value,
                )
                ranked_personal_best_score_row = PersonalBestLeaderboardScoreListing(
                    id=personal_best_score_row.id,
                    leaderboard_value=personal_best_score_row.leaderboard_value,
                    max_combo=personal_best_score_row.max_combo,
                    n50=personal_best_score_row.n50,
                    n100=personal_best_score_row.n100,
                    n300=personal_best_score_row.n300,
                    nmiss=personal_best_score_row.nmiss,
                    nkatu=personal_best_score_row.nkatu,
                    ngeki=personal_best_score_row.ngeki,
                    perfect=personal_best_score_row.perfect,
                    mods=personal_best_score_row.mods,
                    time=personal_best_score_row.time,
                    rank=rank,
                )

        return LeaderboardScores(
            score_rows=score_rows,
            personal_best_score_row=ranked_personal_best_score_row,
        )

    @staticmethod
    def _deserialize_osu_global_score(
        score: dict[str, Any],
        *,
        scoring_metric: ScoringMetric = "score",
    ) -> BeatmapLeaderboardScoreRow:
        statistics = score["statistics"]
        mods = score["mods"]
        mod_string = "".join(
            mod if isinstance(mod, str) else mod["acronym"]
            for mod in mods
        )
        user = score["user"]
        replay_value = score.get("replay", False)
        replay_available = (
            replay_value.strip().lower() in {"1", "true", "yes"}
            if isinstance(replay_value, str)
            else bool(replay_value)
        )
        ended_at = datetime.fromisoformat(
            score["created_at"].replace("Z", "+00:00"),
        )
        if ended_at.tzinfo is None:
            ended_at = ended_at.replace(tzinfo=timezone.utc)

        leaderboard_value: int | float = int(
            score.get("score", score.get("legacy_total_score", 0)),
        )
        if scoring_metric == "pp":
            leaderboard_value = float(score.get("pp") or 0.0)

        return BeatmapLeaderboardScoreRow(
            id=encode_osu_global_score_id(
                int(score.get("legacy_score_id") or score["id"]),
            ),
            leaderboard_value=leaderboard_value,
            max_combo=int(score["max_combo"]),
            n50=int(statistics.get("count_50") or 0),
            n100=int(statistics.get("count_100") or 0),
            n300=int(statistics.get("count_300") or 0),
            nmiss=int(statistics.get("count_miss") or 0),
            nkatu=int(statistics.get("count_katu") or 0),
            ngeki=int(statistics.get("count_geki") or 0),
            perfect=int(score.get("perfect", score.get("legacy_perfect", False))),
            mods=int(Mods.from_modstr(mod_string)),
            time=int(ended_at.timestamp()),
            userid=int(score["user_id"]),
            name=str(user["username"]),
            replay_available=replay_available,
        )
