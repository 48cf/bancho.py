"""\
The website uses these endpoints to manage players, for its admin panel and for
donors who change their own name.

They are only for other services on the same private network. Every request
needs the STAFF_API_KEY, and requests that came through nginx are refused.
Permissions are checked here again, so the website can't exceed them.
"""

from __future__ import annotations

import secrets
import time
from enum import IntEnum
from pathlib import Path
from typing import Annotated
from typing import Literal

from fastapi import APIRouter
from fastapi import Depends
from fastapi import HTTPException
from fastapi import status
from fastapi.requests import Request
from fastapi.responses import ORJSONResponse
from fastapi.responses import Response
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field
from pydantic import StringConstraints

import app.packets
import app.settings
import app.state
from app.constants import regexes
from app.constants.privileges import Privileges
from app.logging import Ansi
from app.logging import log
from app.objects.player import Player
from app.repositories import logs as logs_repo
from app.repositories import users as users_repo
from app.utils import make_safe_name

AVATARS_PATH = Path.cwd() / ".data/avatars"
AVATAR_EXTENSIONS = ("png", "jpg", "jpeg", "gif", "jfif")

BOT_ID = 1
DAY = 24 * 60 * 60
# The largest value that fits in the database, used as "no end date".
FOREVER = 0x7FFFFFFF


class Level(IntEnum):
    NONE = 0
    MODERATOR = 1
    ADMIN = 2
    OWNER = 3


ROLE_PRIVILEGES = {
    Level.NONE: Privileges(0),
    Level.MODERATOR: Privileges.MODERATOR,
    Level.ADMIN: Privileges.MODERATOR | Privileges.ADMINISTRATOR,
    Level.OWNER: Privileges.STAFF,
}
ROLE_LEVELS = {
    "none": Level.NONE,
    "moderator": Level.MODERATOR,
    "admin": Level.ADMIN,
    "owner": Level.OWNER,
}


def get_level(player: Player) -> Level:
    if player.restricted:
        return Level.NONE
    if player.priv & Privileges.DEVELOPER:
        return Level.OWNER
    if player.priv & Privileges.ADMINISTRATOR:
        return Level.ADMIN
    if player.priv & Privileges.MODERATOR:
        return Level.MODERATOR
    return Level.NONE


def problem(message: str, code: int = status.HTTP_400_BAD_REQUEST) -> HTTPException:
    return HTTPException(status_code=code, detail=message)


def require_website(request: Request) -> None:
    key = app.settings.STAFF_API_KEY
    given = request.headers.get("Authorization", "")

    if (
        key is None
        or "X-Forwarded-For" in request.headers
        or not secrets.compare_digest(given.encode(), f"Bearer {key}".encode())
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


Text = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=500),
]


class StaffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    staff_id: int


class ReasonRequest(StaffRequest):
    reason: Text


class SilenceRequest(ReasonRequest):
    seconds: int = Field(ge=60, le=365 * DAY)


class RenameRequest(StaffRequest):
    name: Text


class OwnNameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Text


class DonorRequest(StaffRequest):
    # Nothing means that it never ends.
    days: int | None = Field(ge=1, le=3650)


class RoleRequest(StaffRequest):
    role: Literal["none", "moderator", "admin", "owner"]


router = APIRouter(
    prefix="/staff/players/{player_id}",
    dependencies=[Depends(require_website)],
    include_in_schema=False,
)


async def load(
    player_id: int,
    staff_id: int,
    required: Level,
    *,
    allow_self: bool = False,
    allow_staff: bool = False,
) -> tuple[Player, Player]:
    """Get the staff member and the player, if this is allowed."""
    players = app.state.sessions.players
    staff = await players.from_cache_or_sql(id=staff_id)

    if staff is None or get_level(staff) < required:
        raise problem("You can't do that.", status.HTTP_403_FORBIDDEN)

    target = await players.from_cache_or_sql(id=player_id)

    if target is None or target.id == BOT_ID:
        raise problem("That player doesn't exist.", status.HTTP_404_NOT_FOUND)

    if target.id == staff.id and not allow_self:
        raise problem("You can't do that to yourself.", status.HTTP_403_FORBIDDEN)

    if (
        target.priv & Privileges.STAFF
        and get_level(staff) < Level.OWNER
        and not allow_staff
    ):
        raise problem("Only owners can manage staff.", status.HTTP_403_FORBIDDEN)

    return staff, target


async def record(staff: Player, target: Player, action: str, msg: str = "") -> None:
    await logs_repo.create(_from=staff.id, to=target.id, action=action, msg=msg)
    log(f"{staff} used {action} on {target}: {msg}", Ansi.LRED)


def done() -> Response:
    return ORJSONResponse({"status": "success"})


@router.post("/restrict")
async def restrict(player_id: int, body: ReasonRequest) -> Response:
    staff, target = await load(player_id, body.staff_id, Level.ADMIN)

    if target.restricted:
        raise problem("They are already restricted.")

    await target.restrict(admin=staff, reason=body.reason)
    return done()


@router.post("/unrestrict")
async def unrestrict(player_id: int, body: ReasonRequest) -> Response:
    staff, target = await load(player_id, body.staff_id, Level.ADMIN)

    if not target.restricted:
        raise problem("They aren't restricted.")

    # Needed to put offline players back on the leaderboards.
    if target not in app.state.sessions.players:
        await target.stats_from_sql_full()

    await target.unrestrict(admin=staff, reason=body.reason)
    return done()


