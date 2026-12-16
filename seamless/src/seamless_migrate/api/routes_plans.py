"""``/plans`` routes."""

from __future__ import annotations

from typing import Any, cast

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import TypeAdapter, ValidationError

from ..domain.enums import Phase, PlanStatus, ProviderKind, ProviderRole, Role
from ..domain.models import (
    PLAN_EDITABLE_FIELDS,
    PROJECT_FIELDS,
    REQUEST_BODY,
    Migration,
    Plan,
    PlanCreate,
    PlanSpec,
    Provider,
    ValidationReport,
)
from ..events import emit
from ..orchestrator import (
    PROVIDER_FIELDS,
    changed_clouds_refusal,
    completed_by_rollbacks,
    in_flight_refusal,
)
from ..plan_checks import (
    PlanSpecError,
    changes_extent_tracking_alone,
    check_plan_spec,
    created_extent_tracking,
    vmware_project_refusal,
)
from ..plan_status import derive_plan_status_from_phases
from ..security.auth import Principal
from ..store import NotFound
from .deps import (
    ApiError,
    AuthFirstRoute,
    _audit_denied,
    refuse_unknown_fields,
    require_role,
    services,
    validation_message,
)
from .routes_hooks import check_plan_hooks
from .schemas import (
    CancelRequest,
    EmptyRequest,
    PlanFinalizeRequest,
    PlanFinalizeResult,
    PlanOut,
    WavesAutoRequest,
)

router = APIRouter(tags=["plans"], route_class=AuthFirstRoute)

#: Plan fields that decide whether a cutover needs a human (SDD §12): approver-only.
POLICY_FIELDS = frozenset(
    {"require_approval", "require_distinct_approver", "auto_cutover", "cutover_window"}
)
#: a plan's clouds: they do not change while a failed migration's rollback may still need them (§12)


async def _check_policy_fields(request: Request, fields: set[str], principal: Principal) -> None:
    touched = sorted(fields & POLICY_FIELDS)
    if touched and not principal.role.at_least(Role.approver):
        reason = f"setting {', '.join(touched)} requires the {Role.approver} role"
        await _audit_denied(request, reason, Role.approver, principal)
        raise ApiError(403, "forbidden", reason)


def _check_plan_spec(spec: PlanCreate) -> None:
    """The checks every stored plan passes (SDD §12), shared with `seamless plan apply` (§15)."""
    try:
        check_plan_spec(spec)
    except PlanSpecError as exc:
        raise ApiError(400 if exc.code == "bad_request" else 422, exc.code, str(exc)) from None


def _non_default_policy_fields(body: PlanCreate) -> set[str]:
    """Policy fields the request sets to something other than the default."""
    return {
        name
        for name in body.model_fields_set & POLICY_FIELDS
        if getattr(body, name) != PlanSpec.model_fields[name].default
    }


#: how the plan holds each policy field, to compare a PATCH value with the current one
_POLICY_TYPES = {
    name: TypeAdapter(cast(Any, PlanSpec.model_fields[name].annotation)) for name in POLICY_FIELDS
}


def _changed_policy_fields(body: dict[str, Any], plan: Plan) -> set[str]:
    """PATCH counterpart of :func:`_non_default_policy_fields`: policy fields whose value
    differs from the plan's current one (re-sending the current value changes nothing). The
    values are compared as the plan holds them, so the same window written another way
    (``.000Z``, ``+00:00``) is no change; a value that does not parse is one."""
    changed = set()
    for name in set(body) & POLICY_FIELDS:
        try:
            value = _POLICY_TYPES[name].validate_python(body[name])
        except ValidationError:
            changed.add(name)
            continue
        if value != getattr(plan, name):
            changed.add(name)
    return changed


async def _check_providers(request: Request, spec: PlanCreate) -> Provider:
    """The plan's providers exist in their roles, and its source takes its settings (SDD §12,
    §27.9, §28.9); the source provider as stored, for a create's defaults."""
    db = services(request).db
    found: dict[ProviderRole, Provider] = {}
    for provider_id, role in (
        (spec.source_provider_id, ProviderRole.source),
        (spec.destination_provider_id, ProviderRole.destination),
    ):
        try:
            provider = await db.get("provider", provider_id, Provider)
        except NotFound:
            raise ApiError(
                400, "bad_request", f"{role} provider {provider_id!r} does not exist"
            ) from None
        if provider.role != role:
            raise ApiError(400, "bad_request", f"provider {provider_id!r} is not a {role} provider")
        if (
            role == ProviderRole.source
            and spec.extent_tracking
            and provider.kind == ProviderKind.vmware
        ):
            # the extents are a Ceph cluster's; a vCenter has none (SDD §28.9)
            raise ApiError(
                422,
                "validation_error",
                "extent_tracking: a VMware source has no Ceph cluster to read extents from",
            )
        if role == ProviderRole.source and provider.kind == ProviderKind.vmware:
            refusal = vmware_project_refusal(spec)
            if refusal is not None:
                raise ApiError(422, "validation_error", refusal)
        found[role] = provider
    return found[ProviderRole.source]


