from __future__ import annotations

import time
from collections import Counter
from datetime import datetime
from datetime import timedelta
from typing import Annotated
from typing import Literal

from fastapi import APIRouter
from fastapi import Depends
from fastapi import status
from fastapi.param_functions import Query
from pydantic import BaseModel
from pydantic import Field

import app.packets
import app.settings
import app.state
import app.state.cache
from app.api import dependencies as api_dependencies
from app.api.v2.common import actors
from app.api.v2.common import responses
from app.api.v2.common.parameters import GameModeParam
from app.api.v2.common.responses import Failure
from app.api.v2.common.responses import Success
from app.api.v2.models.scores import ScoreDetail
from app.constants.beatmap_statuses import RankedStatus
from app.constants.gamemodes import GameMode
from app.constants.privileges import Privileges
from app.constants.privileges import describe_privileges
from app.constants.score_statuses import SubmissionStatus
from app.discord import format_audit_event
from app.discord import send_audit_log
from app.objects.beatmap import Beatmap
from app.objects.player import Player
from app.repositories.map_requests import MapRequestsRepository
from app.repositories.maps import Map
from app.repositories.maps import MapsRepository
from app.repositories.scores import ScoresRepository
from app.repositories.stats import StatsRepository
from app.repositories.users import User
from app.repositories.users import UsersRepository
from app.services.email_auth import EmailAuthService

router = APIRouter()

MANAGED_ROLE_PRIVILEGES = (
    Privileges.WHITELISTED
    | Privileges.SUPPORTER
    | Privileges.PREMIUM
    | Privileges.ALUMNI
    | Privileges.TOURNEY_MANAGER
    | Privileges.NOMINATOR
    | Privileges.MODERATOR
    | Privileges.ADMINISTRATOR
    | Privileges.DEVELOPER
)
BASE_PRIVILEGES = Privileges.UNRESTRICTED | Privileges.VERIFIED
TOP_PLAY_PERIODS = {
    "1h": timedelta(hours=1),
    "1d": timedelta(days=1),
    "1w": timedelta(weeks=1),
    "1m": timedelta(days=30),
    "3m": timedelta(days=90),
}


class UpdatePrivilegesRequest(BaseModel):
    privileges: int = Field(ge=0)


class RestrictionRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class SilenceRequest(RestrictionRequest):
    duration_hours: int = Field(ge=1, le=720)


class UserMemoRequest(BaseModel):
    memo: str | None = Field(default=None, max_length=2000)


class AdminAlertRequest(BaseModel):
    message: str = Field(min_length=1, max_length=500)


class SupporterGrantRequest(BaseModel):
    duration_days: int = Field(ge=1, le=365)


class WipeScoresRequest(BaseModel):
    mode: int | None = None


class UpdateMapStatusRequest(BaseModel):
    status: int
    scope: Literal["map", "set"] = "map"


