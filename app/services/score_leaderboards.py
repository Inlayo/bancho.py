from __future__ import annotations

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
                global_scores = await self.fetch_osu_global_scores(
                    beatmap_id,
                    ruleset,
                )
                score_rows = [
                    self._deserialize_osu_global_score(score)
                    for score in global_scores[:50]
                ]
            except (OsuGlobalLeaderboardUnavailable, KeyError, TypeError, ValueError) as exc:
                log(
                    f"Could not load osu! global scores for beatmap {beatmap_id}: {exc}",
                    Ansi.LYELLOW,
                )
                raise OsuGlobalLeaderboardUnavailable(
                    f"Could not load osu! global scores for beatmap {beatmap_id}.",
                ) from exc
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

        personal_best_score_row = None
        if leaderboard_type == LeaderboardType.Friends:
            personal_best_score_row = (
                await self.scores.fetch_personal_best_leaderboard_score(
                    map_md5=map_md5,
                    mode=mode,
                    user_id=player.id,
                    scoring_metric="score",
                )
            )
            if personal_best_score_row is not None:
                # Reserve one of the 50 rows for the local PB.
                score_rows = score_rows[:49]
                score_rows.append(
                    BeatmapLeaderboardScoreRow(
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
                    ),
                )
                score_rows.sort(
                    key=lambda score_row: score_row.leaderboard_value,
                    reverse=True,
                )
                score_rows = score_rows[:50]

            # The local PB is represented in score_rows only if it made the
            # top 50. Do not also send it in the separate PB slot, which the
            # client displays as an extra score above the global listing.
            ranked_personal_best_score_row = None
        else:
            ranked_personal_best_score_row = None

        if not score_rows and ranked_personal_best_score_row is None:
            return LeaderboardScores(
                score_rows=[],
                personal_best_score_row=None,
            )

        if leaderboard_type != LeaderboardType.Friends:
            personal_best_score_row = (
                await self.scores.fetch_personal_best_leaderboard_score(
                    map_md5=map_md5,
                    mode=mode,
                    user_id=player.id,
                    scoring_metric=scoring_metric,
                )
            )
            ranked_personal_best_score_row: PersonalBestLeaderboardScoreListing | None = (
                None
            )
        if leaderboard_type != LeaderboardType.Friends and personal_best_score_row is not None:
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
    ) -> BeatmapLeaderboardScoreRow:
        statistics = score["statistics"]
        mods = score["mods"]
        mod_string = "".join(
            mod if isinstance(mod, str) else mod["acronym"]
            for mod in mods
        )
        user = score["user"]
        ended_at = datetime.fromisoformat(
            score["created_at"].replace("Z", "+00:00"),
        )
        if ended_at.tzinfo is None:
            ended_at = ended_at.replace(tzinfo=timezone.utc)

        return BeatmapLeaderboardScoreRow(
            id=int(score.get("legacy_score_id") or score["id"]),
            leaderboard_value=int(
                score.get("score", score.get("legacy_total_score", 0)),
            ),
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
        )
