"""The checks a plan document passes before it is stored (SDD §12, §15): one place for
``POST``/``PATCH /plans`` and ``seamless plan apply``, in one order and with one wording."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any, Literal

from pydantic import ValidationError

from .domain.enums import ProviderKind
from .domain.models import (
    PLAN_EDITABLE_FIELDS,
    PROJECT_FIELDS,
    REQUEST_BODY,
    Plan,
    PlanCreate,
    PlanSpec,
    Provider,
    invalid_plan_settings,
    repeated_vm_ids,
)
from .planning.estimator import invalid_estimator_overrides

#: SDD §12: the longest plan name and description a request may set; the stored model stays
#: permissive so plans written before the check keep loading
PLAN_NAME_MAX = 200
PLAN_DESCRIPTION_MAX = 2000


def changes_extent_tracking_alone(body: Mapping[str, Any], plan: Plan) -> bool:
    """Whether an edit's body changes ``extent_tracking`` alone (SDD §28.9, §12, §15): it carries
    the field, and every other field it carries is at the plan's value once both are read as a
    ``PlanCreate``. Such an edit is taken at any time and keeps the plan's status; a body that is
    not a valid ``PlanCreate`` is not one, and takes the ordinary edit's path and refusals."""
    if "extent_tracking" not in body or not set(body) <= PLAN_EDITABLE_FIELDS:
        return False
    current = plan.model_dump(mode="json", include=set(PLAN_EDITABLE_FIELDS))
    try:
        before = PlanCreate.model_validate(current).model_dump(mode="json")
        after = PlanCreate.model_validate({**current, **body}, context=REQUEST_BODY).model_dump(
            mode="json"
        )
    except ValidationError:
        return False
    return all(after[f] == before[f] for f in after if f != "extent_tracking")


def tracks_extents_by_default(source: Provider) -> bool:
    """Whether a new plan from ``source`` tracks changed extents when its body omits
    ``extent_tracking`` (SDD §28.9, §28.11 decision 8): an OpenStack or RHOSO source that declares
    its Ceph access (``ceph``) with its key written (``ceph.key_updated_at`` set), as the provider
    is stored - no cloud is asked and no check report is read."""
    return (
        source.kind != ProviderKind.vmware
        and source.ceph is not None
        and source.ceph.key_updated_at is not None
    )


def created_extent_tracking(spec: PlanCreate, source: Provider) -> bool:
    """The ``extent_tracking`` a plan created from ``spec`` stores (``POST /plans`` and a plan
    file's create, SDD §12, §15, §28.9): the body's own when it carries one - a VMware source's
    true is refused before -, else :func:`tracks_extents_by_default`. An update never asks: what
    its body omits keeps the plan's value."""
    if "extent_tracking" in spec.model_fields_set:
        return spec.extent_tracking
    return tracks_extents_by_default(source)


class PlanSpecError(ValueError):
    """A plan document the API refuses; ``code`` is the API's error code for it."""

    def __init__(self, code: Literal["validation_error", "bad_request"], message: str) -> None:
        super().__init__(message)
        self.code = code


def check_plan_spec(spec: PlanSpec) -> None:
    """Raise :class:`PlanSpecError` for the first check ``spec`` fails, in the API's order."""
    texts = []
    if len(spec.name) > PLAN_NAME_MAX:
        texts.append(f"name: at most {PLAN_NAME_MAX} characters (got {len(spec.name)})")
    if spec.description is not None and len(spec.description) > PLAN_DESCRIPTION_MAX:
        texts.append(
            f"description: at most {PLAN_DESCRIPTION_MAX} characters (got {len(spec.description)})"
        )
    if texts:
        raise PlanSpecError("validation_error", "; ".join(texts))
    # one VM, one migration: a repeated id would make two migrations cut it over
    repeated = repeated_vm_ids(spec.vm_ids)
    if repeated:
        raise PlanSpecError(
            "validation_error", f"vm_ids lists a VM more than once: {', '.join(repeated[:10])}"
        )
    settings = invalid_plan_settings(spec)
    if settings:
        raise PlanSpecError("validation_error", "; ".join(settings))
    overrides = invalid_estimator_overrides(spec.estimator_overrides)
    if overrides:
        raise PlanSpecError("bad_request", f"invalid estimator_overrides: {'; '.join(overrides)}")


def vmware_project_refusal(spec: PlanSpec) -> str | None:
    """Why a plan with a VMware source cannot be stored naming a project (SDD §4.2, §12, §15,
    §27.9, plan task TC4) - the fields it names -; None when it names none."""
    named = [field for field in PROJECT_FIELDS if getattr(spec, field) is not None]
    if not named:
        return None
    return (
        f"{', '.join(named)}: a VMware plan names no project: vCenter has no Keystone projects, "
        "and the migration kit acts with its providers' own credentials"
    )


def unknown_hook(spec: PlanSpec, catalog: Collection[str]) -> str | None:
    """Why ``spec`` cannot be stored with the hook catalog ``catalog`` (SDD §12, §15, plan task N3):
    the first point naming a hook the catalog lacks; None when it names catalog hooks alone."""
    for point, names in spec.network_cutover.hooks.items():
        for name in names:
            if name not in catalog:
                return f"network_cutover.hooks.{point}: no hook {name!r} in the catalog"
    return None


def reserved_tsig_secret(spec: PlanSpec) -> str | None:
    """Why ``spec`` cannot be stored: a DNS target's ``tsig_secret`` that is a notification
    channel's or a hook's secret name (SDD §13.3, §24.3) - one refusal for POST/PATCH /plans and
    ``seamless plan apply`` (§15); None otherwise."""
    from .domain.models import is_hook_secret_name, is_notify_secret_name

    for vm_id, target in spec.network_cutover.dns_targets.items():
        if is_notify_secret_name(target.tsig_secret):
            return (
                f"network_cutover.dns_targets.{vm_id}.tsig_secret: notify-* names belong to the "
                "notification channels' secrets"
            )
        if is_hook_secret_name(target.tsig_secret):
            return (
                f"network_cutover.dns_targets.{vm_id}.tsig_secret: hook-* names belong to the "
                "hooks' secrets"
            )
    return None
