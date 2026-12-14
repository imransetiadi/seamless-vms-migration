"""``/migrations`` routes (actions are delegated to the orchestrator)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import TypeAdapter

from ..domain.enums import Phase, Role
from ..domain.models import Migration, MigrationSummary
from ..security.auth import Principal
from .deps import ApiError, AuthFirstRoute, _audit_denied, require_role, services
from .schemas import (
    ApproveRequest,
    CancelRequest,
    CutoverRequest,
    EmptyRequest,
    FinalizeRequest,
    ForceCutoverRequest,
    RollbackRequest,
    StrategyRequest,
)

router = APIRouter(tags=["migrations"], route_class=AuthFirstRoute)

#: why an operator's rollback of a completed migration is refused (SDD §12)
COMPLETED_ROLLBACK = f"rolling back a completed migration requires the {Role.approver} role"

#: one migration as JSON, kept per document by ``Services.json_array``: the store has validated each
#: migration already, and a response model would dump, validate and serialize all of them again
_MIGRATION = TypeAdapter(Migration)
_SUMMARY = TypeAdapter(MigrationSummary)


def _full_json(m: Migration) -> bytes:
    return _MIGRATION.dump_json(m)


def _summary_json(m: Migration) -> bytes:
    return _SUMMARY.dump_json(MigrationSummary.of(m))


@router.get("/migrations", response_model=list[Migration] | list[MigrationSummary])
async def list_migrations(
    request: Request,
    plan_id: str | None = Query(default=None),
    phase: Phase | None = Query(default=None),
    wave_id: str | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1, le=5000),
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    view: Literal["full", "summary"] = Query(default="full"),
    _: Principal = Depends(require_role(Role.viewer)),
) -> Response:
    """Migrations in creation order; ``limit``/``offset`` page large plans, ``view=summary`` gives
    each as its MigrationSummary, the Overview's list fields (SDD §4, §12).
    ``response_model`` documents the body; each migration's JSON is kept beside its document,
    so a read serializes only the migrations that changed since the last (SDD §11)."""
    svc = services(request)
    # the documents kept between reads, as GET /stats reads them: one aggregate query while
    # nothing changed, else only the changed migrations loaded (SDD §11; QASuite PERF-CP-01)
    kept = await svc.all_documents("migration", Migration)
    rows = [
        m
        for m in kept
        if (plan_id is None or m.plan_id == plan_id)
        and (phase is None or m.phase == phase)
        and (wave_id is None or m.wave_id == wave_id)
    ]
    rows = rows[offset:] if limit is None else rows[offset : offset + limit]
    if view == "summary":
        body = svc.json_array("migration-summary", kept, rows, _summary_json)
    else:
        body = svc.json_array("migration", kept, rows, _full_json)
    return Response(body, media_type="application/json")


@router.get("/migrations/{migration_id}", response_model=Migration)
async def get_migration(
    migration_id: str, request: Request, _: Principal = Depends(require_role(Role.viewer))
) -> Migration:
    return await services(request).db.get("migration", migration_id, Migration)


@router.post("/migrations/{migration_id}/approve", response_model=Migration)
async def approve(
    migration_id: str,
    request: Request,
    body: ApproveRequest | None = None,
    principal: Principal = Depends(require_role(Role.approver)),
) -> Migration:
    comment = body.comment if body else None
    return await services(request).orchestrator.approve(migration_id, principal.name, comment)


@router.post("/migrations/{migration_id}/cutover", response_model=Migration)
async def cutover(
    migration_id: str,
    request: Request,
    body: CutoverRequest | None = None,
    principal: Principal = Depends(require_role(Role.approver)),
) -> Migration:
    body = body or CutoverRequest()
    return await services(request).orchestrator.request_cutover(
        migration_id, principal.name, force_window=body.force_window, comment=body.comment
    )


@router.post("/migrations/{migration_id}/force-cutover", response_model=Migration)
async def force_cutover(
    migration_id: str,
    request: Request,
    body: ForceCutoverRequest,
    principal: Principal = Depends(require_role(Role.approver)),
) -> Migration:
    """Cut over before convergence, with a reason; the gate still applies (SDD §5.4)."""
    return await services(request).orchestrator.force_cutover(
        migration_id, principal.name, body.reason
    )


@router.post("/migrations/{migration_id}/sync", response_model=Migration)
async def sync(
    migration_id: str,
    request: Request,
    body: EmptyRequest | None = None,
    principal: Principal = Depends(require_role(Role.operator)),
) -> Migration:
    return await services(request).orchestrator.request_sync(migration_id, principal.name)


@router.post("/migrations/{migration_id}/rollback", response_model=Migration)
async def rollback(
    migration_id: str,
    body: RollbackRequest,
    request: Request,
    principal: Principal = Depends(require_role(Role.operator)),
) -> Migration:
    # SDD §12 (pentest 2026-11-28): undoing a cutover needs what the cutover needed. The rollback
    # of a completed migration deletes the destination server: an approver's; before that, an
    # operator's. The orchestrator judges it again under the migration's lock.
    svc = services(request)
    orchestrator = svc.orchestrator
    approver = principal.role.at_least(Role.approver)
    if not approver:
        migration = await svc.db.get("migration", migration_id, Migration)
    if not approver and migration.phase == Phase.completed:
        await _audit_denied(request, COMPLETED_ROLLBACK, Role.approver, principal)
        raise ApiError(403, "forbidden", COMPLETED_ROLLBACK)
    return await orchestrator.rollback(
        migration_id, principal.name, body.reason, undo_completed=approver
    )


@router.post("/migrations/{migration_id}/retry", response_model=Migration)
async def retry(
    migration_id: str,
    request: Request,
    body: EmptyRequest | None = None,
    principal: Principal = Depends(require_role(Role.operator)),
) -> Migration:
    return await services(request).orchestrator.retry(migration_id, principal.name)


@router.post("/migrations/{migration_id}/cancel", response_model=Migration)
async def cancel(
    migration_id: str,
    request: Request,
    body: CancelRequest | None = None,
    principal: Principal = Depends(require_role(Role.operator)),
) -> Migration:
    reason = body.reason if body else None
    return await services(request).orchestrator.cancel(migration_id, principal.name, reason)


@router.post("/migrations/{migration_id}/finalize", response_model=Migration)
async def finalize(
    migration_id: str,
    body: FinalizeRequest,
    request: Request,
    principal: Principal = Depends(require_role(Role.approver)),
) -> Migration:
    return await services(request).orchestrator.finalize(
        migration_id, principal.name, delete_source=body.delete_source, confirm=body.confirm
    )


@router.put("/migrations/{migration_id}/strategy", response_model=Migration)
async def set_strategy(
    migration_id: str,
    body: StrategyRequest,
    request: Request,
    principal: Principal = Depends(require_role(Role.operator)),
) -> Migration:
    return await services(request).orchestrator.set_strategy(
        migration_id, body.strategy, principal.name
    )