@router.post("/silence")
async def silence(player_id: int, body: SilenceRequest) -> Response:
    staff, target = await load(player_id, body.staff_id, Level.MODERATOR)

    await target.silence(staff, body.seconds, body.reason)
    return done()


@router.post("/unsilence")
async def unsilence(player_id: int, body: ReasonRequest) -> Response:
    staff, target = await load(player_id, body.staff_id, Level.MODERATOR)

    if not target.silenced:
        raise problem("They aren't silenced.")

    await target.unsilence(staff, body.reason)
    return done()


async def change_name(staff: Player, target: Player, name: str) -> None:
    old_name = target.name

    # Other alphabets have letters that look the same, which allows
    # pretending to be someone else.
    if not name.isascii() or not regexes.USERNAME.match(name):
        raise problem("Use 2 to 15 letters, numbers, spaces, or - _ [ ].")
    if "_" in name and " " in name:
        raise problem("Use spaces or _, but not both.")
    if name in app.settings.DISALLOWED_NAMES:
        raise problem("That name isn't allowed.")
    if name == old_name:
        whose = "your" if staff.id == target.id else "their"
        raise problem(f"That's already {whose} name.")

    if make_safe_name(name) != target.safe_name:
        if await users_repo.fetch_one(name=name):
            raise problem("Someone else has that name.")

    await users_repo.partial_update(target.id, name=name)
    await record(staff, target, "rename", f"{old_name} to {name}")

    # They get the new name when they log in again.
    if target in app.state.sessions.players:
        target.logout()


@router.post("/rename")
async def rename(player_id: int, body: RenameRequest) -> Response:
    staff, target = await load(
        player_id,
        body.staff_id,
        Level.MODERATOR,
        allow_self=True,
    )

    await change_name(staff, target, body.name)
    return done()


@router.post("/own-name")
async def own_name(player_id: int, body: OwnNameRequest) -> Response:
    """The website only sends this for the player who is logged in there."""
    player = await app.state.sessions.players.from_cache_or_sql(id=player_id)

    if (
        player is None
        or player.id == BOT_ID
        or player.restricted
        or not player.priv & Privileges.DONATOR
    ):
        raise problem("Only donors can change their name.", status.HTTP_403_FORBIDDEN)

    await change_name(player, player, body.name)
    return done()


@router.post("/note")
async def note(player_id: int, body: ReasonRequest) -> Response:
    staff, target = await load(
        player_id,
        body.staff_id,
        Level.MODERATOR,
        allow_self=True,
        allow_staff=True,
    )

    await record(staff, target, "note", body.reason)
    return done()


@router.post("/remove-picture")
async def remove_picture(player_id: int, body: StaffRequest) -> Response:
    staff, target = await load(
        player_id,
        body.staff_id,
        Level.MODERATOR,
        allow_self=True,
    )
    pictures = [
        path
        for extension in AVATAR_EXTENSIONS
        if (path := AVATARS_PATH / f"{target.id}.{extension}").exists()
    ]

    if not pictures:
        raise problem("They don't have a picture.")

    for path in pictures:
        path.unlink()

    await record(staff, target, "picture")
    return done()


@router.post("/clear-about")
async def clear_about(player_id: int, body: StaffRequest) -> Response:
    staff, target = await load(
        player_id,
        body.staff_id,
        Level.MODERATOR,
        allow_self=True,
    )

    await users_repo.partial_update(target.id, userpage_content=None)
    await record(staff, target, "about")
    return done()


async def set_donor_end(target: Player, end: int) -> None:
    target.donor_end = end
    await users_repo.partial_update(target.id, donor_end=end)


@router.post("/donor")
async def donor(player_id: int, body: DonorRequest) -> Response:
    staff, target = await load(
        player_id,
        body.staff_id,
        Level.ADMIN,
        allow_self=True,
    )

    if body.days is None:
        end = FOREVER
    else:
        start = max(int(time.time()), target.donor_end)
        end = min(start + body.days * DAY, FOREVER)

    await set_donor_end(target, end)
    await target.add_privs(Privileges.SUPPORTER)
    await record(
        staff,
        target,
        "donor",
        "no end date" if body.days is None else f"{body.days} days",
    )
    return done()


@router.post("/remove-donor")
async def remove_donor(player_id: int, body: StaffRequest) -> Response:
    staff, target = await load(
        player_id,
        body.staff_id,
        Level.ADMIN,
        allow_self=True,
    )

    if not target.priv & Privileges.DONATOR:
        raise problem("They aren't a donor.")

    await set_donor_end(target, 0)
    await target.remove_privs(Privileges.DONATOR)
    await record(staff, target, "undonor")
    return done()


@router.post("/role")
async def role(player_id: int, body: RoleRequest) -> Response:
    # Owners can't change their own role, so there is always one left.
    staff, target = await load(player_id, body.staff_id, Level.OWNER)
    level = ROLE_LEVELS[body.role]
    removed = Privileges.STAFF

    if level is Level.NONE:
        removed |= Privileges.NOMINATOR | Privileges.TOURNEY_MANAGER

    new = (target.priv & ~removed) | ROLE_PRIVILEGES[level]

    if new == target.priv:
        raise problem("That's already their role.")

    await target.add_privs(new & ~target.priv)
    await target.remove_privs(target.priv & ~new)
    await record(staff, target, "role", body.role)
    return done()
