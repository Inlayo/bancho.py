from __future__ import annotations

import asyncio
import importlib.metadata
import math
import os
import pprint
import random
import secrets
import signal
import time
import traceback
import uuid
from collections import Counter
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import NamedTuple
from typing import NoReturn
from typing import Optional
from typing import TypedDict
from urllib.parse import urlparse

import cpuinfo
import psutil
import timeago
from pytimeparse.timeparse import timeparse

import app.packets
import app.settings
import app.state
import app.utils
from app.constants import regexes
from app.constants.beatmap_statuses import RankedStatus
from app.constants.gamemodes import GAMEMODE_REPR_LIST
from app.constants.gamemodes import GameMode
from app.constants.mods import SPEED_CHANGING_MODS
from app.constants.mods import Mods
from app.constants.mods import modstr2mod_dict
from app.constants.privileges import Privileges
from app.constants.privileges import describe_privileges
from app.constants.score_statuses import SubmissionStatus
from app.discord import format_audit_event
from app.discord import send_audit_log
from app.logging import Ansi
from app.logging import log
from app.objects.beatmap import Beatmap
from app.objects.beatmap import ensure_osu_file_is_available
from app.objects.channel import Channel
from app.objects.match import Match
from app.objects.match import MatchTeams
from app.objects.match import MatchTeamTypes
from app.objects.match import MatchWinConditions
from app.objects.match import SlotStatus
from app.objects.match import StartingTimers
from app.objects.player import Player
from app.repositories.legacy import get_legacy_repositories
from app.services.clans import ClansService
from app.services.clans import CreateClanResultCode
from app.services.clans import LeaveClanResultCode
from app.services.clans import TransferClanResultCode
from app.services.performance import ScoreParams
from app.services.performance import calculate_performances_async
from app.services.score_submission import calculate_weighted_accuracy
from app.services.score_submission import calculate_weighted_pp
from app.services.tourney_pools import AddPoolMapResultCode
from app.services.tourney_pools import CreatePoolResultCode
from app.services.tourney_pools import TourneyPoolsService

if TYPE_CHECKING:
    from app.objects.channel import Channel


BEATMAPS_PATH = Path.cwd() / ".data/osu"
RECALC_BATCH_SIZE = 50
_recalc_task: asyncio.Task[None] | None = None
_recalc_scope: str | None = None


@dataclass
class Context:
    player: Player
    trigger: str
    args: Sequence[str]

    recipient: Channel | Player


Callback = Callable[[Context], Awaitable[Optional[str]]]


class Command(NamedTuple):
    triggers: list[str]
    callback: Callback
    priv: Privileges
    hidden: bool
    doc: str | None


class CommandSet:
    def __init__(self, trigger: str, doc: str) -> None:
        self.trigger = trigger
        self.doc = doc

        self.commands: list[Command] = []

    def add(
        self,
        priv: Privileges,
        aliases: list[str] = [],
        hidden: bool = False,
    ) -> Callable[[Callback], Callback]:
        def wrapper(f: Callback) -> Callback:
            self.commands.append(
                Command(
                    # NOTE: this method assumes that functions without any
                    # triggers will be named like '{self.trigger}_{trigger}'.
                    triggers=(
                        [f.__name__.removeprefix(f"{self.trigger}_").strip()] + aliases
                    ),
                    callback=f,
                    priv=priv,
                    hidden=hidden,
                    doc=f.__doc__,
                ),
            )

            return f

        return wrapper


mp_commands = CommandSet("mp", "Multiplayer commands.")
pool_commands = CommandSet("pool", "Mappool commands.")
clan_commands = CommandSet("clan", "Clan commands.")

regular_commands: list[Command] = []
command_sets = [
    mp_commands,
    pool_commands,
    clan_commands,
]


def command(
    priv: Privileges,
    aliases: list[str] = [],
    hidden: bool = False,
) -> Callable[[Callback], Callback]:
    def wrapper(f: Callback) -> Callback:
        regular_commands.append(
            Command(
                callback=f,
                priv=priv,
                hidden=hidden,
                triggers=[f.__name__.strip("_")] + aliases,
                doc=f.__doc__,
            ),
        )

        return f

    return wrapper


""" User commands
# The commands below are not considered dangerous,
# and are granted to any unbanned players.
"""


@command(Privileges.UNRESTRICTED, aliases=["", "h"], hidden=True)
async def _help(ctx: Context) -> str | None:
    """Show all documented commands the player can access."""
    prefix = app.settings.COMMAND_PREFIX
    l = ["Individual commands", "-----------"]

    for cmd in regular_commands:
        if not cmd.doc or ctx.player.priv & cmd.priv != cmd.priv:
            # no doc, or insufficient permissions.
            continue

        l.append(f"{prefix}{cmd.triggers[0]}: {cmd.doc}")

    l.append("")  # newline
    l.extend(["Command sets", "-----------"])

    for cmd_set in command_sets:
        l.append(f"{prefix}{cmd_set.trigger}: {cmd_set.doc}")

    return "\n".join(l)


@command(Privileges.UNRESTRICTED)
async def roll(ctx: Context) -> str | None:
    """Roll an n-sided die where n is the number you write (100 default)."""
    if ctx.args and ctx.args[0].isdecimal():
        max_roll = min(int(ctx.args[0]), 0x7FFF)
    else:
        max_roll = 100

    if max_roll == 0:
        return "Roll what?"

    points = random.randint(1, max_roll)
    return f"{ctx.player.name} rolls {points} points!"


@command(Privileges.UNRESTRICTED, hidden=True)
async def block(ctx: Context) -> str | None:
    """Block another user from communicating with you."""
    target = await app.state.sessions.players.from_cache_or_sql(name=" ".join(ctx.args))

    if not target:
        return "User not found."

    if target is app.state.sessions.bot or target is ctx.player:
        return "What?"

    if target.id in ctx.player.blocks:
        return f"{target.name} already blocked!"

    if target.id in ctx.player.friends:
        ctx.player.friends.remove(target.id)

    await ctx.player.add_block(target)
    return f"Added {target.name} to blocked users."


@command(Privileges.UNRESTRICTED, hidden=True)
async def unblock(ctx: Context) -> str | None:
    """Unblock another user from communicating with you."""
    target = await app.state.sessions.players.from_cache_or_sql(name=" ".join(ctx.args))

    if not target:
        return "User not found."

    if target is app.state.sessions.bot or target is ctx.player:
        return "What?"

    if target.id not in ctx.player.blocks:
        return f"{target.name} not blocked!"

    await ctx.player.remove_block(target)
    return f"Removed {target.name} from blocked users."


@command(Privileges.UNRESTRICTED)
async def reconnect(ctx: Context) -> str | None:
    """Disconnect and reconnect a given player (or self) to the server."""
    if ctx.args:
        # !reconnect <player>
        if not ctx.player.priv & Privileges.ADMINISTRATOR:
            return None  # requires admin

        target = app.state.sessions.players.get(name=" ".join(ctx.args))
        if not target:
            return "Player not found"
    else:
        # !reconnect
        target = ctx.player

    target.logout()

    return None


@command(Privileges.SUPPORTER)
async def changename(ctx: Context) -> str | None:
    """Change your username."""
    name = " ".join(ctx.args).strip()

    if not regexes.USERNAME.match(name):
        return "Must be 2-15 characters in length."

    if "_" in name and " " in name:
        return 'May contain "_" and " ", but not both.'

    if name in app.settings.DISALLOWED_NAMES:
        return "Disallowed username; pick another."

    if await get_legacy_repositories().users.fetch_one(name=name):
        return "Username already taken by another player."

    # all checks passed, update their name
    await get_legacy_repositories().users.partial_update(
        ctx.player.id,
        name=name,
    )

    ctx.player.enqueue(
        app.packets.notification(f"Your username has been changed to {name}!"),
    )
    ctx.player.logout()

    return None


@command(Privileges.UNRESTRICTED)
async def dl(ctx: Context) -> str | None:
    """Return a download link to the user's current map (situation dependant)."""
    bmap = None

    # priority: multiplayer -> spectator -> last np
    match = ctx.player.match
    spectating = ctx.player.spectating

    if match and match.map_id:
        bmap = await Beatmap.from_md5(match.map_md5)
    elif spectating and spectating.status.map_id:
        bmap = await Beatmap.from_md5(spectating.status.map_md5)
    elif ctx.player.last_np is not None and ctx.player.last_np["bmap"] is not None:
        bmap = ctx.player.last_np["bmap"]

    if bmap is None:
        return "No map found!"

    if match is not None:
        mirror_endpoints = (
            (
                app.settings.MIRROR_DOWNLOAD_ENDPOINT.rstrip("/"),
                urlparse(app.settings.MIRROR_DOWNLOAD_ENDPOINT).netloc,
            ),
            ("https://osu.direct/d", "osu.direct"),
            ("https://beatconnect.io/b", "beatconnect.io"),
            ("https://catboy.best/d", "catboy.best"),
            ("https://api.nerinyan.moe/d", "Nerinyan"),
        )
        seen_hosts: set[str] = set()
        mirror_links: list[str] = []
        for endpoint, label in mirror_endpoints:
            host = urlparse(endpoint).netloc.lower()
            if not host or host in seen_hosts:
                continue
            seen_hosts.add(host)
            mirror_links.append(
                f"[{endpoint}/{bmap.set_id} {label or host}]",
            )
            if len(mirror_links) == 4:
                break

        return " | ".join((bmap.embed, *mirror_links))

    return f"[{app.settings.MIRROR_DOWNLOAD_ENDPOINT}/{bmap.set_id} {bmap.full_name}]"


@command(Privileges.UNRESTRICTED, aliases=["last", "r", "rs"])
async def recent(ctx: Context) -> str | None:
    """Show information about a player's most recent score."""
    if ctx.args:
        target = app.state.sessions.players.get(name=" ".join(ctx.args))
        if not target:
            return "Player not found."
    else:
        target = ctx.player

    score = target.recent_score
    if not score:
        return "No scores found (only saves per play session)."

    if score.bmap is None:
        return "We don't have a beatmap on file for your recent score."

    l = [
        f"{target.name} [{score.mode!r}] {score.bmap.embed}",
        f"{score.grade.name} {score.acc:.2f}%",
    ]

    if score.mods:
        l.insert(1, f"+{score.mods!r}")

    l = [" ".join(l)]

    if score.passed:
        rank = score.rank if score.status == SubmissionStatus.BEST else "NA"
        pp_gained = (
            score.pp - score.prev_best.pp
            if score.status == SubmissionStatus.BEST and score.prev_best is not None
            else score.pp if score.status == SubmissionStatus.BEST else 0.0
        )
        l.append(f"PASS {{{score.pp:.2f}pp #{rank} (+{pp_gained:.2f}pp)}}")
    else:
        # XXX: prior to v3.2.0, bancho.py didn't parse total_length from
        # the osu!api, and thus this can do some zerodivision moments.
        # this can probably be removed in the future, or better yet
        # replaced with a better system to fix the maps.
        if score.bmap.total_length != 0:
            completion = score.time_elapsed / (score.bmap.total_length * 1000)
            l.append(f"FAIL {{{completion * 100:.2f}% complete}})")
        else:
            l.append("FAIL")

    return " | ".join(l)


TOP_SCORE_FMTSTR = "{idx}. ({pp:.2f}pp) [https://osu.{domain}/b/{map_id} {artist} - {title} [{version}]]"


@command(Privileges.UNRESTRICTED, hidden=True)
async def top(ctx: Context) -> str | None:
    """Show information about a player's top 10 scores."""
    # !top <mode> (player)
    args_len = len(ctx.args)
    if args_len not in (1, 2):
        return "Invalid syntax: !top <mode> (player)"

    if ctx.args[0] not in GAMEMODE_REPR_LIST:
        return f'Valid gamemodes: {", ".join(GAMEMODE_REPR_LIST)}.'

    if ctx.args[0] in (
        "rx!mania",
        "ap!taiko",
        "ap!catch",
        "ap!mania",
    ):
        return "Impossible gamemode combination."

    if args_len == 2:
        if not regexes.USERNAME.match(ctx.args[1]):
            return "Invalid username."

        # specific player provided
        user = await get_legacy_repositories().users.fetch_one(
            name=ctx.args[1],
        )
    else:
        # no player provided, use self
        user = await get_legacy_repositories().users.fetch_one(
            id=ctx.player.id,
        )

    if user is None:
        return "Player not found."

    # !top rx!std
    mode = GAMEMODE_REPR_LIST.index(ctx.args[0])

    scores = await app.state.services.database.fetch_all(
        "SELECT s.pp, b.artist, b.title, b.version, b.set_id map_set_id, b.id map_id "
        "FROM scores s "
        "LEFT JOIN maps b ON b.md5 = s.map_md5 "
        "WHERE s.userid = :user_id "
        "AND s.mode = :mode "
        "AND s.status = 2 "
        "AND b.status in (2, 3) "
        "ORDER BY s.pp DESC LIMIT 10",
        {"user_id": user.id, "mode": mode},
    )
    if not scores:
        return "No scores"

    user_embed = f"[https://{app.settings.DOMAIN}/u/{user.id} {user.name}]"

    return " | ".join(
        [f"Top 10 scores for {user_embed} ({ctx.args[0]})."]
        + [
            TOP_SCORE_FMTSTR.format(idx=idx + 1, domain=app.settings.DOMAIN, **s)
            for idx, s in enumerate(scores)
        ],
    )


class ParsingError(str): ...