def _require_admin(actor: User | None) -> Failure | None:
    if actor is None:
        return responses.failure(
            message="Authentication required.",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    if not actor.priv & Privileges.ADMINISTRATOR.value:
        return responses.failure(
            message="Administrator access required.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    return None


async def _load_target_player(user_id: int) -> Player | None:
    return await app.state.sessions.players.from_cache_or_sql(id=user_id)


async def _load_admin_map(
    map_id: int,
    maps: MapsRepository,
) -> Map | None:
    if app.state.cache.beatmap.get(map_id) is None:
        await Beatmap.from_bid(map_id)

    return await maps.fetch_one(id=map_id)


def _can_manage_target(actor: User, target_privileges: int) -> bool:
    return (
        actor.priv & Privileges.DEVELOPER.value != 0
        or target_privileges & int(Privileges.STAFF) == 0
    )


@router.get("/admin/top-plays")
async def get_admin_top_plays(
    *,
    mode: GameModeParam = Query(0),
    mods: int | None = Query(None, ge=0, le=2_147_483_647),
    period: Literal["1h", "1d", "1w", "1m", "3m"] = Query("1d"),
    limit: int = Query(10, ge=1, le=50),
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
    scores: Annotated[
        ScoresRepository,
        Depends(api_dependencies.get_scores_repository),
    ],
) -> Success[list[ScoreDetail]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied

    rows = await scores.fetch_top_play_rows(
        mode=int(GameMode(mode)),
        mods=mods,
        limit=limit,
        map_statuses=[
            RankedStatus.Ranked.value,
            RankedStatus.Approved.value,
        ],
        minimum_pp=0,
        include_hidden_players=False,
        always_visible_player_id=None,
        since=datetime.now() - TOP_PLAY_PERIODS[period],
    )
    result = [ScoreDetail.model_validate(row) for row in rows]
    return responses.success(
        result,
        meta={
            "mode": mode,
            "mods": mods,
            "period": period,
            "limit": limit,
            "total": len(result),
        },
    )


@router.get("/admin/recent-plays")
async def get_admin_recent_plays(
    *,
    mode: GameModeParam | None = Query(None),
    period: Literal["1h", "1d", "1w", "1m", "3m"] = Query("1d"),
    limit: int = Query(20, ge=1, le=50),
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
    scores: Annotated[
        ScoresRepository,
        Depends(api_dependencies.get_scores_repository),
    ],
) -> Success[list[ScoreDetail]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied

    rows = await scores.fetch_recent_play_rows(
        mode=int(GameMode(mode)) if mode is not None else None,
        limit=limit,
        since=datetime.now() - TOP_PLAY_PERIODS[period],
        include_hidden_players=False,
    )
    result = [ScoreDetail.model_validate(row) for row in rows]
    return responses.success(
        result,
        meta={
            "mode": mode,
            "period": period,
            "limit": limit,
            "total": len(result),
        },
    )


@router.get("/admin/users")
async def search_admin_users(
    *,
    query: str | None = Query(None, min_length=1, max_length=32),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    include_hidden: bool = True,
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
    users: Annotated[
        UsersRepository,
        Depends(api_dependencies.get_users_repository),
    ],
) -> Success[list[dict[str, int | str]]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied

    users_found = await users.fetch_many(
        name=query,
        page=page,
        page_size=page_size,
        include_hidden=include_hidden,
    )
    return responses.success(
        [
            {
                "id": user.id,
                "name": user.name,
                "priv": user.priv,
                "country": user.country,
                "latest_activity": user.latest_activity,
            }
            for user in users_found
        ],
        meta={"total": len(users_found)},
    )


@router.get("/admin/users/{user_id}")
async def get_admin_user(
    user_id: int,
    *,
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
    users: Annotated[
        UsersRepository,
        Depends(api_dependencies.get_users_repository),
    ],
    stats: Annotated[
        StatsRepository,
        Depends(api_dependencies.get_stats_repository),
    ],
) -> Success[dict[str, object]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied

    user = await users.fetch_one(id=user_id, include_email=True)
    if user is None:
        return responses.failure(
            message="Player not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    user_stats = await stats.fetch_many(player_id=user_id)
    return responses.success(
        {
            "id": user.id,
            "name": user.name,
            "priv": user.priv,
            "country": user.country,
            "creation_time": user.creation_time,
            "latest_activity": user.latest_activity,
            "donor_end": user.donor_end,
            "silence_end": user.silence_end,
            "email_available": bool(user.email),
            "admin_note": user.admin_note,
            "stats": user_stats,
        },
    )


@router.post("/admin/users/{user_id}/silence")
async def silence_admin_user(
    user_id: int,
    args: SilenceRequest,
    *,
    actor: Annotated[User | None, Depends(actors.get_optional_actor)],
) -> Success[dict[str, int | str]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied
    assert actor is not None
    if user_id == actor.id:
        return responses.failure(
            message="You cannot silence your own account.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    target = await _load_target_player(user_id)
    if target is None or target.is_bot_client:
        return responses.failure(
            message="Player not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not _can_manage_target(actor, int(target.priv)):
        return responses.failure(
            message="Only developers can manage staff accounts.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    admin = await _load_target_player(actor.id)
    if admin is None:
        return responses.failure(
            message="Administrator account could not be loaded.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    reason = args.reason.strip()
    if len(reason) < 3:
        return responses.failure(
            message="Reason must contain at least 3 characters.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    duration = args.duration_hours * 3600
    await target.silence(admin=admin, duration=duration, reason=reason)
    return responses.success({"id": target.id, "silence_end": target.silence_end})


@router.post("/admin/users/{user_id}/unsilence")
async def unsilence_admin_user(
    user_id: int,
    args: RestrictionRequest,
    *,
    actor: Annotated[User | None, Depends(actors.get_optional_actor)],
) -> Success[dict[str, int | str]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied
    assert actor is not None
    if user_id == actor.id:
        return responses.failure(
            message="You cannot change your own silence status.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    target = await _load_target_player(user_id)
    if target is None or target.is_bot_client:
        return responses.failure(
            message="Player not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not _can_manage_target(actor, int(target.priv)):
        return responses.failure(
            message="Only developers can manage staff accounts.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    if not target.silenced:
        return responses.failure(
            message="Player is not silenced.",
            status_code=status.HTTP_409_CONFLICT,
        )
    admin = await _load_target_player(actor.id)
    if admin is None:
        return responses.failure(
            message="Administrator account could not be loaded.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    reason = args.reason.strip()
    if len(reason) < 3:
        return responses.failure(
            message="Reason must contain at least 3 characters.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    await target.unsilence(admin=admin, reason=reason)
    return responses.success({"id": target.id, "silence_end": target.silence_end})


@router.post("/admin/alerts")
async def send_admin_alert(
    args: AdminAlertRequest,
    *,
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
) -> Success[dict[str, int]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied
    assert actor is not None

    message = args.message.strip()
    if not message or "\n" in message or "\r" in message:
        return responses.failure(
            message="Alert must contain 1-500 characters on one line.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    recipient_count = sum(
        1
        for player in app.state.sessions.players
        if player.is_online and not player.is_bot_client
    )
    app.state.sessions.players.enqueue(app.packets.notification(message))
    send_audit_log(
        format_audit_event(
            "Server alert sent",
            actor=f"{actor.name} (id: {actor.id})",
            recipients=str(recipient_count),
            message=message,
        ),
        category="admin",
    )
    return responses.success({"recipients": recipient_count})


@router.post("/admin/users/{user_id}/alert")
async def send_admin_user_alert(
    user_id: int,
    args: AdminAlertRequest,
    *,
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
) -> Success[dict[str, int | str]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied
    assert actor is not None

    message = args.message.strip()
    if not message or "\n" in message or "\r" in message:
        return responses.failure(
            message="Alert must contain 1-500 characters on one line.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    target = app.state.sessions.players.get(id=user_id)
    if target is None or target.is_bot_client:
        return responses.failure(
            message="Player must be online to receive an alert.",
            status_code=status.HTTP_409_CONFLICT,
        )

    target.enqueue(app.packets.notification(message))
    send_audit_log(
        format_audit_event(
            "Player alert sent",
            actor=f"{actor.name} (id: {actor.id})",
            target=f"{target.name} (id: {target.id})",
            message=message,
        ),
        category="admin",
    )
    return responses.success({"id": target.id, "name": target.name})


@router.post("/admin/users/{user_id}/password-reset")
async def send_admin_password_reset(
    user_id: int,
    *,
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
    users: Annotated[
        UsersRepository,
        Depends(api_dependencies.get_users_repository),
    ],
    email_auth_service: Annotated[
        EmailAuthService,
        Depends(api_dependencies.get_email_auth_service),
    ],
) -> Success[dict[str, int | str]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied
    assert actor is not None

    target = await users.fetch_one(id=user_id, include_email=True)
    if target is None:
        return responses.failure(
            message="Player not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not _can_manage_target(actor, target.priv):
        return responses.failure(
            message="Only developers can manage staff accounts.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    if not target.email:
        return responses.failure(
            message="Player has no email address.",
            status_code=status.HTTP_409_CONFLICT,
        )

    try:
        await email_auth_service.send_password_reset(target.email)
    except RuntimeError:
        return responses.failure(
            message="Password reset email could not be sent.",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    send_audit_log(
        format_audit_event(
            "Password reset email requested by administrator",
            actor=f"{actor.name} (id: {actor.id})",
            target=f"{target.name} (id: {target.id})",
        ),
        category="admin",
    )
    return responses.success({"id": target.id, "status": "sent"})


@router.post("/admin/users/{user_id}/supporter")
async def grant_admin_user_supporter(
    user_id: int,
    args: SupporterGrantRequest,
    *,
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
    users: Annotated[
        UsersRepository,
        Depends(api_dependencies.get_users_repository),
    ],
) -> Success[dict[str, int | str]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied
    assert actor is not None

    target = await _load_target_player(user_id)
    if target is None or target.is_bot_client:
        return responses.failure(
            message="Player not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not _can_manage_target(actor, int(target.priv)):
        return responses.failure(
            message="Only developers can manage staff accounts.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    now = int(time.time())
    donor_end = max(now, target.donor_end) + args.duration_days * 86_400
    target.donor_end = donor_end
    await users.partial_update(id=target.id, donor_end=donor_end)
    await target.add_privs(Privileges.SUPPORTER)
    send_audit_log(
        format_audit_event(
            "Supporter status granted",
            actor=f"{actor.name} (id: {actor.id})",
            target=f"{target.name} (id: {target.id})",
            duration_days=args.duration_days,
            donor_end=donor_end,
        ),
        category="admin",
    )
    return responses.success(
        {"id": target.id, "donor_end": donor_end},
    )


@router.put("/admin/users/{user_id}/memo")
async def update_admin_user_memo(
    user_id: int,
    args: UserMemoRequest,
    *,
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
    users: Annotated[
        UsersRepository,
        Depends(api_dependencies.get_users_repository),
    ],
) -> Success[dict[str, int | str | None]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied
    assert actor is not None

    user = await users.fetch_one(id=user_id)
    if user is None:
        return responses.failure(
            message="Player not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    memo = args.memo.strip() if args.memo is not None else None
    updated_user = await users.partial_update(
        id=user_id,
        admin_note=memo if memo else None,
    )
    if updated_user is None:
        return responses.failure(
            message="Player not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    send_audit_log(
        format_audit_event(
            "User memo updated",
            actor=f"{actor.name} (id: {actor.id})",
            target=f"{user.name} (id: {user.id})",
            note=(updated_user.admin_note or "-"),
        ),
        category="admin",
    )

    return responses.success(
        {
            "id": updated_user.id,
            "memo": updated_user.admin_note,
        },
    )


@router.patch("/admin/users/{user_id}/privileges")
async def update_admin_user_privileges(
    user_id: int,
    args: UpdatePrivilegesRequest,
    *,
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
) -> Success[dict[str, int]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied
    assert actor is not None

    if args.privileges & ~int(MANAGED_ROLE_PRIVILEGES):
        return responses.failure(
            message="Invalid privilege bits.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if user_id == actor.id:
        return responses.failure(
            message="You cannot change your own privileges.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    target = await _load_target_player(user_id)
    if target is None or target.is_bot_client:
        return responses.failure(
            message="Player not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not _can_manage_target(actor, int(target.priv)):
        return responses.failure(
            message="Only developers can manage staff accounts.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    new_roles = Privileges(args.privileges)
    if not actor.priv & Privileges.DEVELOPER.value and new_roles & Privileges.STAFF:
        return responses.failure(
            message="Only developers can grant staff privileges.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    new_privileges = (target.priv & ~MANAGED_ROLE_PRIVILEGES) | new_roles
    new_privileges = (new_privileges & ~BASE_PRIVILEGES) | (
        target.priv & BASE_PRIVILEGES
    )
    previous_privileges = target.priv
    await target.update_privs(new_privileges)
    if previous_privileges != new_privileges and target.is_online:
        target.logout()
    added_roles = new_privileges & ~previous_privileges & MANAGED_ROLE_PRIVILEGES
    removed_roles = previous_privileges & ~new_privileges & MANAGED_ROLE_PRIVILEGES
    send_audit_log(
        format_audit_event(
            "Privileges updated",
            actor=f"{actor.name} (id: {actor.id})",
            target=f"{target.name} (id: {target.id})",
            added_roles=describe_privileges(added_roles),
            removed_roles=describe_privileges(removed_roles),
            previous_roles=describe_privileges(previous_privileges),
            current_roles=describe_privileges(target.priv),
        ),
        category="admin",
    )

    return responses.success({"id": target.id, "priv": int(target.priv)})


@router.post("/admin/users/{user_id}/restrict")
async def restrict_admin_user(
    user_id: int,
    args: RestrictionRequest,
    *,
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
) -> Success[dict[str, int | str]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied
    assert actor is not None

    if user_id == actor.id:
        return responses.failure(
            message="You cannot restrict your own account.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    target = await _load_target_player(user_id)
    if target is None or target.is_bot_client:
        return responses.failure(
            message="Player not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not _can_manage_target(actor, int(target.priv)):
        return responses.failure(
            message="Only developers can manage staff accounts.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    if target.restricted:
        return responses.failure(
            message="Player is already restricted.",
            status_code=status.HTTP_409_CONFLICT,
        )

    admin = await _load_target_player(actor.id)
    if admin is None:
        return responses.failure(
            message="Administrator account could not be loaded.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    await target.restrict(admin=admin, reason=args.reason)
    return responses.success(
        {"id": target.id, "status": "restricted", "email_notice": "queued"},
    )


@router.post("/admin/users/{user_id}/unrestrict")
async def unrestrict_admin_user(
    user_id: int,
    args: RestrictionRequest,
    *,
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
) -> Success[dict[str, int | str]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied
    assert actor is not None

    if user_id == actor.id:
        return responses.failure(
            message="You cannot change your own restriction status.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    target = await _load_target_player(user_id)
    if target is None or target.is_bot_client:
        return responses.failure(
            message="Player not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not _can_manage_target(actor, int(target.priv)):
        return responses.failure(
            message="Only developers can manage staff accounts.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    if not target.restricted:
        return responses.failure(
            message="Player is not restricted.",
            status_code=status.HTTP_409_CONFLICT,
        )

    admin = await _load_target_player(actor.id)
    if admin is None:
        return responses.failure(
            message="Administrator account could not be loaded.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    await target.unrestrict(admin=admin, reason=args.reason)
    return responses.success({"id": target.id, "status": "unrestricted"})


@router.post("/admin/users/{user_id}/scores/wipe")
async def wipe_admin_user_scores(
    user_id: int,
    args: WipeScoresRequest,
    *,
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
    users: Annotated[
        UsersRepository,
        Depends(api_dependencies.get_users_repository),
    ],
    scores: Annotated[
        ScoresRepository,
        Depends(api_dependencies.get_scores_repository),
    ],
    stats: Annotated[
        StatsRepository,
        Depends(api_dependencies.get_stats_repository),
    ],
) -> Success[dict[str, int | None]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied

    if args.mode is not None and args.mode not in {
        mode.value for mode in GameMode.valid_gamemodes()
    }:
        return responses.failure(
            message="Unsupported game mode.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    user = await users.fetch_one(id=user_id)
    target = await _load_target_player(user_id)
    if user is None or target is None or target.is_bot_client:
        return responses.failure(
            message="Player not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    assert actor is not None
    if not _can_manage_target(actor, int(target.priv)):
        return responses.failure(
            message="Only developers can manage staff accounts.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    modes = (
        [GameMode(args.mode)] if args.mode is not None else GameMode.valid_gamemodes()
    )
    async with app.state.services.database.transaction():
        score_ids = await scores.delete_user_scores(user_id, args.mode)
        for mode in modes:
            await stats.partial_update(
                player_id=user_id,
                mode=mode.value,
                tscore=0,
                rscore=0,
                pp=0,
                plays=0,
                playtime=0,
                acc=0.0,
                max_combo=0,
                total_hits=0,
                replay_views=0,
                xh_count=0,
                x_count=0,
                sh_count=0,
                s_count=0,
                a_count=0,
            )

    for mode in modes:
        await app.state.services.redis.zrem(
            f"bancho:leaderboard:{mode.value}",
            user_id,
        )
        await app.state.services.redis.zrem(
            f"bancho:leaderboard:{mode.value}:{target.geoloc['country']['acronym']}",
            user_id,
        )
        target.recent_scores[mode] = None
    await target.stats_from_sql_full()
    if target.is_online:
        app.state.sessions.players.enqueue(app.packets.user_stats(target))
    mode_description = "all modes" if args.mode is None else f"mode {args.mode}"
    send_audit_log(
        format_audit_event(
            "Player scores wiped",
            actor=f"{actor.name} (id: {actor.id})",
            target=f"{target.name} (id: {target.id})",
            modes=mode_description,
            deleted_scores=str(len(score_ids)),
        ),
        category="admin",
    )

    return responses.success(
        {"id": user_id, "mode": args.mode, "deleted_scores": len(score_ids)},
    )


@router.delete("/admin/users/{user_id}/scores/{score_id}")
async def delete_admin_user_score(
    user_id: int,
    score_id: int,
    args: RestrictionRequest,
    *,
    actor: Annotated[User | None, Depends(actors.get_optional_actor)],
    scores: Annotated[
        ScoresRepository,
        Depends(api_dependencies.get_scores_repository),
    ],
    stats: Annotated[
        StatsRepository,
        Depends(api_dependencies.get_stats_repository),
    ],
    maps: Annotated[
        MapsRepository,
        Depends(api_dependencies.get_maps_repository),
    ],
) -> Success[dict[str, int]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied
    assert actor is not None

    target = await _load_target_player(user_id)
    score = await scores.fetch_one(score_id)
    if (
        target is None
        or target.is_bot_client
        or score is None
        or score.userid != user_id
    ):
        return responses.failure(
            message="Player score not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not _can_manage_target(actor, int(target.priv)):
        return responses.failure(
            message="Only developers can manage staff accounts.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    reason = args.reason.strip()
    if len(reason) < 3:
        return responses.failure(
            message="Reason must contain at least 3 characters.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if score.status == SubmissionStatus.BEST.value:
        return responses.failure(
            message="Top scores cannot be deleted individually. Use the mode score wipe to keep ranking statistics consistent.",
            status_code=status.HTTP_409_CONFLICT,
        )

    stat = await stats.fetch_one(user_id, score.mode)
    if stat is None:
        return responses.failure(
            message="Player statistics for this score mode were not found.",
            status_code=status.HTTP_409_CONFLICT,
        )
    beatmap = await maps.fetch_one(md5=score.map_md5)
    passed = score.status != SubmissionStatus.FAILED.value
    if (
        passed
        and beatmap is not None
        and beatmap.status
        in (
            RankedStatus.Ranked.value,
            RankedStatus.Approved.value,
            RankedStatus.Loved.value,
        )
        and score.max_combo >= stat.max_combo
    ):
        return responses.failure(
            message="This score may determine the player's max combo. Remove it with a mode score wipe to keep statistics consistent.",
            status_code=status.HTTP_409_CONFLICT,
        )

    total_hits = score.n300 + score.n100 + score.n50
    if GameMode(score.mode).as_vanilla in (1, 3):
        total_hits += score.ngeki + score.nkatu

    async with app.state.services.database.transaction():
        await scores.delete_one(score_id, user_id)
        await stats.partial_update(
            player_id=user_id,
            mode=score.mode,
            tscore=max(0, stat.tscore - score.score),
            plays=max(0, stat.plays - 1),
            playtime=max(0, stat.playtime - score.time_elapsed // 1000),
            total_hits=max(0, stat.total_hits - total_hits),
        )
        if beatmap is not None:
            await maps.partial_update(
                beatmap.id,
                plays=max(0, beatmap.plays - 1),
                passes=max(0, beatmap.passes - int(passed)),
            )

    target.recent_scores[GameMode(score.mode)] = None
    await target.stats_from_sql_full()
    if target.is_online:
        app.state.sessions.players.enqueue(app.packets.user_stats(target))
    send_audit_log(
        format_audit_event(
            "Player score deleted",
            actor=f"{actor.name} (id: {actor.id})",
            target=f"{target.name} (id: {target.id})",
            score_id=str(score_id),
            mode=str(score.mode),
            reason=reason,
        ),
        category="admin",
    )
    return responses.success({"id": user_id, "score_id": score_id})


@router.get("/admin/maps/{map_id}")
async def get_admin_map(
    map_id: int,
    *,
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
    maps: Annotated[
        MapsRepository,
        Depends(api_dependencies.get_maps_repository),
    ],
) -> Success[dict[str, int | str | bool]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied

    beatmap = await _load_admin_map(map_id, maps)
    if beatmap is None:
        return responses.failure(
            message="Beatmap not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    return responses.success(
        {
            "id": beatmap.id,
            "set_id": beatmap.set_id,
            "artist": beatmap.artist,
            "title": beatmap.title,
            "version": beatmap.version,
            "creator": beatmap.creator,
            "status": beatmap.status,
            "frozen": beatmap.frozen,
        },
    )


@router.patch("/admin/maps/{map_id}/status")
async def update_admin_map_status(
    map_id: int,
    args: UpdateMapStatusRequest,
    *,
    actor: Annotated[
        User | None,
        Depends(actors.get_optional_actor),
    ],
    maps: Annotated[
        MapsRepository,
        Depends(api_dependencies.get_maps_repository),
    ],
    map_requests: Annotated[
        MapRequestsRepository,
        Depends(api_dependencies.get_map_requests_repository),
    ],
) -> Success[dict[str, int | str]] | Failure:
    denied = _require_admin(actor)
    if denied is not None:
        return denied
    assert actor is not None

    try:
        new_status = RankedStatus(args.status)
    except ValueError:
        return responses.failure(
            message="Invalid beatmap status.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if new_status not in {
        RankedStatus.Pending,
        RankedStatus.Ranked,
        RankedStatus.Approved,
        RankedStatus.Qualified,
        RankedStatus.Loved,
    }:
        return responses.failure(
            message="This beatmap status cannot be set by administrators.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    beatmap = await _load_admin_map(map_id, maps)
    if beatmap is None:
        return responses.failure(
            message="Beatmap not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    updated_maps = (
        await maps.fetch_many(server=beatmap.server, set_id=beatmap.set_id)
        if args.scope == "set"
        else [beatmap]
    )
    previous_statuses = Counter(updated_map.status for updated_map in updated_maps)
    previous_status_summary = ", ".join(
        f"{RankedStatus(map_status)} ({count})"
        for map_status, count in previous_statuses.items()
    )

    async with app.state.services.database.transaction():
        for updated_map in updated_maps:
            await maps.partial_update(
                updated_map.id,
                status=int(new_status),
                frozen=True,
            )
        await map_requests.mark_batch_as_inactive(
            [updated_map.id for updated_map in updated_maps],
        )

    for updated_map in updated_maps:
        cached_map = app.state.cache.beatmap.get(updated_map.md5)
        if cached_map is not None:
            cached_map.status = new_status
            cached_map.frozen = True
    cached_set = app.state.cache.beatmapset.get(beatmap.set_id)
    if cached_set is not None and args.scope == "set":
        for cached_map in cached_set.maps:
            cached_map.status = new_status
            cached_map.frozen = True

    send_audit_log(
        format_audit_event(
            "Beatmap status updated",
            url=(
                f"https://osu.{app.settings.DOMAIN}/b/{beatmap.id}"
                if beatmap.server == "osu!"
                else None
            ),
            thumbnail_url=(
                f"https://assets.ppy.sh/beatmaps/{beatmap.set_id}/covers/card.jpg"
                if beatmap.server == "osu!"
                else None
            ),
            actor=f"{actor.name} (id: {actor.id})",
            scope=args.scope,
            beatmap=f"{beatmap.artist} - {beatmap.title} [{beatmap.version}]",
            beatmap_id=str(beatmap.id),
            beatmap_set_id=str(beatmap.set_id),
            beatmap_url=(
                f"https://osu.{app.settings.DOMAIN}/b/{beatmap.id}"
                if beatmap.server == "osu!"
                else "Private-server map"
            ),
            server=beatmap.server,
            previous_status=previous_status_summary,
            new_status=f"{new_status} ({new_status.value})",
            maps_updated=str(len(updated_maps)),
        ),
        category="beatmap",
    )
    if beatmap.server == "osu!":
        send_audit_log(
            format_audit_event(
                "Beatmap status updated",
                url=f"https://osu.{app.settings.DOMAIN}/b/{beatmap.id}",
                thumbnail_url=(
                    f"https://assets.ppy.sh/beatmaps/{beatmap.set_id}/covers/card.jpg"
                ),
                beatmap=f"{beatmap.artist} - {beatmap.title} [{beatmap.version}]",
                beatmap_id=str(beatmap.id),
                beatmap_set_id=str(beatmap.set_id),
                beatmap_url=f"https://osu.{app.settings.DOMAIN}/b/{beatmap.id}",
                previous_status=previous_status_summary,
                new_status=f"{new_status} ({new_status.value})",
                maps_updated=str(len(updated_maps)),
            ),
            category="beatmap_public",
        )

    return responses.success(
        {
            "id": map_id,
            "status": int(new_status),
            "scope": args.scope,
        },
    )