async def _out(request: Request, plans: list[Plan]) -> list[PlanOut]:
    """The plans with their derived status (SDD §8.1) and their migrations counted by phase,
    from the migrations kept between reads (§11): a repeated read loads none, and no read runs
    an aggregate over the stored migrations - on PostgreSQL that read each one's phase out of
    its stored JSON, ≈ 54 ms per GET /plans at 1,000 (QASuite PERF-CP-01)."""
    if not plans:
        return []
    wanted = {p.id for p in plans}
    counts: dict[str, dict[Phase, int]] = {}
    for m in await services(request).all_documents("migration", Migration):
        if m.plan_id in wanted:
            by_phase = counts.setdefault(m.plan_id, {})
            by_phase[m.phase] = by_phase.get(m.phase, 0) + 1
    return [
        PlanOut(
            **p.model_dump(),
            derived_status=derive_plan_status_from_phases(p, counts.get(p.id, {}).keys()),
            migration_counts=counts.get(p.id, {}),
        )
        for p in plans
    ]


async def _one(request: Request, plan: Plan) -> PlanOut:
    return (await _out(request, [plan]))[0]


@router.get("/plans", response_model=list[PlanOut])
async def list_plans(
    request: Request,
    status: PlanStatus | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1, le=1000),
    offset: int = Query(default=0, ge=0, le=2**63 - 1),
    _: Principal = Depends(require_role(Role.viewer)),
) -> list[PlanOut]:
    """Plans in creation order; ``status``, ``limit`` and ``offset`` run in SQL (SDD §12)."""
    filters = {"status": status} if status is not None else {}
    plans = await services(request).db.list("plan", Plan, limit=limit, offset=offset, **filters)
    return await _out(request, plans)


@router.post("/plans", response_model=PlanOut, status_code=201)
async def create_plan(
    body: PlanCreate, request: Request, principal: Principal = Depends(require_role(Role.operator))
) -> PlanOut:
    svc = services(request)
    await refuse_unknown_fields(request, PlanCreate)
    await _check_policy_fields(request, _non_default_policy_fields(body), principal)
    _check_plan_spec(body)
    # SDD §12: a provider's deletion waits until the plan that uses it is saved, and then refuses
    async with svc.orchestrator.provider_lock():
        source = await _check_providers(request, body)
        await check_plan_hooks(request, body)  # SDD §12: the hooks it names, under the same lock
        # SDD §28.9, §28.11 decision 8: an omitted extent_tracking is the source's, as stored now
        plan = Plan(
            **body.model_dump(exclude={"extent_tracking"}),
            extent_tracking=created_extent_tracking(body, source),
        )
        await svc.db.put("plan", plan, expected_version=0)
    await emit(
        svc.store,
        svc.bus,
        "plan.created",
        f"plan {plan.name} created",
        plan_id=plan.id,
        actor=principal.name,
        data={"name": plan.name, "vms": len(plan.vm_ids)},
    )
    return await _one(request, plan)


@router.get("/plans/{plan_id}", response_model=PlanOut)
async def get_plan(
    plan_id: str, request: Request, _: Principal = Depends(require_role(Role.viewer))
) -> PlanOut:
    return await _one(request, await services(request).db.get("plan", plan_id, Plan))