def parse__with__command_args(
    mode: int,
    args: Sequence[str],
) -> Mapping[str, Any] | ParsingError:
    """Parse arguments for the !with command."""

    if not args or len(args) > 4:
        return ParsingError("Invalid syntax: !with <acc/nmiss/combo/mods ...>")

    # !with 95% 1m 429x hddt
    combo: int | None = None
    nmiss: int | None = None
    mods: Mods | None = None
    acc: float | None = None

    # parse acc, misses, combo and mods from arguments.
    # tried to balance complexity vs correctness here
    for arg in (str.lower(arg) for arg in args):
        # mandatory suffix, combo & nmiss
        if combo is None and arg.endswith("x") and arg[:-1].isdecimal():
            combo = int(arg[:-1])
            # if combo > bmap.max_combo:
            #    return "Invalid combo."
        elif nmiss is None and arg.endswith("m") and arg[:-1].isdecimal():
            nmiss = int(arg[:-1])
            # TODO: store nobjects?
            # if nmiss > bmap.combo:
            #    return "Invalid misscount."
        else:
            # optional prefix/suffix, mods & accuracy
            arg_stripped = arg.removeprefix("+").removesuffix("%")
            if mods is None and arg_stripped.isalpha() and len(arg_stripped) % 2 == 0:
                mods = Mods.from_modstr(arg_stripped)
                mods = mods.filter_invalid_combos(mode)
            elif acc is None and arg_stripped.replace(".", "", 1).isdecimal():
                acc = float(arg_stripped)
                if not 0 <= acc <= 100:
                    return ParsingError("Invalid accuracy.")
            else:
                return ParsingError(f"Unknown argument: {arg}")

    return {
        "acc": acc,
        "mods": mods,
        "combo": combo,
        "nmiss": nmiss,
    }


@command(Privileges.UNRESTRICTED, aliases=["w"], hidden=True)
async def _with(ctx: Context) -> str | None:
    """Specify custom accuracy & mod combinations with `/np`."""
    if ctx.recipient is not app.state.sessions.bot:
        return "This command can only be used in DM with bot."

    if ctx.player.last_np is None or ctx.player.last_np["bmap"] is None:
        return "Please /np a map first!"

    bmap = ctx.player.last_np["bmap"]

    osu_file_available = await ensure_osu_file_is_available(
        bmap.id,
        expected_md5=bmap.md5,
    )
    if not osu_file_available:
        return "Mapfile could not be found; this incident has been reported."

    mode_vn = ctx.player.last_np["mode_vn"]

    command_args = parse__with__command_args(mode_vn, ctx.args)
    if isinstance(command_args, ParsingError):
        return str(command_args)

    msg_fields = []

    mods = command_args["mods"]
    if mods is None:
        mods = ctx.player.last_np["mods"]

    nmiss = command_args["nmiss"]
    if nmiss:
        msg_fields.append(f"{nmiss}m")

    combo = command_args["combo"]
    if combo is not None:
        msg_fields.append(f"{combo}x")

    acc = command_args["acc"]
    if acc is not None:
        msg_fields.append(f"{acc:.2f}%")

    accuracies = [acc] if acc is not None else app.settings.PP_CACHED_ACCURACIES
    scores = [
        ScoreParams(
            mode=mode_vn,
            mods=int(mods) if mods is not None else None,
            combo=combo,
            nmiss=nmiss,
            acc=float(accuracy),
        )
        for accuracy in accuracies
    ]

    result = await calculate_performances_async(
        osu_file_path=str(BEATMAPS_PATH / f"{bmap.id}.osu"),
        scores=scores,
    )

    return " | ".join(
        f"{' '.join(msg_fields + ([] if acc is not None else [f'{accuracy}%']))}: "
        f"{performance.performance.pp:.2f}pp "
        f"({performance.difficulty.stars:.2f}*)"
        for accuracy, performance in zip(accuracies, result)
    )


@command(Privileges.UNRESTRICTED)
async def apikey(ctx: Context) -> str | None:
    """Generate a new api key & assign it to the player."""
    if ctx.recipient is not app.state.sessions.bot:
        return f"Command only available in DMs with {app.state.sessions.bot.name}."

    # remove old token
    if ctx.player.api_key:
        app.state.sessions.api_keys.pop(ctx.player.api_key)

    # generate new token
    ctx.player.api_key = str(uuid.uuid4())

    await get_legacy_repositories().users.partial_update(
        ctx.player.id,
        api_key=ctx.player.api_key,
    )
    app.state.sessions.api_keys[ctx.player.api_key] = ctx.player.id

    return f"API key generated. Copy your api key from (this url)[http://{ctx.player.api_key}]."


""" Nominator commands
# The commands below allow users to
# manage  the server's state of beatmaps.
"""


_status_str_to_int_map = {"unrank": 0, "rank": 2, "love": 5}


def status_to_id(s: str) -> int:
    return _status_str_to_int_map[s]


@command(Privileges.NOMINATOR)
async def _map(ctx: Context) -> str | None:
    """Changes the ranked status of the most recently /np'ed map."""
    if (
        len(ctx.args) != 2
        or ctx.args[0] not in ("rank", "unrank", "love")
        or ctx.args[1] not in ("set", "map")
    ):
        return "Invalid syntax: !map <rank/unrank/love> <map/set>"

    if ctx.player.last_np is None or ctx.player.last_np["bmap"] is None:
        return "Please /np a map first!"

    bmap = ctx.player.last_np["bmap"]
    new_status = RankedStatus(status_to_id(ctx.args[0]))
    maps_in_scope = bmap.set.maps if ctx.args[1] == "set" else [bmap]
    previous_statuses = Counter(map.status for map in maps_in_scope)
    previous_status_summary = ", ".join(
        f"{status} ({count})" for status, count in previous_statuses.items()
    )

    if ctx.args[1] == "map":
        if bmap.status == new_status:
            return f"{bmap.embed} is already {new_status!s}!"
    else:  # ctx.args[1] == "set"
        if all(map.status == new_status for map in bmap.set.maps):
            return f"All maps from the set are already {new_status!s}!"

    # update sql & cache based on scope
    # XXX: not sure if getting md5s from sql
    # for updating cache would be faster?
    # surely this will not scale as well...

    repositories = get_legacy_repositories()

    async with app.state.services.database.transaction():
        if ctx.args[1] == "set":
            # update all maps in the set
            for _bmap in bmap.set.maps:
                await repositories.maps.partial_update(
                    _bmap.id,
                    status=new_status,
                    frozen=True,
                )

            # make sure cache and db are synced about the newest change
            for _bmap in app.state.cache.beatmapset[bmap.set_id].maps:
                _bmap.status = new_status
                _bmap.frozen = True

            # select all map ids for clearing map requests.
            modified_beatmap_ids = [
                row.id
                for row in await repositories.maps.fetch_many(
                    set_id=bmap.set_id,
                )
            ]

        else:
            # update only map
            await repositories.maps.partial_update(
                bmap.id,
                status=new_status,
                frozen=True,
            )

            # make sure cache and db are synced about the newest change
            if bmap.md5 in app.state.cache.beatmap:
                app.state.cache.beatmap[bmap.md5].status = new_status
                app.state.cache.beatmap[bmap.md5].frozen = True

            modified_beatmap_ids = [bmap.id]

        # deactivate rank requests for all ids
        await get_legacy_repositories().map_requests.mark_batch_as_inactive(
            map_ids=modified_beatmap_ids,
        )

    map_record = await repositories.maps.fetch_one(id=bmap.id)
    send_audit_log(
        format_audit_event(
            "Beatmap status updated",
            url=bmap.url,
            thumbnail_url=(
                f"https://assets.ppy.sh/beatmaps/{bmap.set_id}/covers/card.jpg"
                if map_record is not None and map_record.server == "osu!"
                else None
            ),
            actor=f"{ctx.player.name} (id: {ctx.player.id})",
            scope=ctx.args[1],
            beatmap=bmap.full_name,
            beatmap_id=str(bmap.id),
            beatmap_set_id=str(bmap.set_id),
            beatmap_url=bmap.url,
            previous_status=previous_status_summary,
            new_status=f"{new_status} ({new_status.value})",
            maps_updated=str(len(modified_beatmap_ids)),
        ),
        category="beatmap",
    )
    if map_record is not None and map_record.server == "osu!":
        send_audit_log(
            format_audit_event(
                "Beatmap status updated",
                url=bmap.url,
                thumbnail_url=(
                    f"https://assets.ppy.sh/beatmaps/{bmap.set_id}/covers/card.jpg"
                ),
                beatmap=bmap.full_name,
                beatmap_id=str(bmap.id),
                beatmap_set_id=str(bmap.set_id),
                beatmap_url=bmap.url,
                previous_status=previous_status_summary,
                new_status=f"{new_status} ({new_status.value})",
                maps_updated=str(len(modified_beatmap_ids)),
            ),
            category="beatmap_public",
        )
    return f"{bmap.embed} updated to {new_status!s}."


""" Mod commands
# The commands below are somewhat dangerous,
# and are generally for managing players.
"""

ACTION_STRINGS = {
    "restrict": "Restricted for",
    "unrestrict": "Unrestricted for",
    "silence": "Silenced for",
    "unsilence": "Unsilenced for",
    "note": "Note added:",
}


@command(Privileges.MODERATOR, hidden=True)
async def notes(ctx: Context) -> str | None:
    """Retrieve the logs of a specified player by name."""
    if len(ctx.args) != 2 or not ctx.args[1].isdecimal():
        return "Invalid syntax: !notes <name> <days_back>"

    target = await app.state.sessions.players.from_cache_or_sql(name=ctx.args[0])
    if not target:
        return f'"{ctx.args[0]}" not found.'

    days = int(ctx.args[1])

    if days > 365:
        return "Please contact a developer to fetch >365 day old information."
    elif days <= 0:
        return "Invalid syntax: !notes <name> <days_back>"

    res = await app.state.services.database.fetch_all(
        "SELECT `action`, `msg`, `time`, `from` "
        "FROM `logs` WHERE `to` = :to "
        "AND UNIX_TIMESTAMP(`time`) >= UNIX_TIMESTAMP(NOW()) - :seconds "
        "ORDER BY `time` ASC",
        {"to": target.id, "seconds": days * 86400},
    )

    if not res:
        return f"No notes found on {target} in the past {days} days."

    notes = []
    for row in res:
        logger = await app.state.sessions.players.from_cache_or_sql(id=row["from"])
        if not logger:
            continue

        action_str = ACTION_STRINGS.get(row["action"], "Unknown action:")
        time_str = row["time"]
        note = row["msg"]

        notes.append(f"[{time_str}] {action_str} {note} by {logger.name}")

    return "\n".join(notes)


@command(Privileges.MODERATOR, hidden=True)
async def addnote(ctx: Context) -> str | None:
    """Add a note to a specified player by name."""
    if len(ctx.args) < 2:
        return "Invalid syntax: !addnote <name> <note ...>"

    target = await app.state.sessions.players.from_cache_or_sql(name=ctx.args[0])
    if not target:
        return f'"{ctx.args[0]}" not found.'

    await get_legacy_repositories().logs.create(
        _from=ctx.player.id,
        to=target.id,
        action="note",
        msg=" ".join(ctx.args[1:]),
    )

    return f"Added note to {target}."


# some shorthands that can be used as
# reasons in many moderative commands.
SHORTHAND_REASONS = {
    "aa": "having their appeal accepted",
    "cc": "using a modified osu! client",
    "3p": "using 3rd party programs",
    "rx": "using 3rd party programs (relax)",
    "tw": "using 3rd party programs (timewarp)",
    "au": "using 3rd party programs (auto play)",
}


@command(Privileges.MODERATOR, hidden=True)
async def silence(ctx: Context) -> str | None:
    """Silence a specified player with a specified duration & reason."""
    if len(ctx.args) < 3:
        return "Invalid syntax: !silence <name> <duration> <reason>"

    target = await app.state.sessions.players.from_cache_or_sql(name=ctx.args[0])
    if not target:
        return f'"{ctx.args[0]}" not found.'

    if target.priv & Privileges.STAFF and not ctx.player.priv & Privileges.DEVELOPER:
        return "Only developers can manage staff members."

    duration = timeparse(ctx.args[1])
    if not duration:
        return "Invalid timespan."

    reason = " ".join(ctx.args[2:])

    if reason in SHORTHAND_REASONS:
        reason = SHORTHAND_REASONS[reason]

    await target.silence(ctx.player, duration, reason)
    return f"{target} was silenced."


@command(Privileges.MODERATOR, hidden=True)
async def unsilence(ctx: Context) -> str | None:
    """Unsilence a specified player."""
    if len(ctx.args) < 2:
        return "Invalid syntax: !unsilence <name> <reason>"

    target = await app.state.sessions.players.from_cache_or_sql(name=ctx.args[0])
    if not target:
        return f'"{ctx.args[0]}" not found.'

    if not target.silenced:
        return f"{target} is not silenced."

    if target.priv & Privileges.STAFF and not ctx.player.priv & Privileges.DEVELOPER:
        return "Only developers can manage staff members."

    reason = " ".join(ctx.args[1:])

    await target.unsilence(ctx.player, reason)
    return f"{target} was unsilenced."


""" Admin commands
# The commands below are relatively dangerous,
# and are generally for managing players.
"""


