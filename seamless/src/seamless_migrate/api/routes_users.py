"""Admin-issued dashboard access alongside the read-only bootstrap token file."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..domain.enums import Role
from ..security.auth import (
    MAX_TOKEN_NAME,
    RESERVED_TOKEN_NAMES,
    DashboardUser,
    Principal,
    TokenEntry,
    generate_token,
    hash_token,
)
from ..store import NotFound
from .deps import ApiError, AuthFirstRoute, require_role, services
from .schemas import Me

router = APIRouter(tags=["users"], route_class=AuthFirstRoute)


class UserCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(
        min_length=1, max_length=MAX_TOKEN_NAME, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.@-]*$"
    )
    role: Role = Role.viewer

    @field_validator("name")
    @classmethod
    def available_actor(cls, value: str) -> str:
        if value.casefold() in RESERVED_TOKEN_NAMES:
            raise ValueError("this name is reserved for the control plane")
        return value


class UserCreated(Me):
    token: str = Field(repr=False)


@router.get("/users", response_model=list[Me])
async def list_users(
    request: Request,
    response: Response,
    _: Principal = Depends(require_role(Role.admin)),
) -> list[Me]:
    svc = services(request)
    response.headers["Cache-Control"] = "no-store"
    entries: list[TokenEntry | DashboardUser] = [
        *svc.tokens.entries,
        *await svc.db.list("user", DashboardUser),
    ]
    return [Me(name=entry.name, role=entry.role) for entry in entries]


@router.delete("/users/{name}", status_code=204)
async def delete_user(
    name: str,
    request: Request,
    principal: Principal = Depends(require_role(Role.admin)),
) -> Response:
    """Remove a dashboard user (SDD §12, §13.1): its token stops at once - the users' digests are
    read again on the next authentication - and an event stream it holds ends at its next check.
    A bootstrap token is revoked in the tokens file, never here; an admin does not remove the
    user it signs in as, so the last way in is never cut from the dashboard."""
    svc = services(request)
    folded = name.strip().casefold()
    if any(entry.name.strip().casefold() == folded for entry in svc.tokens.entries):
        raise ApiError(
            409,
            "conflict",
            f"{name} is a bootstrap token of the tokens file: remove its entry there and restart",
        )
    if folded == principal.name.strip().casefold():
        raise ApiError(409, "conflict", "you cannot remove the user you are signed in as")
    try:
        async with svc.bus.emit_lock:
            event = await asyncio.to_thread(svc.store.delete_user, folded, principal.name)
            svc.bus.publish(event, persist=True)
    except NotFound:
        raise ApiError(404, "not_found", f"user {name!r} not found") from None
    svc.forget_users()
    return Response(status_code=204)


@router.post("/users", response_model=UserCreated, status_code=201)
async def create_user(
    body: UserCreate,
    request: Request,
    response: Response,
    principal: Principal = Depends(require_role(Role.admin)),
) -> UserCreated:
    svc = services(request)
    if svc.settings.auth_disabled:
        raise ApiError(409, "conflict", "enable authentication before adding dashboard users")
    if any(entry.name.strip().casefold() == body.name.casefold() for entry in svc.tokens.entries):
        raise ApiError(409, "conflict", "a user with this name already exists")
    token = generate_token()
    user = DashboardUser(
        id=body.name.casefold(),
        name=body.name,
        role=body.role,
        sha256=hash_token(token),
    )
    async with svc.bus.emit_lock:
        event = await asyncio.to_thread(svc.store.create_user, user, principal.name)
        svc.bus.publish(event, persist=True)
    response.headers["Cache-Control"] = "no-store"
    return UserCreated(name=user.name, role=user.role, token=token)