@router.patch("/plans/{plan_id}", response_model=PlanOut)
async def update_plan(
    plan_id: str,
    request: Request,
    body: dict[str, Any] = Body(...),
    principal: Principal = Depends(require_role(Role.operator)),
) -> PlanOut:
    svc = services(request)
    unknown = sorted(set(body) - PLAN_EDITABLE_FIELDS)
    if unknown:
        raise ApiError(422, "validation_error", f"fields cannot be changed: {', '.join(unknown)}")
    # SDD §8: an edit sets the plan's status (back to draft) like validate, auto-waves, start and
    # pause, so it runs under the plan's lock: it waits for a running validation, which would
    # otherwise mark the edited plan validated with settings it never saw
    async with svc.orchestrator.plan_lock(plan_id):
        plan, version = await svc.db.get_versioned("plan", plan_id, Plan)
        await _check_policy_fields(request, _changed_policy_fields(body, plan), principal)
        # SDD §28.9: extent_tracking alone changes at any time - a running or paused plan's
        # next pass scans or checks (§28.5 keeps a final pass from reading unchecked extents)
        # - and keeps the status; every other edit waits for draft/validated (§12), or for a
        # completed plan its rollbacks completed, to fix their cause before a retry (§5.1; lab
        # finding #24 of 2026-12-14)
        switch = changes_extent_tracking_alone(body, plan)
        if not switch and plan.status not in (PlanStatus.draft, PlanStatus.validated):
            if plan.status != PlanStatus.completed or not completed_by_rollbacks(
                plan, await svc.db.list("migration", Migration, plan_id=plan_id)
            ):
                raise ApiError(409, "conflict", f"a {plan.status} plan cannot be edited")
        busy = [] if switch else await svc.orchestrator.in_flight(plan_id)
        if busy:
            raise ApiError(409, "conflict", in_flight_refusal(busy, "editing the plan"))
        changed = [
            f
            for f in (*PROVIDER_FIELDS, *PROJECT_FIELDS)
            if f in body and body[f] != getattr(plan, f)
        ]
        if changed:
            # SDD §12, §27.4: a failed migration's rollback acts on the clouds its attempt used,
            # with its attempt's credentials; a rolled-back one's copied data is used again by a
            # retry and removed by a cancel's cleanup, on the plan's clouds with its credentials
            migrations = await svc.db.list("migration", Migration, plan_id=plan_id)
            failed = [m.vm.name for m in migrations if m.phase == Phase.failed]
            keeping = [m.vm.name for m in migrations if await svc.orchestrator.keeps_copied_data(m)]
            refusal = changed_clouds_refusal(changed, failed, keeping)
            if refusal is not None:
                raise ApiError(409, "conflict", refusal)
        try:
            merged = PlanCreate.model_validate(
                {**plan.model_dump(mode="json", include=set(PLAN_EDITABLE_FIELDS)), **body},
                context=REQUEST_BODY,  # a nested field unknown is refused too (audit AP-01)
            )
        except ValidationError as exc:
            raise ApiError(422, "validation_error", validation_message(exc.errors())) from None
        _check_plan_spec(merged)
        updated = Plan.model_validate(
            {
                **plan.model_dump(mode="json"),
                **merged.model_dump(mode="json"),
                "status": plan.status if switch else PlanStatus.draft,
                "updated_at": svc.orchestrator.now(),
                # what the plan's pre-staging created is of the clouds it leaves (SDD §7.2)
                **({"prestaged_networks": []} if changed else {}),
            }
        )
        async with svc.orchestrator.provider_lock():  # SDD §12, as for a new plan
            await _check_providers(request, merged)
            await check_plan_hooks(request, merged)
            await svc.db.put("plan", updated, expected_version=version)
    await emit(
        svc.store,
        svc.bus,
        "plan.updated",
        f"plan {updated.name} updated",
        plan_id=plan_id,
        actor=principal.name,
        data={"fields": ["extent_tracking"] if switch else sorted(body)},
    )
    return await _one(request, updated)


@router.post("/plans/{plan_id}/waves/auto", response_model=PlanOut)
async def auto_waves(
    plan_id: str,
    request: Request,
    body: WavesAutoRequest | None = None,
    principal: Principal = Depends(require_role(Role.operator)),
) -> PlanOut:
    size = (body or WavesAutoRequest()).max_wave_size
    plan = await services(request).orchestrator.auto_waves(plan_id, size, principal.name)
    return await _one(request, plan)


@router.post("/plans/{plan_id}/validate", response_model=ValidationReport)
async def validate_plan(
    plan_id: str,
    request: Request,
    body: EmptyRequest | None = None,
    principal: Principal = Depends(require_role(Role.operator)),
) -> ValidationReport:
    return await services(request).orchestrator.validate_plan(plan_id, principal.name)


@router.post("/plans/{plan_id}/start", response_model=PlanOut)
async def start_plan(
    plan_id: str,
    request: Request,
    body: EmptyRequest | None = None,
    principal: Principal = Depends(require_role(Role.operator)),
) -> PlanOut:
    return await _one(
        request, await services(request).orchestrator.start_plan(plan_id, principal.name)
    )


@router.post("/plans/{plan_id}/pause", response_model=PlanOut)
async def pause_plan(
    plan_id: str,
    request: Request,
    body: EmptyRequest | None = None,
    principal: Principal = Depends(require_role(Role.operator)),
) -> PlanOut:
    return await _one(
        request, await services(request).orchestrator.pause_plan(plan_id, principal.name)
    )


@router.post("/plans/{plan_id}/cancel", response_model=PlanOut)
async def cancel_plan(
    plan_id: str,
    request: Request,
    body: CancelRequest | None = None,
    principal: Principal = Depends(require_role(Role.operator)),
) -> PlanOut:
    """SDD §12: retire a plan none of whose migrations started; nothing is deleted (§11)."""
    reason = body.reason if body else None
    plan = await services(request).orchestrator.cancel_plan(plan_id, principal.name, reason)
    return await _one(request, plan)


@router.post("/plans/{plan_id}/finalize", response_model=PlanFinalizeResult)
async def finalize_plan(
    plan_id: str,
    body: PlanFinalizeRequest,
    request: Request,
    principal: Principal = Depends(require_role(Role.approver)),
) -> PlanFinalizeResult:
    """Finalize a wave or the plan with one approval, auditing each VM (SDD §8.1, ADV-19)."""
    out = await services(request).orchestrator.finalize_plan(
        plan_id,
        principal.name,
        wave_id=body.wave_id,
        confirm=body.confirm,
        delete_source=body.delete_source,
    )
    return PlanFinalizeResult.model_validate(out)