@command(Privileges.ADMINISTRATOR, aliases=["u"], hidden=True)
async def user(ctx: Context) -> str | None:
    """Return general information about a given user."""
    if not ctx.args:
        # no username specified, use ctx.player
        player = ctx.player
    else:
        # username given, fetch the player
        maybe_player = await app.state.sessions.players.from_cache_or_sql(
            name=" ".join(ctx.args),
        )

        if maybe_player is None:
            return "Player not found."

        player = maybe_player

    priv_list = [
        priv.name
        for priv in Privileges
        if player.priv & priv and bin(priv).count("1") == 1
    ][::-1]
    if player.last_np is not None and player.last_np["bmap"] is not None:
        last_np = player.last_np["bmap"].embed
    else:
        last_np = None

    if player.is_online and player.client_details is not None:
        osu_version = player.client_details.osu_version.date.isoformat()
    else:
        osu_version = "Unknown"

    donator_info = (
        f"True (ends {timeago.format(player.donor_end)})"
        if player.priv & Privileges.DONATOR != 0
        else "False"
    )

    user_clan = (
        await get_legacy_repositories().clans.fetch_one(
            id=player.clan_id,
        )
        if player.clan_id is not None
        else None
    )
    display_name = (
        f"[{user_clan.tag}] {player.name}" if user_clan is not None else player.name
    )

    return "\n".join(
        (
            f'[{"Bot" if player.is_bot_client else "Player"}] {display_name} ({player.id})',
            f"Privileges: {priv_list}",
            f"Donator: {donator_info}",
            f"Channels: {[c.real_name for c in player.channels]}",
            f"Logged in: {timeago.format(player.login_time)}",
            f"Last server interaction: {timeago.format(player.last_recv_time)}",
            f"osu! build: {osu_version} | Tourney: {player.is_tourney_client}",
            f"Silenced: {player.silenced} | Spectating: {player.spectating}",
            f"Last /np: {last_np}",
            f"Recent score: {player.recent_score}",
            f"Match: {player.match}",
            f"Spectators: {player.spectators}",
        ),
    )


@command(Privileges.ADMINISTRATOR, hidden=True)
async def restrict(ctx: Context) -> str | None:
    """Restrict a specified player's account, with a reason."""
    if len(ctx.args) < 2:
        return "Invalid syntax: !restrict <name> <reason>"

    # find any user matching (including offline).
    target = await app.state.sessions.players.from_cache_or_sql(name=ctx.args[0])
    if not target:
        return f'"{ctx.args[0]}" not found.'

    if target.priv & Privileges.STAFF and not ctx.player.priv & Privileges.DEVELOPER:
        return "Only developers can manage staff members."

    if target.restricted:
        return f"{target} is already restricted!"

    reason = " ".join(ctx.args[1:])

    if reason in SHORTHAND_REASONS:
        reason = SHORTHAND_REASONS[reason]

    await target.restrict(admin=ctx.player, reason=reason)

    # refresh their client state
    if target.is_online:
        target.logout()

    return f"{target} was restricted."


@command(Privileges.ADMINISTRATOR, hidden=True)
async def unrestrict(ctx: Context) -> str | None:
    """Unrestrict a specified player's account, with a reason."""
    if len(ctx.args) < 2:
        return "Invalid syntax: !unrestrict <name> <reason>"

    # find any user matching (including offline).
    target = await app.state.sessions.players.from_cache_or_sql(name=ctx.args[0])
    if not target:
        return f'"{ctx.args[0]}" not found.'

    if target.priv & Privileges.STAFF and not ctx.player.priv & Privileges.DEVELOPER:
        return "Only developers can manage staff members."

    if not target.restricted:
        return f"{target} is not restricted!"

    reason = " ".join(ctx.args[1:])

    if reason in SHORTHAND_REASONS:
        reason = SHORTHAND_REASONS[reason]

    await target.unrestrict(ctx.player, reason)

    # refresh their client state
    if target.is_online:
        target.logout()

    return f"{target} was unrestricted."


@command(Privileges.ADMINISTRATOR, hidden=True)
async def alert(ctx: Context) -> str | None:
    """Send a notification to all players."""
    if len(ctx.args) < 1:
        return "Invalid syntax: !alert <msg>"

    notif_txt = " ".join(ctx.args)

    app.state.sessions.players.enqueue(app.packets.notification(notif_txt))
    return "Alert sent."


@command(Privileges.ADMINISTRATOR, aliases=["alertu"], hidden=True)
async def alertuser(ctx: Context) -> str | None:
    """Send a notification to a specified player by name."""
    if len(ctx.args) < 2:
        return "Invalid syntax: !alertu <name> <msg>"

    target = app.state.sessions.players.get(name=ctx.args[0])
    if not target:
        return "Could not find a user by that name."

    notif_txt = " ".join(ctx.args[1:])

    target.enqueue(app.packets.notification(notif_txt))
    return "Alert sent."


# NOTE: this is pretty useless since it doesn't switch anything other
# than the c[e4].ppy.sh domains; it exists on bancho as a tournament
# server switch mechanism, perhaps we could leverage this in the future.
@command(Privileges.ADMINISTRATOR, hidden=True)
async def switchserv(ctx: Context) -> str | None:
    """Switch your client's internal endpoints to a specified IP address."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !switch <endpoint>"

    new_bancho_ip = ctx.args[0]

    ctx.player.enqueue(app.packets.switch_tournament_server(new_bancho_ip))
    return "Have a nice journey.."


@command(Privileges.ADMINISTRATOR)
async def shutdown(ctx: Context) -> str | None | NoReturn:
    """Gracefully shutdown the server."""
    if ctx.args:  # shutdown after a delay
        delay = timeparse(ctx.args[0])
        if not delay:
            return "Invalid timespan."

        if delay < 15:
            return "Minimum delay is 15 seconds."

        if len(ctx.args) > 1:
            # alert all online players of the reboot.
            alert_msg = (
                f"The server will {ctx.trigger} in {ctx.args[0]}.\n\n"
                f'Reason: {" ".join(ctx.args[1:])}'
            )

            app.state.sessions.players.enqueue(app.packets.notification(alert_msg))

        app.state.loop.call_later(delay, os.kill, os.getpid(), signal.SIGTERM)
        return f"Enqueued {ctx.trigger}."
    else:  # shutdown immediately
        os.kill(os.getpid(), signal.SIGTERM)
        return "Process killed"


""" Developer commands
# The commands below are either dangerous or
# simply not useful for any other roles.
"""


@command(Privileges.DEVELOPER)
async def stealth(ctx: Context) -> str | None:
    """Toggle the developer's stealth, allowing them to be hidden."""
    # NOTE: this command is a large work in progress and currently
    # half works; eventually it will be moved to the Admin level.
    ctx.player.stealth = not ctx.player.stealth

    return f'Stealth {"enabled" if ctx.player.stealth else "disabled"}.'


@command(Privileges.DEVELOPER)
async def recalc(ctx: Context) -> str | None:
    """Recalculate pp: !recalc [beatmap id|all|status] (defaults to /np)."""
    global _recalc_scope, _recalc_task

    log(
        f"In-game recalc requested by {ctx.player.name} (id: {ctx.player.id}); "
        f"args: {list(ctx.args) or ['current /np map']}.",
        Ansi.LCYAN,
    )

    if len(ctx.args) == 1 and ctx.args[0].lower() == "status":
        if _recalc_task is None or _recalc_task.done():
            return "No recalculation is running."
        return f"Recalculation is running for {_recalc_scope}."

    if _recalc_task is not None and not _recalc_task.done():
        return f"A recalculation is already running for {_recalc_scope}."

    _recalc_task = None
    _recalc_scope = None

    recalc_all = len(ctx.args) == 1 and ctx.args[0].lower() == "all"
    if len(ctx.args) > 1 or (
        ctx.args
        and not recalc_all
        and ctx.args[0].lower() != "status"
        and (
            not ctx.args[0].isdecimal()
            or len(ctx.args[0]) > 10
            or int(ctx.args[0]) <= 0
            or int(ctx.args[0]) > 2_147_483_647
        )
    ):
        log(
            f"Rejected recalc request from {ctx.player.name}: invalid syntax.",
            Ansi.LYELLOW,
        )
        return "Invalid syntax: !recalc [beatmap id|all|status]"

    map_id: int | None = None
    if ctx.args and not recalc_all:
        map_id = int(ctx.args[0])
    elif not recalc_all:
        if ctx.player.last_np is None:
            log(
                f"Recalc request from {ctx.player.name} "
                f"(id: {ctx.player.id}) has no /np map.",
                Ansi.LYELLOW,
            )
            return "Please /np a map first, or provide a beatmap ID."
        last_np = ctx.player.last_np
        map_id = last_np["bmap"].id if last_np["bmap"] is not None else last_np["bid"]

    scope = "all maps" if recalc_all else f"beatmap #{map_id}"
    _recalc_scope = scope
    _recalc_task = asyncio.create_task(
        _run_recalc(
            player=ctx.player,
            recalc_all=recalc_all,
            map_id=map_id,
            scope=scope,
            started_at=time.monotonic(),
        ),
        name="in-game-recalc",
    )
    app.state.sessions.housekeeping_tasks.add(_recalc_task)
    return f"Recalculation started for {scope}. Use !recalc status to check it."


async def _run_recalc(
    *,
    player: Player,
    recalc_all: bool,
    map_id: int | None,
    scope: str,
    started_at: float,
) -> None:
    """Run a requested recalculation without holding up the chat response."""
    global _recalc_scope, _recalc_task

    try:
        log(f"Started in-game recalc for {scope}.", Ansi.LCYAN)
        repos = get_legacy_repositories()
        affected_user_modes: dict[int, set[GameMode]] = {}
        recalculated_scores = 0
        changed_scores = 0
        skipped_maps = 0

        if recalc_all:
            after_map_id = 0
            while True:
                map_batch = await repos.scores.fetch_maps_with_best_scores(
                    after_map_id=after_map_id,
                    limit=RECALC_BATCH_SIZE,
                )
                if not map_batch:
                    break

                for current_map_id, map_md5 in map_batch:
                    count, changed, available = await _recalculate_map_scores(
                        map_id=current_map_id,
                        map_md5=map_md5,
                        repos=repos,
                        affected_user_modes=affected_user_modes,
                    )
                    recalculated_scores += count
                    changed_scores += changed
                    skipped_maps += int(not available)

                after_map_id = map_batch[-1][0]
                # Recalculation is CPU and database intensive. Give the game
                # server a short scheduling window between map batches so a
                # full-server recalc cannot monopolize a single-core VPS.
                await asyncio.sleep(0.1)
        else:
            assert map_id is not None
            bmap = await Beatmap.from_bid(map_id)
            if bmap is None:
                log(f"Recalc map not found: {map_id}.", Ansi.LYELLOW)
                player.send_bot(
                    f"Recalculation failed: beatmap {map_id} was not found.",
                )
                return

            recalculated_scores, changed_scores, available = (
                await _recalculate_map_scores(
                    map_id=bmap.id,
                    map_md5=bmap.md5,
                    repos=repos,
                    affected_user_modes=affected_user_modes,
                )
            )
            if not available:
                player.send_bot(
                    "Recalculation failed: the beatmap file could not be found.",
                )
                return

        await _refresh_recalculated_user_stats(affected_user_modes, repos)

        log(
            f"Completed in-game recalc for {scope}: checked {recalculated_scores} "
            f"scores, changed PP for {changed_scores}, "
            f"{skipped_maps} maps skipped, "
            f"{time.monotonic() - started_at:.2f}s.",
            Ansi.LGREEN,
        )
        if recalc_all:
            message = (
                f"Checked {recalculated_scores} best scores across all maps; "
                f"PP changed for {changed_scores} ({skipped_maps} maps skipped)."
            )
        elif recalculated_scores == 0:
            message = f"No best scores found for beatmap {map_id}."
        else:
            message = (
                f"Checked {recalculated_scores} best scores on beatmap {map_id}; "
                f"PP changed for {changed_scores}."
            )
        player.send_bot(message)
    except asyncio.CancelledError:
        raise
    except Exception:
        log(
            f"Failed in-game recalc for {scope}:\n{traceback.format_exc()}",
            Ansi.LRED,
        )
        player.send_bot(
            "Recalculation failed; the error was recorded in the server log.",
        )
    finally:
        current_task = asyncio.current_task()
        if _recalc_task is current_task:
            _recalc_task = None
            _recalc_scope = None
        if current_task is not None:
            app.state.sessions.housekeeping_tasks.discard(current_task)


async def _refresh_recalculated_user_stats(
    affected_user_modes: dict[int, set[GameMode]],
    repos: Any,
) -> None:
    """Refresh stats for a bounded batch of users touched by score recalculation."""
    for user_id, modes in affected_user_modes.items():
        user = await repos.users.fetch_one(id=user_id)
        for mode in modes:
            best_scores = await repos.scores.fetch_weighted_best_performances(
                user_id=user_id,
                mode=mode,
            )
            pp = calculate_weighted_pp(best_scores) if best_scores else 0
            acc = calculate_weighted_accuracy(best_scores) if best_scores else 0.0
            await repos.stats.partial_update(
                player_id=user_id,
                mode=mode,
                pp=pp,
                acc=acc,
            )

            if user is not None and user.priv & Privileges.UNRESTRICTED:
                await app.state.services.redis.zadd(
                    f"bancho:leaderboard:{mode.value}",
                    {str(user_id): pp},
                )
                await app.state.services.redis.zadd(
                    f"bancho:leaderboard:{mode.value}:{user.country}",
                    {str(user_id): pp},
                )

        online_player = app.state.sessions.players.get(id=user_id)
        if online_player is not None:
            await online_player.stats_from_sql_full()

    affected_user_modes.clear()


async def _recalculate_map_scores(
    *,
    map_id: int,
    map_md5: str,
    repos: Any,
    affected_user_modes: dict[int, set[GameMode]],
) -> tuple[int, int, bool]:
    score_count = await repos.scores.fetch_count(
        map_md5=map_md5,
        status=SubmissionStatus.BEST,
        include_hidden_players=True,
    )
    if score_count == 0:
        log(f"Recalc beatmap #{map_id}: no best scores to check.", Ansi.LCYAN)
        return 0, 0, True

    log(
        f"Recalc beatmap #{map_id}: checking {score_count} best scores.",
        Ansi.LCYAN,
    )

    if not await ensure_osu_file_is_available(map_id, expected_md5=map_md5):
        log(
            f"Beatmap file unavailable for recalc of beatmap #{map_id}.",
            Ansi.LYELLOW,
        )
        return 0, 0, False

    last_score_id = 0
    recalculated = 0
    changed_scores = 0
    while True:
        scores = await repos.scores.fetch_many(
            map_md5=map_md5,
            status=SubmissionStatus.BEST,
            after_id=last_score_id,
            page_size=RECALC_BATCH_SIZE,
            include_hidden_players=True,
        )
        if not scores:
            break

        score_args = [
            ScoreParams(
                mode=GameMode(score.mode).as_vanilla,
                mods=int(score.mods),
                combo=score.max_combo,
                ngeki=score.ngeki,
                n300=score.n300,
                nkatu=score.nkatu,
                n100=score.n100,
                n50=score.n50,
                nmiss=score.nmiss,
            )
            for score in scores
        ]
        results = await calculate_performances_async(
            osu_file_path=str(BEATMAPS_PATH / f"{map_id}.osu"),
            scores=score_args,
        )
        for score, result in zip(scores, results, strict=True):
            recalculated_pp = result.performance.pp
            if not math.isfinite(recalculated_pp):
                recalculated_pp = 0.0
            recalculated_pp = round(min(max(recalculated_pp, 0.0), 9999.999), 3)

            previous_pp = round(float(score.pp), 3)
            if previous_pp != recalculated_pp:
                await repos.scores.partial_update(score.id, pp=recalculated_pp)
                changed_scores += 1
                log(
                    f"Recalc changed score #{score.id} on beatmap #{map_id}: "
                    f"player #{score.userid}, mode={score.mode}, mods={score.mods}, "
                    f"PP {previous_pp:.3f} -> {recalculated_pp:.3f}.",
                    Ansi.LGREEN,
                )
            affected_user_modes.setdefault(score.userid, set()).add(
                GameMode(score.mode),
            )
        if len(affected_user_modes) >= 1000:
            await _refresh_recalculated_user_stats(affected_user_modes, repos)
        recalculated += len(scores)
        last_score_id = scores[-1].id
        assert last_score_id is not None
        log(
            f"Recalc progress for beatmap #{map_id}: checked {recalculated}/"
            f"{score_count} scores; PP changed for {changed_scores}.",
            Ansi.LCYAN,
        )
        # Keep score recalculation responsive under constrained CPU and RAM.
        await asyncio.sleep(0.05)

    return recalculated, changed_scores, True


@command(Privileges.DEVELOPER, hidden=True)
async def debug(ctx: Context) -> str | None:
    """Toggle the console's debug setting."""
    app.settings.DEBUG = not app.settings.DEBUG
    return f"Toggled {'on' if app.settings.DEBUG else 'off'}."


# NOTE: these commands will likely be removed
#       with the addition of a good frontend.
str_priv_dict = {
    "normal": Privileges.UNRESTRICTED,
    "verified": Privileges.VERIFIED,
    "whitelisted": Privileges.WHITELISTED,
    "supporter": Privileges.SUPPORTER,
    "premium": Privileges.PREMIUM,
    "alumni": Privileges.ALUMNI,
    "tournament": Privileges.TOURNEY_MANAGER,
    "nominator": Privileges.NOMINATOR,
    "mod": Privileges.MODERATOR,
    "admin": Privileges.ADMINISTRATOR,
    "developer": Privileges.DEVELOPER,
}


@command(Privileges.DEVELOPER, hidden=True)
async def addpriv(ctx: Context) -> str | None:
    """Set privileges for a specified player (by name)."""
    if len(ctx.args) < 2:
        return "Invalid syntax: !addpriv <name> <role1 role2 role3 ...>"

    bits = Privileges(0)

    for m in [m.lower() for m in ctx.args[1:]]:
        if m not in str_priv_dict:
            return f"Not found: {m}."

        bits |= str_priv_dict[m]

    target = await app.state.sessions.players.from_cache_or_sql(name=ctx.args[0])
    if not target:
        return "Could not find user."

    if bits & Privileges.DONATOR != 0:
        return "Please use the !givedonator command to assign donator privileges to players."

    previous_privileges = target.priv
    await target.add_privs(bits)
    send_audit_log(
        format_audit_event(
            "Player privileges updated",
            actor=f"{ctx.player.name} (id: {ctx.player.id})",
            target=f"{target.name} (id: {target.id})",
            added_roles=describe_privileges(bits & ~previous_privileges),
            removed_roles="None",
            previous_roles=describe_privileges(previous_privileges),
            current_roles=describe_privileges(target.priv),
        ),
        category="admin",
    )
    return f"Updated {target}'s privileges."


@command(Privileges.DEVELOPER, hidden=True)
async def rmpriv(ctx: Context) -> str | None:
    """Set privileges for a specified player (by name)."""
    if len(ctx.args) < 2:
        return "Invalid syntax: !rmpriv <name> <role1 role2 role3 ...>"

    bits = Privileges(0)

    for m in [m.lower() for m in ctx.args[1:]]:
        if m not in str_priv_dict:
            return f"Not found: {m}."

        bits |= str_priv_dict[m]

    target = await app.state.sessions.players.from_cache_or_sql(name=ctx.args[0])
    if not target:
        return "Could not find user."

    previous_privileges = target.priv
    await target.remove_privs(bits)

    if bits & Privileges.DONATOR != 0:
        target.donor_end = 0
        await app.state.services.database.execute(
            "UPDATE users SET donor_end = 0 WHERE id = :user_id",
            {"user_id": target.id},
        )

    send_audit_log(
        format_audit_event(
            "Player privileges updated",
            actor=f"{ctx.player.name} (id: {ctx.player.id})",
            target=f"{target.name} (id: {target.id})",
            added_roles="None",
            removed_roles=describe_privileges(bits & previous_privileges),
            previous_roles=describe_privileges(previous_privileges),
            current_roles=describe_privileges(target.priv),
        ),
        category="admin",
    )
    return f"Updated {target}'s privileges."


@command(Privileges.DEVELOPER, hidden=True)
async def givedonator(ctx: Context) -> str | None:
    """Give donator status to a specified player for a specified duration."""
    if len(ctx.args) < 2:
        return "Invalid syntax: !givedonator <name> <duration>"

    target = await app.state.sessions.players.from_cache_or_sql(name=ctx.args[0])
    if not target:
        return "Could not find user."

    timespan = timeparse(ctx.args[1])
    if not timespan:
        return "Invalid timespan."

    if target.donor_end < time.time():
        timespan += time.time()
    else:
        timespan += target.donor_end

    target.donor_end = int(timespan)
    await app.state.services.database.execute(
        "UPDATE users SET donor_end = :end WHERE id = :user_id",
        {"end": timespan, "user_id": target.id},
    )

    await target.add_privs(Privileges.SUPPORTER)
    send_audit_log(
        format_audit_event(
            "Donator status granted",
            actor=f"{ctx.player.name} (id: {ctx.player.id})",
            target=f"{target.name} (id: {target.id})",
            duration=ctx.args[1],
            role="Supporter",
        ),
        category="admin",
    )

    return f"Added {ctx.args[1]} of donator status to {target}."


@command(Privileges.DEVELOPER)
async def wipemap(ctx: Context) -> str | None:
    # (intentionally no docstring)
    if ctx.args:
        return "Invalid syntax: !wipemap"

    if ctx.player.last_np is None or ctx.player.last_np["bmap"] is None:
        return "Please /np a map first!"

    map_md5 = ctx.player.last_np["bmap"].md5

    # delete scores from all tables
    await app.state.services.database.execute(
        "DELETE FROM scores WHERE map_md5 = :map_md5",
        {"map_md5": map_md5},
    )

    return "Scores wiped."


@command(Privileges.DEVELOPER, aliases=["re"])
async def reload(ctx: Context) -> str | None:
    """Reload a python module."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !reload <module>"

    parent, *children = ctx.args[0].split(".")

    try:
        mod = __import__(parent)
    except ModuleNotFoundError:
        return "Module not found."

    child = None
    try:
        for child in children:
            mod = getattr(mod, child)
    except AttributeError:
        return f"Failed at {child}."

    try:
        mod = importlib.reload(mod)
    except TypeError as exc:
        return f"{exc.args[0]}."

    return f"Reloaded {mod.__name__}"


@command(Privileges.UNRESTRICTED)
async def server(ctx: Context) -> str | None:
    """Retrieve performance data about the server."""

    build_str = f"bancho.py v{app.settings.VERSION} ({app.settings.DOMAIN})"

    # get info about this process
    proc = psutil.Process(os.getpid())
    uptime = int(time.time() - proc.create_time())

    # get info about our cpu
    cpu_info = cpuinfo.get_cpu_info()

    # list of all cpus installed with thread count
    thread_count = cpu_info["count"]
    cpu_name = cpu_info["brand_raw"]

    cpu_info_str = f"{thread_count}x {cpu_name}"

    # get system-wide ram usage
    sys_ram = psutil.virtual_memory()

    # output ram usage as `{bancho_used}MB / {sys_used}MB / {sys_total}MB`
    bancho_ram = proc.memory_info()[0]
    ram_values = (bancho_ram, sys_ram.used, sys_ram.total)
    ram_info = " / ".join([f"{v // 1024 ** 2}MB" for v in ram_values])

    # current state of settings
    mirror_search_url = urlparse(app.settings.MIRROR_SEARCH_ENDPOINT).netloc
    mirror_download_url = urlparse(app.settings.MIRROR_DOWNLOAD_ENDPOINT).netloc
    using_osuapi = bool(app.settings.OSU_API_KEY)
    advanced_mode = app.settings.DEVELOPER_MODE
    auto_logging = app.settings.AUTOMATICALLY_REPORT_PROBLEMS

    # package versioning info
    # divide up pkg versions, 3 displayed per line, e.g.
    # aiohttp v3.6.3 | aiomysql v0.0.21 | bcrypt v3.2.0
    # cmyui v1.7.3 | datadog v0.40.1 | geoip2 v4.1.0
    # maniera v1.0.0 | mysql-connector-python v8.0.23 | orjson v3.5.1
    # psutil v5.8.0 | py3rijndael v0.3.3 | uvloop v0.15.2
    requirements = []

    for dist in importlib.metadata.distributions():
        requirements.append(f"{dist.name} v{dist.version}")
    requirements.sort(key=lambda x: x.casefold())

    requirements_info = "\n".join(
        " | ".join(section)
        for section in (requirements[i : i + 3] for i in range(0, len(requirements), 3))
    )

    return "\n".join(
        (
            f"{build_str} | uptime: {timedelta(seconds=uptime)}",
            f"cpu: {cpu_info_str}",
            f"ram: {ram_info}",
            f"search mirror: {mirror_search_url} | download mirror: {mirror_download_url}",
            f"osu!api connection: {using_osuapi}",
            f"advanced mode: {advanced_mode} | auto logging: {auto_logging}",
            "",
            "requirements",
            requirements_info,
        ),
    )


if app.settings.DEVELOPER_MODE:
    """Advanced (& potentially dangerous) commands"""

    # NOTE: some of these commands are potentially dangerous, and only
    # really intended for advanced users looking for access to lower level
    # utilities. Some may give direct access to utilties that could perform
    # harmful tasks to the underlying machine, so use at your own risk.

    from sys import modules as installed_mods

    __py_namespace: dict[str, Any] = globals() | {
        mod: importlib.import_module(mod)
        for mod in (
            "asyncio",
            "dis",
            "os",
            "sys",
            "struct",
            "discord",
            "datetime",
            "time",
            "inspect",
            "math",
            "importlib",
        )
        if mod in installed_mods
    }

    @command(Privileges.DEVELOPER)
    async def py(ctx: Context) -> str | None:
        """Allow for (async) access to the python interpreter."""
        # This can be very good for getting used to bancho.py's API; just look
        # around the codebase and find things to play with in your server.
        # Ex: !py return (await app.state.sessions.players.get(name='cmyui')).status.action
        if not ctx.args:
            return "owo"

        # turn our input args into a coroutine definition string.
        definition = "\n ".join(["async def __py(ctx):", " ".join(ctx.args)])

        try:  # def __py(ctx)
            exec(definition, __py_namespace)  # add to namespace
            ret = await __py_namespace["__py"](ctx)  # await it's return
        except Exception as exc:  # return exception in osu! chat
            ret = f"{exc.__class__}: {exc}"

        if "__py" in __py_namespace:
            del __py_namespace["__py"]

        if not isinstance(ret, str):
            ret = pprint.pformat(ret, compact=True)

        return str(ret)


""" Multiplayer commands
# The commands below for multiplayer match management.
# Most commands are open to player usage.
"""


def ensure_match(
    f: Callable[[Context, Match], Awaitable[str | None]],
) -> Callable[[Context], Awaitable[str | None]]:
    @wraps(f)
    async def wrapper(ctx: Context) -> str | None:
        if ctx.recipient is app.state.sessions.bot:
            args = list(ctx.args)
            match_id = int(args.pop(0)) if args and args[0].isdecimal() else None
            if match_id is not None:
                match = (
                    app.state.sessions.matches[match_id]
                    if 0 <= match_id < len(app.state.sessions.matches)
                    else None
                )
            else:
                candidates = [
                    match
                    for match in app.state.sessions.matches
                    if match is not None
                    and match.tournament_room
                    and (
                        match.creator_id == ctx.player.id
                        or any(ref.id == ctx.player.id for ref in match.referees)
                        or ctx.player.priv & Privileges.TOURNEY_MANAGER
                    )
                ]
                if len(candidates) > 1:
                    return "More than one tournament room is available; use !mp <room id> <command>."
                match = candidates[0] if candidates else None

            if match is None or not match.tournament_room:
                return "Tournament room not found."

            if not (
                match.creator_id == ctx.player.id
                or any(ref.id == ctx.player.id for ref in match.referees)
                or ctx.player.priv & Privileges.TOURNEY_MANAGER
            ):
                return "You do not have permission to manage this room."

            return await f(
                Context(
                    player=ctx.player,
                    trigger=ctx.trigger,
                    args=args,
                    recipient=match.chat,
                ),
                match,
            )

        match = ctx.player.match
        if match is None or ctx.recipient is not match.chat:
            return None

        if not (
            ctx.player in match.refs
            or match.creator_id == ctx.player.id
            or ctx.player.priv & Privileges.TOURNEY_MANAGER
        ):
            return None

        return await f(ctx, match)

    return wrapper


async def _make_tournament_room(ctx: Context, *, private: bool) -> str:
    if ctx.recipient is not app.state.sessions.bot:
        return "Send this command to BanchoBot."
    if ctx.player.restricted or ctx.player.silenced:
        return "Multiplayer is not available while restricted or silenced."
    if ctx.player.match is not None:
        return "Leave your current match before creating a tournament room."
    if (
        sum(
            match is not None and match.tournament_room
            for match in app.state.sessions.matches
        )
        >= 4
    ):
        return "A maximum of 4 tournament rooms may be open."

    name = " ".join(ctx.args).strip()
    if not name or len(name) > 50:
        return "Invalid syntax: !mp make <name> (maximum 50 characters)"
    if any(ord(char) < 32 for char in name):
        return "Room name contains invalid characters."

    match_id = app.state.sessions.matches.get_free()
    if match_id is None:
        return "Failed to create match (no slots available)."

    chat = Channel(
        name=f"#multi_{match_id}",
        topic=f"MID {match_id}'s multiplayer channel.",
        auto_join=False,
        instance=True,
    )
    match = Match(
        id=match_id,
        name=name,
        password=secrets.token_hex(8),
        has_public_history=not private,
        map_name="",
        map_id=0,
        map_md5="",
        host_id=ctx.player.id,
        mode=GameMode.VANILLA_OSU,
        mods=Mods.NOMOD,
        win_condition=MatchWinConditions.score,
        team_type=MatchTeamTypes.head_to_head,
        freemods=False,
        seed=0,
        chat_channel=chat,
    )
    match.creator_id = ctx.player.id
    match.creator = ctx.player
    match.host_reference = ctx.player
    match.tournament_room = True
    app.state.sessions.matches[match_id] = match
    app.state.sessions.channels.append(chat)

    lobby = app.state.sessions.channels.get_by_name("#lobby")
    if lobby is not None:
        lobby.enqueue(app.packets.new_match(match))

    if not ctx.player.join_match(match, match.passwd):
        app.state.sessions.matches.remove(match)
        app.state.sessions.channels.remove(chat)
        if lobby is not None:
            lobby.enqueue(app.packets.dispose_match(match_id))
        return "Failed to join the new tournament room."

    return f"Created {match.embed}. Invite players with !mp invite <username>."


@mp_commands.add(Privileges.UNRESTRICTED)
async def mp_make(ctx: Context) -> str | None:
    """Create a tournament room that remains open when empty."""
    return await _make_tournament_room(ctx, private=False)


@mp_commands.add(Privileges.UNRESTRICTED)
async def mp_makeprivate(ctx: Context) -> str | None:
    """Create a tournament room whose match history is private."""
    return await _make_tournament_room(ctx, private=True)


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["h"])
async def mp_help(ctx: Context) -> str | None:
    """Show all documented multiplayer commands the player can access."""
    prefix = app.settings.COMMAND_PREFIX
    examples = {
        "make": "make Weekly tournament",
        "makeprivate": "makeprivate Scrim room",
        "start": "start force",
        "abort": "abort",
        "map": "map 123456 0",
        "mods": "mods HD HR",
        "freemods": "freemods on",
        "name": "name Finals lobby",
        "size": "size 8",
        "set": "set team_vs score 4",
        "move": "move Player 2",
        "team": "team Player red",
        "password": "password roompass",
        "timer": "timer 10",
        "kick": "kick Player",
        "ban": "ban Player",
        "unbanplayer": "unbanplayer #123",
        "host": "host Player",
        "autohost": "autohost on",
        "invite": "invite Player",
        "addref": "addref Player",
        "removeref": "removeref Player",
        "listrefs": "listrefs",
        "scrim": "scrim bo7",
        "rematch": "rematch",
        "loadpool": "loadpool OWC",
        "unloadpool": "unloadpool",
        "pick": "pick NM1",
        "banmap": "banmap HD2",
        "unban": "unban HD2",
    }

    for cmd in mp_commands.commands:
        if not cmd.doc or (
            ctx.player.priv & cmd.priv != cmd.priv
            and not ctx.player.priv & Privileges.TOURNEY_MANAGER
        ):
            # no doc, or insufficient permissions.
            continue

        trigger = cmd.triggers[0]
        example = examples.get(trigger, trigger)
        ctx.player.send_bot(
            f"{prefix}mp {trigger}: {cmd.doc} | Example: {prefix}mp {example}",
        )

    return None


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["st"])
@ensure_match
async def mp_start(ctx: Context, match: Match) -> str | None:
    """Start the current multiplayer match, with any players ready."""
    if len(ctx.args) > 1:
        return "Invalid syntax: !mp start <force/seconds>"

    # this command can be used in a few different ways;
    # !mp start: start the match now (make sure all players are ready)
    # !mp start force: start the match now (don't check for ready)
    # !mp start N: start the match in N seconds (don't check for ready)
    # !mp start cancel: cancel the current match start timer

    if not ctx.args:
        # !mp start
        if match.starting is not None:
            time_remaining = int(match.starting["time"] - time.time())
            return f"Match starting in {time_remaining} seconds."

        if any([s.status == SlotStatus.not_ready for s in match.slots]):
            return "Not all players are ready (`!mp start force` to override)."
    else:
        if ctx.args[0].isdecimal():
            # !mp start N
            if match.starting is not None:
                time_remaining = int(match.starting["time"] - time.time())
                return f"Match starting in {time_remaining} seconds."

            # !mp start <seconds>
            duration = int(ctx.args[0])
            if not 0 < duration <= 300:
                return "Timer range is 1-300 seconds."

            def _start() -> None:
                """Remove any pending timers & start the match."""
                # remove start & alert timers
                match.starting = None

                # make sure player didn't leave the
                # match since queueing this start lol...
                if (
                    not match.tournament_room
                    and ctx.player not in {slot.player for slot in match.slots}
                    and not ctx.player.priv & Privileges.TOURNEY_MANAGER
                ):
                    match.chat.send_bot("Player left match? (cancelled)")
                    return

                match.start()
                match.chat.send_bot("Good luck, have fun!")

            def _alert_start(t: int) -> None:
                """Alert the match of the impending start."""
                match.chat.send_bot(f"Match starting in {t} seconds.")

            # add timers to our match object,
            # so we can cancel them if needed.
            starting: StartingTimers = {
                "start": app.state.loop.call_later(duration, _start),
                "alerts": [
                    app.state.loop.call_later(duration - t, _alert_start, t)
                    for t in (60, 30, 10, 5, 4, 3, 2, 1)
                    if t < duration
                ],
                "time": time.time() + duration,
            }
            match.starting = starting

            return f"Match will start in {duration} seconds."
        elif ctx.args[0] in ("cancel", "c"):
            # !mp start cancel
            if match.starting is None:
                return "Match timer not active!"

            match.starting["start"].cancel()
            for alert in match.starting["alerts"]:
                alert.cancel()
            match.starting = None

            return "Match timer cancelled."
        elif ctx.args[0] not in ("force", "f"):
            return "Invalid syntax: !mp start <force/seconds>"
        # !mp start force simply passes through

    match.start()
    return "Good luck, have fun!"


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["a"])
@ensure_match
async def mp_abort(ctx: Context, match: Match) -> str | None:
    """Abort the current in-progress multiplayer match."""
    if not match.in_progress:
        return "Abort what?"

    match.unready_players(expected=SlotStatus.playing)
    match.reset_players_loaded_status()

    match.in_progress = False
    match.enqueue(app.packets.match_abort())
    match.enqueue_state()
    return "Match aborted."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_map(ctx: Context, match: Match) -> str | None:
    """Set the current match's beatmap and optional play mode."""
    if len(ctx.args) not in (1, 2) or not ctx.args[0].isdecimal():
        return "Invalid syntax: !mp map <beatmapid> [<playmode>]"
    if len(ctx.args) == 2 and (
        not ctx.args[1].isdecimal() or int(ctx.args[1]) not in range(4)
    ):
        return "Play mode must be 0 (osu!), 1 (Taiko), 2 (Catch), or 3 (Mania)."

    map_id = int(ctx.args[0])
    mode = GameMode(int(ctx.args[1])) if len(ctx.args) == 2 else None

    if map_id == match.map_id:
        if mode is None or mode == match.mode:
            return "Map already selected."
        match.mode = mode
    else:
        bmap = await Beatmap.from_bid(map_id)
        if not bmap:
            return "Beatmap not found."

        match.map_id = bmap.id
        match.map_md5 = bmap.md5
        match.map_name = bmap.full_name
        match.mode = mode if mode is not None else bmap.mode

    match.enqueue_state()
    return None


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_mods(ctx: Context, match: Match) -> str | None:
    """Replace the match mods; accepts multiple mods or Freemod."""
    if not ctx.args:
        return "Invalid syntax: !mp mods <mod> [<mod> ...]"

    freemods = any(arg.casefold() == "freemod" for arg in ctx.args)
    if any(len(arg) % 2 != 0 for arg in ctx.args if arg.casefold() != "freemod"):
        return "Invalid mod."
    mod_args = [arg for arg in ctx.args if arg.casefold() != "freemod"]
    if len(mod_args) == 1 and mod_args[0].casefold() == "none":
        mod_args = []
    elif any(arg.casefold() == "none" for arg in mod_args):
        return "None cannot be combined with other mods."
    for arg in mod_args:
        for index in range(0, len(arg), 2):
            if arg[index : index + 2].upper() not in modstr2mod_dict:
                return "Invalid mod."

    mods = Mods.from_modstr("".join(mod_args))
    mods = mods.filter_invalid_combos(match.mode.as_vanilla)

    if freemods:
        match.freemods = True
        for slot in match.slots:
            if slot.player is not None:
                slot.mods = mods & ~SPEED_CHANGING_MODS
        match.mods = mods & SPEED_CHANGING_MODS
    else:
        match.freemods = False
        match.mods = mods
        for slot in match.slots:
            slot.mods = Mods.NOMOD

    match.enqueue_state()
    return "Match mods updated."


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["fm", "freemod"])
@ensure_match
async def mp_freemods(ctx: Context, match: Match) -> str | None:
    """Toggle freemods status for the match."""
    if len(ctx.args) != 1 or ctx.args[0] not in ("on", "off"):
        return "Invalid syntax: !mp freemods <on/off>"

    if ctx.args[0] == "on":
        # central mods -> all players mods.
        match.freemods = True

        for s in match.slots:
            if s.player is not None:
                # the slot takes any non-speed
                # changing mods from the match.
                s.mods = match.mods & ~SPEED_CHANGING_MODS

        match.mods &= SPEED_CHANGING_MODS
    else:
        # host mods -> central mods.
        match.freemods = False

        host_slot = match.get_host_slot()

        # the match keeps any speed-changing mods,
        # and also takes any mods the host has enabled.
        match.mods &= SPEED_CHANGING_MODS
        if host_slot is not None:
            match.mods |= host_slot.mods

        for s in match.slots:
            if s.player is not None:
                s.mods = Mods.NOMOD

    match.enqueue_state()
    return "Match freemod status updated."


def _is_match_creator_or_host(player: Player, match: Match) -> bool:
    return bool(
        player.priv & Privileges.TOURNEY_MANAGER
        or player.id == match.host_id
        or (match.tournament_room and player.id == match.creator_id),
    )


def _match_size(match: Match) -> int:
    return match.size


def _set_match_size(match: Match, size: int) -> str | None:
    if not 1 <= size <= len(match.slots):
        return "Slot count must be between 1 and 16."
    if any(slot.player is not None for slot in match.slots[size:]):
        return "Move or remove players from the slots that would be closed first."

    for index, slot in enumerate(match.slots):
        if slot.player is None:
            slot.status = SlotStatus.open if index < size else SlotStatus.locked
    match.size = size
    return None


def _find_online_mp_player(value: str) -> Player | None:
    if value.startswith("#") and value[1:].isdecimal():
        return app.state.sessions.players.get(id=int(value[1:]))
    return app.state.sessions.players.get(name=value.replace("_", " "))


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_name(ctx: Context, match: Match) -> str | None:
    """Change the match name."""
    name = " ".join(ctx.args).strip()
    if not name or len(name) > 50:
        return "Invalid syntax: !mp name <title> (maximum 50 characters)"
    if any(ord(char) < 32 for char in name):
        return "Room name contains invalid characters."

    match.name = name
    match.enqueue_state()
    return "Match name updated."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_size(ctx: Context, match: Match) -> str | None:
    """Set the number of available room slots."""
    if len(ctx.args) != 1 or not ctx.args[0].isdecimal():
        return "Invalid syntax: !mp size <size>"

    error = _set_match_size(match, int(ctx.args[0]))
    if error is not None:
        return error

    match.enqueue_state()
    return "Match size updated."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_set(ctx: Context, match: Match) -> str | None:
    """Set the team mode, score mode, and optional slot count."""
    if not 1 <= len(ctx.args) <= 3 or any(not arg.isdecimal() for arg in ctx.args):
        return "Invalid syntax: !mp set <teammode> [<scoremode>] [<size>]"

    team_mode = int(ctx.args[0])
    if team_mode not in range(4):
        return "Team mode must be between 0 and 3."

    score_mode = match.win_condition
    if len(ctx.args) >= 2:
        if int(ctx.args[1]) not in range(4):
            return "Score mode must be between 0 and 3."
        score_mode = MatchWinConditions(int(ctx.args[1]))

    if len(ctx.args) == 3:
        error = _set_match_size(match, int(ctx.args[2]))
        if error is not None:
            return error

    match.team_type = MatchTeamTypes(team_mode)
    match.win_condition = score_mode
    if match.team_type in (MatchTeamTypes.head_to_head, MatchTeamTypes.tag_coop):
        team = MatchTeams.neutral
    else:
        team = MatchTeams.red
    for slot in match.slots:
        if slot.player is not None:
            slot.team = team

    match.enqueue_state()
    return "Match settings updated."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_move(ctx: Context, match: Match) -> str | None:
    """Move a player to a different 1-indexed room slot."""
    if len(ctx.args) != 2 or not ctx.args[1].isdecimal():
        return "Invalid syntax: !mp move <username> <slot>"
    if match.in_progress:
        return "Players cannot be moved while a match is in progress."

    player = _find_online_mp_player(ctx.args[0])
    if player is None or player.match is not match:
        return "Player not found in this room."

    target_index = int(ctx.args[1]) - 1
    if not 0 <= target_index < len(match.slots):
        return "Slot must be between 1 and 16."

    source = match.get_slot(player)
    assert source is not None
    target = match.slots[target_index]
    if source is target:
        return "Player is already in that slot."
    if target.player is not None or target.status == SlotStatus.locked:
        return "That slot is not available."

    target.copy_from(source)
    source.reset()
    match.enqueue_state()
    return "Player moved."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_team(ctx: Context, match: Match) -> str | None:
    """Assign a player to the red or blue team."""
    if len(ctx.args) != 2:
        return "Invalid syntax: !mp team <username> <red/blue>"

    player = _find_online_mp_player(ctx.args[0])
    if player is None or player.match is not match:
        return "Player not found in this room."

    colour = ctx.args[1].casefold()
    if colour not in ("red", "blue"):
        return "Team must be red or blue."

    slot = match.get_slot(player)
    assert slot is not None
    slot.team = MatchTeams.red if colour == "red" else MatchTeams.blue
    match.enqueue_state()
    return f"{player.name} moved to the {colour} team."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_settings(ctx: Context, match: Match) -> str | None:
    """Display the current room settings."""
    host = match.host
    host_name = host.name if host is not None else "None"
    return "\n".join(
        (
            f"{match.name} (#{match.id})",
            f"Host: {host_name}",
            f"Map: {match.map_name or 'None'}",
            f"Mode: {GAMEMODE_REPR_LIST[match.mode]}",
            f"Mods: {match.mods!r}{' (Freemod)' if match.freemods else ''}",
            f"Team mode: {match.team_type.name}",
            f"Score mode: {match.win_condition.name}",
            f"Slots: {_match_size(match)}",
        ),
    )


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_clearhost(ctx: Context, match: Match) -> str | None:
    """Clear the room's host."""
    if not _is_match_creator_or_host(ctx.player, match):
        return "Only the room creator or host can clear the host."

    match.host_id = 0
    match.enqueue_state()
    return "Match host cleared."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_password(ctx: Context, match: Match) -> str | None:
    """Set or remove the room password."""
    if len(ctx.args) > 1:
        return "Invalid syntax: !mp password [<password>]"

    password = ctx.args[0] if ctx.args else ""
    if len(password) > 32:
        return "Password must be 32 characters or fewer."
    match.passwd = password
    match.enqueue_state()
    return "Match password updated."


def _cancel_match_timers(match: Match) -> None:
    for handle in match.timer_handles:
        handle.cancel()
    match.timer_handles.clear()

    if match.starting is not None:
        match.starting["start"].cancel()
        for handle in match.starting["alerts"]:
            handle.cancel()
        match.starting = None


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_timer(ctx: Context, match: Match) -> str | None:
    """Start a room countdown timer (30 seconds by default)."""
    if len(ctx.args) > 1 or (len(ctx.args) == 1 and not ctx.args[0].isdecimal()):
        return "Invalid syntax: !mp timer [<time>]"
    if match.timer_handles:
        return "A timer is already running; use !mp aborttimer to stop it."

    duration = int(ctx.args[0]) if ctx.args else 30
    if not 1 <= duration <= 3600:
        return "Timer duration must be between 1 and 3600 seconds."

    alert_times = sorted(
        {time for time in (60, 30, 10, 5, 4, 3, 2, 1) if time < duration},
        reverse=True,
    )
    for remaining in alert_times:
        match.timer_handles.append(
            app.state.loop.call_later(
                duration - remaining,
                match.chat.send_bot,
                f"Timer: {remaining} seconds remaining.",
            ),
        )

    def finish_timer() -> None:
        match.timer_handles.clear()
        match.chat.send_bot("Timer finished.")

    match.timer_handles.append(
        app.state.loop.call_later(duration, finish_timer),
    )
    return f"Timer started for {duration} seconds."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_aborttimer(ctx: Context, match: Match) -> str | None:
    """Stop the countdown and match start timers."""
    if not match.timer_handles and match.starting is None:
        return "No active timer."

    _cancel_match_timers(match)
    return "Timer cancelled."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_kick(ctx: Context, match: Match) -> str | None:
    """Kick a player from the room."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !mp kick <username>"
    target = _find_online_mp_player(ctx.args[0])
    if target is None or target.match is not match:
        return "Player not found in this room."

    target.leave_match()
    return f"{target.name} was kicked from the room."


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["banplayer"])
@ensure_match
async def mp_ban(ctx: Context, match: Match) -> str | None:
    """Ban a player from rejoining the room."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !mp ban <username>"

    target = _find_online_mp_player(ctx.args[0])
    if target is None:
        value = ctx.args[0]
        if not value.startswith("#") or not value[1:].isdecimal():
            return "Player not found; use #<userid> to ban an offline player."
        target_id = int(value[1:])
    else:
        target_id = target.id
        if target.match is not match:
            return "Player is not in this room."

    match.banned_players.add(target_id)
    match.invited_players.discard(target_id)
    if target is not None:
        target.leave_match()
        return f"{target.name} was banned from the room."
    return f"User #{target_id} was banned from the room."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_unbanplayer(ctx: Context, match: Match) -> str | None:
    """Unban a player from the room."""
    if (
        len(ctx.args) != 1
        or not ctx.args[0].startswith("#")
        or not ctx.args[0][1:].isdecimal()
    ):
        return "Invalid syntax: !mp unbanplayer #<userid>"
    player_id = int(ctx.args[0][1:])
    if player_id not in match.banned_players:
        return f"User #{player_id} is not banned from the room."
    match.banned_players.remove(player_id)
    return f"User #{player_id} may rejoin the room."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_close(ctx: Context, match: Match) -> str | None:
    """Close a tournament room."""
    if match.tournament_room and ctx.player.id != match.creator_id:
        if not ctx.player.priv & Privileges.TOURNEY_MANAGER:
            return "Only the room creator can close this tournament room."
    elif not match.tournament_room and not _is_match_creator_or_host(ctx.player, match):
        return "Only the host can close this room."

    match.chat.send_bot(f"Room closed by {ctx.player.name}.")
    _cancel_match_timers(match)
    for player in tuple(match.chat.players):
        if player.match is not match:
            player.leave_channel(match.chat)
    match.tourney_clients.clear()
    match.tournament_room = False
    for player in tuple(match.chat.players):
        player.leave_match()

    if app.state.sessions.matches[match.id] is match:
        app.state.sessions.matches.remove(match)
        if match.chat in app.state.sessions.channels:
            app.state.sessions.channels.remove(match.chat)
        lobby = app.state.sessions.channels.get_by_name("#lobby")
        if lobby is not None:
            lobby.enqueue(app.packets.dispose_match(match.id))
    return "Match closed."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_host(ctx: Context, match: Match) -> str | None:
    """Set the current match's current host by id."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !mp host <name>"

    target = _find_online_mp_player(ctx.args[0])
    if not target:
        return "Could not find a user by that name."

    if target.id == match.host_id:
        return "They're already host, silly!"

    if target not in {slot.player for slot in match.slots}:
        return "Found no such player in the match."

    match.host_id = target.id
    match.host_reference = target

    target.enqueue(app.packets.match_transfer_host())
    match.enqueue_state(lobby=True)
    return "Match host updated."


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["auto-host", "ah"])
@ensure_match
async def mp_autohost(ctx: Context, match: Match) -> str | None:
    """Toggle automatic host rotation after each multiplayer game."""
    if not _is_match_creator_or_host(ctx.player, match):
        return "Only the room creator or host can change auto-host."

    if len(ctx.args) > 1:
        return "Invalid syntax: !mp autohost [on|off]"

    if ctx.args:
        value = ctx.args[0].lower()
        if value not in ("on", "off"):
            return "Invalid syntax: !mp autohost [on|off]"
        match.auto_host = value == "on"
    else:
        match.auto_host = not match.auto_host

    state = "enabled" if match.auto_host else "disabled"
    return f"Auto-host rotation {state}."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_randpw(ctx: Context, match: Match) -> str | None:
    """Randomize the current match's password."""
    match.passwd = secrets.token_hex(8)
    return "Match password randomized."


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["inv"])
@ensure_match
async def mp_invite(ctx: Context, match: Match) -> str | None:
    """Invite a player to the current match by name."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !mp invite <name>"

    target = _find_online_mp_player(ctx.args[0])
    if not target:
        return "Could not find a user by that name."

    if target is app.state.sessions.bot:
        return "I'm too busy!"

    if target is ctx.player:
        return "You can't invite yourself!"

    match.invited_players.add(target.id)
    target.enqueue(app.packets.match_invite(ctx.player, target.name))
    return f"Invited {target} to the match."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_addref(ctx: Context, match: Match) -> str | None:
    """Add one or more match referees."""
    if not ctx.args:
        return "Invalid syntax: !mp addref <username> [<username> ...]"
    if (
        ctx.player.id != match.creator_id
        and not ctx.player.priv & Privileges.TOURNEY_MANAGER
    ):
        return "Only the room creator can add referees."
    targets: list[Player] = []
    seen_ids: set[int] = set()
    for name in ctx.args:
        target = _find_online_mp_player(name)
        if target is None:
            return f"Could not find a user by that name: {name}."
        if target not in {slot.player for slot in match.slots}:
            return f"{target.name} must be in the current match."
        if target in match.refs or target.id in seen_ids:
            return f"{target.name} is already a match referee."
        targets.append(target)
        seen_ids.add(target.id)

    if len(match.referees) + len(targets) > 8:
        return "A maximum of 8 referees may be added."

    match.referees.update(targets)
    return f"Added referees: {', '.join(target.name for target in targets)}."


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["rmref"])
@ensure_match
async def mp_removeref(ctx: Context, match: Match) -> str | None:
    """Remove one or more match referees."""
    if not ctx.args:
        return "Invalid syntax: !mp removeref <username> [<username> ...]"
    if (
        ctx.player.id != match.creator_id
        and not ctx.player.priv & Privileges.TOURNEY_MANAGER
    ):
        return "Only the room creator can remove referees."

    removed: list[str] = []
    for name in ctx.args:
        target = _find_online_mp_player(name)
        if target is None:
            return f"Could not find a user by that name: {name}."
        if target.id == match.host_id:
            return f"{target.name} is the host and cannot be removed as a referee."
        if target not in match.referees:
            return f"{target.name} is not a match referee."
        match.referees.remove(target)
        removed.append(target.name)

    return f"Removed referees: {', '.join(removed)}."


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["listrefs"])
@ensure_match
async def mp_listref(ctx: Context, match: Match) -> str | None:
    """List all added referees from the current match."""
    if not match.referees:
        return "No referees have been added."
    return ", ".join(map(str, match.referees)) + "."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_lock(ctx: Context, match: Match) -> str | None:
    """Lock all unused slots in the current match."""
    for slot in match.slots:
        if slot.status == SlotStatus.open:
            slot.status = SlotStatus.locked

    match.enqueue_state()
    return "All unused slots locked."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_unlock(ctx: Context, match: Match) -> str | None:
    """Unlock locked slots in the current match."""
    for slot in match.slots[: match.size]:
        if slot.status == SlotStatus.locked:
            slot.status = SlotStatus.open

    match.enqueue_state()
    return "All locked slots unlocked."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_teams(ctx: Context, match: Match) -> str | None:
    """Change the team type for the current match."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !mp teams <type>"

    team_type = ctx.args[0]

    if team_type in ("ffa", "freeforall", "head-to-head"):
        match.team_type = MatchTeamTypes.head_to_head
    elif team_type in ("tag", "coop", "co-op", "tag-coop"):
        match.team_type = MatchTeamTypes.tag_coop
    elif team_type in ("teams", "team-vs", "teams-vs"):
        match.team_type = MatchTeamTypes.team_vs
    elif team_type in ("tag-teams", "tag-team-vs", "tag-teams-vs"):
        match.team_type = MatchTeamTypes.tag_team_vs
    else:
        return "Unknown team type. (ffa, tag, teams, tag-teams)"

    # find the new appropriate default team.
    # defaults are (ffa: neutral, teams: red).
    if match.team_type in (MatchTeamTypes.head_to_head, MatchTeamTypes.tag_coop):
        new_t = MatchTeams.neutral
    else:
        new_t = MatchTeams.red

    # change each active slots team to
    # fit the correspoding team type.
    for s in match.slots:
        if s.player is not None:
            s.team = new_t

    if match.is_scrimming:
        # reset score if scrimming.
        match.reset_scrim()

    match.enqueue_state()
    return "Match team type updated."


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["cond"])
@ensure_match
async def mp_condition(ctx: Context, match: Match) -> str | None:
    """Change the win condition for the match."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !mp condition <type>"

    cond = ctx.args[0]

    if cond == "pp":
        # special case - pp can't actually be used as an ingame
        # win condition, but bancho.py allows it to be passed into
        # this command during a scrims to use pp as a win cond.
        if not match.is_scrimming:
            return "PP is only useful as a win condition during scrims."
        if match.use_pp_scoring:
            return "PP scoring already enabled."

        match.use_pp_scoring = True
    else:
        if match.use_pp_scoring:
            match.use_pp_scoring = False

        if cond == "score":
            match.win_condition = MatchWinConditions.score
        elif cond in ("accuracy", "acc"):
            match.win_condition = MatchWinConditions.accuracy
        elif cond == "combo":
            match.win_condition = MatchWinConditions.combo
        elif cond in ("scorev2", "v2"):
            match.win_condition = MatchWinConditions.scorev2
        else:
            return "Invalid win condition. (score, acc, combo, scorev2, *pp)"

    match.enqueue_state(lobby=False)
    return "Match win condition updated."


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["autoref"])
@ensure_match
async def mp_scrim(ctx: Context, match: Match) -> str | None:
    """Start a scrim in the current match."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !mp scrim <bo#>"

    r_match = regexes.BEST_OF.fullmatch(ctx.args[0])
    if not r_match:
        return "Invalid syntax: !mp scrim <bo#>"

    best_of = int(r_match[1])
    if not 0 <= best_of < 16:
        return "Best of must be in range 0-15."

    winning_pts = (best_of // 2) + 1

    if winning_pts != 0:
        # setting to real num
        if match.is_scrimming:
            return "Already scrimming!"

        if best_of % 2 == 0:
            return "Best of must be an odd number!"

        match.is_scrimming = True
        msg = (
            f"A scrimmage has been started by {ctx.player.name}; "
            f"first to {winning_pts} points wins. Best of luck!"
        )
    else:
        # setting to 0
        if not match.is_scrimming:
            return "Not currently scrimming!"

        match.is_scrimming = False
        match.reset_scrim()
        msg = "Scrimming cancelled."

    match.winning_pts = winning_pts
    return msg


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["end"])
@ensure_match
async def mp_endscrim(ctx: Context, match: Match) -> str | None:
    """End the current matches ongoing scrim."""
    if not match.is_scrimming:
        return "Not currently scrimming!"

    match.is_scrimming = False
    match.reset_scrim()
    return "Scrimmage ended."  # TODO: final score (get_score method?)


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["rm"])
@ensure_match
async def mp_rematch(ctx: Context, match: Match) -> str | None:
    """Restart a scrim, or roll back previous match point."""
    if ctx.args:
        return "Invalid syntax: !mp rematch"

    if not _is_match_creator_or_host(ctx.player, match):
        return "Only available to the host."

    if not match.is_scrimming:
        if match.winning_pts == 0:
            msg = "No scrim to rematch; to start one, use !mp scrim."
        else:
            # re-start scrimming with old points
            match.is_scrimming = True
            msg = (
                f"A rematch has been started by {ctx.player.name}; "
                f"first to {match.winning_pts} points wins. Best of luck!"
            )
    else:
        # reset the last match point awarded
        if not match.winners:
            return "No match points have yet been awarded!"

        recent_winner = match.winners[-1]
        if recent_winner is None:
            return "The last point was a tie!"

        match.match_points[recent_winner] -= 1  # TODO: team name
        match.winners.pop()

        msg = f"A point has been deducted from {recent_winner}."

    return msg


@mp_commands.add(Privileges.ADMINISTRATOR, aliases=["f"], hidden=True)
@ensure_match
async def mp_force(ctx: Context, match: Match) -> str | None:
    """Force a player into the current match by name."""
    # NOTE: this overrides any limits such as silences or passwd.
    if len(ctx.args) != 1:
        return "Invalid syntax: !mp force <name>"

    target = app.state.sessions.players.get(name=ctx.args[0])
    if not target:
        return "Could not find a user by that name."

    target.join_match(match, match.passwd)
    return "Welcome."


# mappool-related mp commands


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["lp"])
@ensure_match
async def mp_loadpool(ctx: Context, match: Match) -> str | None:
    """Load a mappool into the current match."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !mp loadpool <name>"

    if not _is_match_creator_or_host(ctx.player, match):
        return "Only available to the host."

    name = ctx.args[0]

    tourney_pool = await _get_tourney_pools_service().fetch_tourney_pool_by_name(
        name,
    )
    if tourney_pool is None:
        return "Could not find a pool by that name!"

    if match.tourney_pool is not None and match.tourney_pool.id == tourney_pool.id:
        return f"{tourney_pool.name} already selected!"

    match.tourney_pool = tourney_pool
    return f"{tourney_pool.name} selected."


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["ulp"])
@ensure_match
async def mp_unloadpool(ctx: Context, match: Match) -> str | None:
    """Unload the current matches mappool."""
    if ctx.args:
        return "Invalid syntax: !mp unloadpool"

    if not _is_match_creator_or_host(ctx.player, match):
        return "Only available to the host."

    if not match.tourney_pool:
        return "No mappool currently selected!"

    match.tourney_pool = None
    return "Mappool unloaded."


@mp_commands.add(Privileges.UNRESTRICTED, aliases=["banmap"])
@ensure_match
async def mp_banpick(ctx: Context, match: Match) -> str | None:
    """Ban a pick in the currently loaded mappool."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !mp ban <pick>"

    if not match.tourney_pool:
        return "No pool currently selected!"

    mods_slot = ctx.args[0]

    # separate mods & slot
    r_match = regexes.MAPPOOL_PICK.fullmatch(mods_slot)
    if not r_match:
        return "Invalid pick syntax; correct example: HD2"

    # not calling mods.filter_invalid_combos here intentionally.
    mods = Mods.from_modstr(r_match[1])
    slot = int(r_match[2])

    map_pick = await _get_tourney_pools_service().fetch_pool_map_pick(
        pool_id=match.tourney_pool.id,
        mods=mods,
        slot=slot,
    )
    if map_pick is None:
        return f"Found no {mods_slot} pick in the pool."

    if (mods, slot) in match.bans:
        return "That pick is already banned!"

    match.bans.add((mods, slot))
    return f"{mods_slot} banned."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_unban(ctx: Context, match: Match) -> str | None:
    """Unban a pick in the currently loaded mappool."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !mp unban <pick>"

    if not match.tourney_pool:
        return "No pool currently selected!"

    mods_slot = ctx.args[0]

    # separate mods & slot
    r_match = regexes.MAPPOOL_PICK.fullmatch(mods_slot)
    if not r_match:
        return "Invalid pick syntax; correct example: HD2"

    # not calling mods.filter_invalid_combos here intentionally.
    mods = Mods.from_modstr(r_match[1])
    slot = int(r_match[2])

    map_pick = await _get_tourney_pools_service().fetch_pool_map_pick(
        pool_id=match.tourney_pool.id,
        mods=mods,
        slot=slot,
    )
    if map_pick is None:
        return f"Found no {mods_slot} pick in the pool."

    if (mods, slot) not in match.bans:
        return "That pick is not currently banned!"

    match.bans.remove((mods, slot))
    return f"{mods_slot} unbanned."


@mp_commands.add(Privileges.UNRESTRICTED)
@ensure_match
async def mp_pick(ctx: Context, match: Match) -> str | None:
    """Pick a map from the currently loaded mappool."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !mp pick <pick>"

    if not match.tourney_pool:
        return "No pool currently loaded!"

    mods_slot = ctx.args[0]

    # separate mods & slot
    r_match = regexes.MAPPOOL_PICK.fullmatch(mods_slot)
    if not r_match:
        return "Invalid pick syntax; correct example: HD2"

    # not calling mods.filter_invalid_combos here intentionally.
    mods = Mods.from_modstr(r_match[1])
    slot = int(r_match[2])

    map_pick = await _get_tourney_pools_service().fetch_pool_map_pick(
        pool_id=match.tourney_pool.id,
        mods=mods,
        slot=slot,
    )
    if map_pick is None:
        return f"Found no {mods_slot} pick in the pool."

    if (mods, slot) in match.bans:
        return f"{mods_slot} has been banned from being picked."

    bmap = await Beatmap.from_bid(map_pick.map_id)
    if not bmap:
        return f"Found no beatmap for {mods_slot} pick."

    match.map_md5 = bmap.md5
    match.map_id = bmap.id
    match.map_name = bmap.full_name

    # TODO: some kind of abstraction allowing
    # for something like !mp pick fm.
    if match.freemods:
        # if freemods are enabled, disable them.
        match.freemods = False

        for s in match.slots:
            if s.player is not None:
                s.mods = Mods.NOMOD

    # update match mods to the picked map.
    match.mods = mods

    match.enqueue_state()

    return f"Picked {bmap.embed}. ({mods_slot})"


""" Mappool management commands
# The commands below are for event managers
# and tournament hosts/referees to help automate
# tedious processes of running tournaments.
"""


def _get_tourney_pools_service() -> TourneyPoolsService:
    repositories = get_legacy_repositories()
    return TourneyPoolsService(
        tourney_pools=repositories.tourney_pools,
        tourney_pool_maps=repositories.tourney_pool_maps,
        database=app.state.services.database,
    )


@pool_commands.add(Privileges.TOURNEY_MANAGER, aliases=["h"], hidden=True)
async def pool_help(ctx: Context) -> str | None:
    """Show all documented mappool commands the player can access."""
    prefix = app.settings.COMMAND_PREFIX
    cmds = []

    for cmd in pool_commands.commands:
        if not cmd.doc or ctx.player.priv & cmd.priv != cmd.priv:
            # no doc, or insufficient permissions.
            continue

        cmds.append(f"{prefix}pool {cmd.triggers[0]}: {cmd.doc}")

    return "\n".join(cmds)


@pool_commands.add(Privileges.TOURNEY_MANAGER, aliases=["c"], hidden=True)
async def pool_create(ctx: Context) -> str | None:
    """Add a new mappool to the database."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !pool create <name>"

    name = ctx.args[0]

    result = await _get_tourney_pools_service().create_pool(
        name=name,
        created_by=ctx.player.id,
    )
    if result.code is CreatePoolResultCode.NAME_TAKEN:
        return "Pool already exists by that name!"

    return f"{name} created."


@pool_commands.add(Privileges.TOURNEY_MANAGER, aliases=["del", "d"], hidden=True)
async def pool_delete(ctx: Context) -> str | None:
    """Remove a mappool from the database."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !pool delete <name>"

    name = ctx.args[0]

    tourney_pools_service = _get_tourney_pools_service()
    existing_pool = await tourney_pools_service.fetch_tourney_pool_by_name(name)
    if existing_pool is None:
        return "Could not find a pool by that name!"

    await tourney_pools_service.delete_pool(existing_pool.id)

    return f"{name} deleted."


@pool_commands.add(Privileges.TOURNEY_MANAGER, aliases=["a"], hidden=True)
async def pool_add(ctx: Context) -> str | None:
    """Add a new map to a mappool in the database."""
    if len(ctx.args) != 2:
        return "Invalid syntax: !pool add <name> <pick>"

    if ctx.player.last_np is None or ctx.player.last_np["bmap"] is None:
        return "Please /np a map first!"

    name, mods_slot = ctx.args
    mods_slot = mods_slot.upper()  # ocd
    bmap = ctx.player.last_np["bmap"]

    # separate mods & slot
    r_match = regexes.MAPPOOL_PICK.fullmatch(mods_slot)
    if not r_match:
        return "Invalid pick syntax; correct example: HD2"

    if len(r_match[1]) % 2 != 0:
        return "Invalid mods."

    # not calling mods.filter_invalid_combos here intentionally.
    mods = Mods.from_modstr(r_match[1])
    slot = int(r_match[2])

    tourney_pools_service = _get_tourney_pools_service()
    tourney_pool = await tourney_pools_service.fetch_tourney_pool_by_name(name)
    if tourney_pool is None:
        return "Could not find a pool by that name!"

    result = await tourney_pools_service.add_map_to_pool(
        pool_id=tourney_pool.id,
        map_id=bmap.id,
        mods=mods,
        slot=slot,
    )
    if result.code is AddPoolMapResultCode.PICK_TAKEN:
        assert result.existing_map_id is not None
        pool_beatmap = await Beatmap.from_bid(result.existing_map_id)
        assert pool_beatmap is not None
        return f"{mods_slot} is already {pool_beatmap.embed}!"
    if result.code is AddPoolMapResultCode.MAP_ALREADY_IN_POOL:
        return f"{bmap.embed} is already in the pool!"

    return f"{bmap.embed} added to {name} as {mods_slot}."


@pool_commands.add(Privileges.TOURNEY_MANAGER, aliases=["rm", "r"], hidden=True)
async def pool_remove(ctx: Context) -> str | None:
    """Remove a map from a mappool in the database."""
    if len(ctx.args) != 2:
        return "Invalid syntax: !pool remove <name> <pick>"

    name, mods_slot = ctx.args
    mods_slot = mods_slot.upper()  # ocd

    # separate mods & slot
    r_match = regexes.MAPPOOL_PICK.fullmatch(mods_slot)
    if not r_match:
        return "Invalid pick syntax; correct example: HD2"

    # not calling mods.filter_invalid_combos here intentionally.
    mods = Mods.from_modstr(r_match[1])
    slot = int(r_match[2])

    tourney_pools_service = _get_tourney_pools_service()
    tourney_pool = await tourney_pools_service.fetch_tourney_pool_by_name(name)
    if tourney_pool is None:
        return "Could not find a pool by that name!"

    map_pick = await tourney_pools_service.remove_map_from_pool(
        pool_id=tourney_pool.id,
        mods=mods,
        slot=slot,
    )
    if map_pick is None:
        return f"Found no {mods_slot} pick in the pool."

    return f"{mods_slot} removed from {name}."


@pool_commands.add(Privileges.TOURNEY_MANAGER, aliases=["l"], hidden=True)
async def pool_list(ctx: Context) -> str | None:
    """List all existing mappools information."""
    tourney_pools = await _get_tourney_pools_service().fetch_tourney_pools()
    if not tourney_pools:
        return "There are currently no pools!"

    l = [f"Mappools ({len(tourney_pools)})"]

    for pool in tourney_pools:
        created_by = await get_legacy_repositories().users.fetch_one(
            id=pool.created_by,
        )
        if created_by is None:
            log(f"Could not find pool creator (Id {pool.created_by}).", Ansi.LRED)
            continue

        l.append(
            f"[{pool.created_at:%Y-%m-%d}] " f"{pool.name}, by {created_by.name}.",
        )

    return "\n".join(l)


@pool_commands.add(Privileges.TOURNEY_MANAGER, aliases=["i"], hidden=True)
async def pool_info(ctx: Context) -> str | None:
    """Get all information for a specific mappool."""
    if len(ctx.args) != 1:
        return "Invalid syntax: !pool info <name>"

    name = ctx.args[0]

    tourney_pool = await _get_tourney_pools_service().fetch_tourney_pool_by_name(
        name,
    )
    if tourney_pool is None:
        return "Could not find a pool by that name!"

    _time = tourney_pool.created_at.strftime("%H:%M:%S%p")
    _date = tourney_pool.created_at.strftime("%Y-%m-%d")
    datetime_fmt = f"Created at {_time} on {_date}"
    l = [
        f"{tourney_pool.id}. {tourney_pool.name}, by {tourney_pool.created_by} | {datetime_fmt}.",
    ]

    for tourney_map in sorted(
        await _get_tourney_pools_service().fetch_tourney_pool_maps(
            pool_id=tourney_pool.id,
        ),
        key=lambda x: (repr(Mods(x.mods)), x.slot),
    ):
        bmap = await Beatmap.from_bid(tourney_map.map_id)
        if bmap is None:
            log(f"Could not find beatmap {tourney_map.map_id}.", Ansi.LRED)
            continue
        l.append(f"{Mods(tourney_map.mods)!r}{tourney_map.slot}: {bmap.embed}")

    return "\n".join(l)


""" Clan managment commands
# The commands below are for managing bancho.py
# clans, for users, clan staff, and server staff.
"""


@clan_commands.add(Privileges.UNRESTRICTED, aliases=["h"])
async def clan_help(ctx: Context) -> str | None:
    """Show all documented clan commands the player can access."""
    prefix = app.settings.COMMAND_PREFIX
    cmds = []

    for cmd in clan_commands.commands:
        if not cmd.doc or ctx.player.priv & cmd.priv != cmd.priv:
            # no doc, or insufficient permissions.
            continue

        cmds.append(f"{prefix}clan {cmd.triggers[0]}: {cmd.doc}")

    return "\n".join(cmds)


def _get_clans_service() -> ClansService:
    repositories = get_legacy_repositories()
    return ClansService(
        clans=repositories.clans,
        users=repositories.users,
        online_players=app.state.sessions.players,
        database=app.state.services.database,
    )


@clan_commands.add(Privileges.UNRESTRICTED, aliases=["c"])
async def clan_create(ctx: Context) -> str | None:
    """Create a clan with a given tag & name."""
    if len(ctx.args) < 2:
        return "Invalid syntax: !clan create <tag> <name>"

    result = await _get_clans_service().create_clan(
        player_id=ctx.player.id,
        tag=ctx.args[0],
        name=" ".join(ctx.args[1:]),
    )
    if result.code is CreateClanResultCode.INVALID_TAG:
        return "Clan tag may be 1-6 characters long."
    if result.code is CreateClanResultCode.INVALID_NAME:
        return "Clan name may be 2-16 characters long."
    if result.code is CreateClanResultCode.ALREADY_IN_CLAN:
        assert result.current_clan is not None
        current_display_name = f"[{result.current_clan.tag}] {result.current_clan.name}"
        return f"You're already a member of {current_display_name}!"
    if result.code is CreateClanResultCode.NAME_TAKEN:
        return "That name has already been claimed by another clan."
    if result.code is CreateClanResultCode.TAG_TAKEN:
        return "That tag has already been claimed by another clan."

    assert result.clan is not None

    # announce clan creation
    announce_chan = app.state.sessions.channels.get_by_name("#announce")
    clan_display_name = f"[{result.clan.tag}] {result.clan.name}"
    if announce_chan:
        msg = f"\x01ACTION founded {clan_display_name}."
        announce_chan.send(msg, sender=ctx.player, to_self=True)

    return f"{clan_display_name} founded."


@clan_commands.add(Privileges.UNRESTRICTED, aliases=["delete", "d"])
async def clan_disband(ctx: Context) -> str | None:
    """Disband a clan (admins may disband others clans)."""
    if ctx.args:
        # disband a specified clan by tag
        if ctx.player not in app.state.sessions.players.staff:
            return "Only staff members may disband the clans of others."

        clan = await get_legacy_repositories().clans.fetch_one(
            tag=" ".join(ctx.args).upper(),
        )
        if not clan:
            return "Could not find a clan by that tag."
    else:
        if ctx.player.clan_id is None:
            return "You're not a member of a clan!"

        # disband the player's clan
        clan = await get_legacy_repositories().clans.fetch_one(
            id=ctx.player.clan_id,
        )
        if not clan:
            return "You're not a member of a clan!"

    disbanded_clan = await _get_clans_service().disband_clan(clan.id)
    assert disbanded_clan is not None

    # announce clan disbanding
    announce_chan = app.state.sessions.channels.get_by_name("#announce")
    clan_display_name = f"[{clan.tag}] {clan.name}"
    if announce_chan:
        msg = f"\x01ACTION disbanded {clan_display_name}."
        announce_chan.send(msg, sender=ctx.player, to_self=True)

    return f"{clan_display_name} disbanded."


@clan_commands.add(Privileges.UNRESTRICTED, aliases=["t"])
async def clan_transfer(ctx: Context) -> str | None:
    """Transfer ownership of your clan to another member."""
    if not ctx.args:
        return "Invalid syntax: !clan transfer <username>"

    result = await _get_clans_service().transfer_clan_ownership(
        owner_id=ctx.player.id,
        target_name=" ".join(ctx.args),
    )
    if result.code is TransferClanResultCode.NOT_CLAN_OWNER:
        return "You must own a clan to transfer its ownership."
    if result.code is TransferClanResultCode.TARGET_NOT_FOUND:
        return "Could not find a member of your clan by that name."
    if result.code is TransferClanResultCode.TARGET_ALREADY_OWNER:
        return "You already own your clan!"

    assert result.clan is not None and result.target is not None
    clan_display_name = f"[{result.clan.tag}] {result.clan.name}"
    return f"Ownership of {clan_display_name} was transferred to {result.target.name}."


@clan_commands.add(Privileges.UNRESTRICTED, aliases=["i"])
async def clan_info(ctx: Context) -> str | None:
    """Lookup information of a clan by tag."""
    if not ctx.args:
        return "Invalid syntax: !clan info <tag>"

    clan = await get_legacy_repositories().clans.fetch_one(
        tag=" ".join(ctx.args).upper(),
    )
    if not clan:
        return "Could not find a clan by that tag."

    clan_display_name = f"[{clan.tag}] {clan.name}"
    msg = [f"{clan_display_name} | Founded {clan.created_at:%b %d, %Y}."]

    # get members privs from sql; hidden (restricted or unverified)
    # members are only listed for staff and for themselves
    clan_members = await get_legacy_repositories().users.fetch_many(
        clan_id=clan.id,
        include_hidden=ctx.player.priv & Privileges.STAFF != 0,
        always_visible_id=ctx.player.id,
    )
    for member in sorted(clan_members, key=lambda m: m.clan_priv, reverse=True):
        priv_str = ("Member", "Officer", "Owner")[member.clan_priv - 1]
        msg.append(f"[{priv_str}] {member.name}")

    return "\n".join(msg)


@clan_commands.add(Privileges.UNRESTRICTED)
async def clan_leave(ctx: Context) -> str | None:
    """Leaves the clan you're in."""
    result = await _get_clans_service().leave_clan(ctx.player.id)
    if result.code is LeaveClanResultCode.NOT_IN_CLAN:
        return "You're not in a clan."
    if result.code is LeaveClanResultCode.OWNER_MUST_TRANSFER:
        return "You must transfer your clan's ownership before leaving it. Alternatively, you can use !clan disband."

    assert result.clan is not None
    clan_display_name = f"[{result.clan.tag}] {result.clan.name}"

    if result.disbanded:
        # announce clan disbanding
        announce_chan = app.state.sessions.channels.get_by_name("#announce")
        if announce_chan:
            msg = f"\x01ACTION disbanded {clan_display_name}."
            announce_chan.send(msg, sender=ctx.player, to_self=True)

    return f"You have successfully left {clan_display_name}."


# TODO: !clan inv, !clan join, !clan leave


@clan_commands.add(Privileges.UNRESTRICTED, aliases=["l"])
async def clan_list(ctx: Context) -> str | None:
    """List all existing clans' information."""
    if ctx.args:
        if len(ctx.args) != 1 or not ctx.args[0].isdecimal():
            return "Invalid syntax: !clan list (page)"
        else:
            offset = 25 * int(ctx.args[0])
    else:
        offset = 0

    clans = get_legacy_repositories().clans
    num_clans = await clans.fetch_count()
    if offset >= num_clans:
        return "No clans found."

    page = offset // 25 + 1
    all_clans = await clans.fetch_many(page=page, page_size=25)

    msg = [f"bancho.py clans listing ({num_clans} total)."]

    for idx, clan in enumerate(all_clans, offset):
        clan_display_name = f"[{clan.tag}] {clan.name}"
        msg.append(f"{idx + 1}. {clan_display_name}")

    return "\n".join(msg)


class CommandResponse(TypedDict):
    resp: str | None
    hidden: bool


async def process_commands(
    player: Player,
    target: Channel | Player,
    msg: str,
) -> CommandResponse | None:
    prefix_len = len(app.settings.COMMAND_PREFIX)
    trigger, *args = msg[prefix_len:].strip().split(" ")

    # case-insensitive triggers
    trigger = trigger.lower()

    # check if any command sets match.
    commands: list[Command] = []
    is_mp_command_set = False
    for cmd_set in command_sets:
        if trigger == cmd_set.trigger:
            is_mp_command_set = cmd_set is mp_commands
            if not args:
                args = ["help"]

            if len(args) > 1 and args[0].isdecimal():
                room_id, trigger, *command_args = args
                args = [room_id, *command_args]
            else:
                trigger, *args = args  # get subcommand

            # case-insensitive triggers
            trigger = trigger.lower()

            commands = cmd_set.commands
            break
    else:
        # no set commands matched, check normal commands.
        commands = regular_commands

    for cmd in commands:
        has_required_privilege = player.priv & cmd.priv == cmd.priv
        is_tournament_manager = (
            is_mp_command_set and player.priv & Privileges.TOURNEY_MANAGER
        )
        if trigger in cmd.triggers and (
            has_required_privilege or is_tournament_manager
        ):
            # found matching trigger with sufficient privs
            try:
                res = await cmd.callback(
                    Context(
                        player=player,
                        trigger=trigger,
                        args=args,
                        recipient=target,
                    ),
                )
            except Exception:
                # print exception info to the console,
                # but do not break the player's session.
                traceback.print_exc()

                res = "An exception occurred when running the command."

            if res is not None:
                return {"resp": res, "hidden": cmd.hidden}
            else:
                # no message to return
                return {"resp": None, "hidden": False}

    return None
