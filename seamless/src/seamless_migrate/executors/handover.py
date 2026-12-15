"""Storage-handover executor for clouds sharing a Ceph cluster or a NetApp ONTAP SVM (SDD §7.3).

Cutover per VM (SDD §7.3): check while the VM runs that every volume can be handed over
(references per driver family, §7.3.1; Cinder's unmanage rules; Nova microversion 2.85), stop the
source, record its definition, set ``delete_on_termination=false`` on every attachment, delete the
source server, ``os-unmanage`` the now available volumes, ``manage`` the RBD images, ONTAP files or
LUNs in RHOSO, restore their boot properties and boot the destination server from them.
Every completed sub-step is journaled in ``handover-journal.json`` so a crash resumes without
repeating work; rollback reverses the journal (6 → 3) and recreates the source server.
No data is copied in either direction.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import operator
import os
import tempfile
import time
from collections.abc import Callable, Collection
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeVar

from ..ai.redaction import redact_cut
from ..config import Settings
from ..credentials import Step, credential_project, for_step
from ..domain.enums import ProviderKind, ProviderRole, Strategy
from ..domain.models import Mappings, Plan, Provider, VMRef, utcnow
from ..planning.gpu import vm_gpus
from ..planning.ipam import address_refusal, requested_ips
from ..planning.networks import policy_profile_of, port_refusal_at_run
from ..planning.preflight import project_check, project_roles, project_words
from ..planning.selector import RHOSO_MANAGE_REASON
from ..providers.base import ProviderError, microversion_text
from ..providers.registry import ProviderRegistry, connection_fingerprint
from ..storage import (
    StorageError,
    manage_reference,
    resolve_destination,
    split_host,
    storage_family,
)
from .ansible import (
    classify_failure,
    declared_gpu_profile,
    effective_mappings,
    gpu_mapping_refusal,
    run_dir,
)
from .base import (
    PermanentStepError,
    StepContext,
    StepName,
    StepResult,
    TransientStepError,
    outlive_cancel,
    sign_in,
)

log = logging.getLogger(__name__)
T = TypeVar("T")

JOURNAL_FILE = "handover-journal.json"
DEFINITION_FILE = "source-server.json"
#: the first disk of each other bus — virtio-scsi, IDE (legacy guests), Xen: the last guess
#: for the boot volume when neither Nova's root device nor Cinder's bootable flag names one
#: (SDD §7.3 step 2)
OTHER_ROOT_DEVICES = ("/dev/sda", "/dev/hda", "/dev/xvda")
# PUT os-volume_attachments may change delete_on_termination from this compute microversion on
KEEP_MICROVERSION = "2.85"
# POST manageable_volumes is routed from this block storage microversion on: without it
# RHOSP 17.1 and RHOSO 18.0 answer 404 (SDD §7.3 step 6, lab finding #26)
MANAGE_MICROVERSION = "3.8"


#: the answers a retry may outlive - a gateway or a service down for a moment (SDD §7.3)
TRANSIENT_STATUS = frozenset({502, 503, 504})


class HttpAnswerError(RuntimeError):
    """An error answer to a raw call, with its status - as openstacksdk's HttpException has it."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


def _checked(response: Any, what: str) -> Any:
    """Raise for an error answer: openstacksdk's raw Proxy calls (post/put/get) do not
    (``Proxy.request(raise_exc=False)``), so a refusal would otherwise pass silently."""
    status = int(getattr(response, "status_code", 200) or 200)
    if status >= 400:
        detail = redact_cut(str(getattr(response, "text", "") or "").strip(), 300)
        detail = detail.replace("\n", " ")
        raise HttpAnswerError(f"{what}: HTTP {status}: {detail}", status)
    return response


def _failure_kind(exc: Exception) -> type[Exception]:
    """Retried or not by the error itself (SDD §7.3): an answer of 502, 503 or 504 - openstacksdk's
    HttpException, keystoneauth's HTTP error, a raw call's - and keystoneauth's retriable
    connection failures (a connect timeout, a connection that failed) are transient, as the SDK
    and keystoneauth word them; any other error by its own text (audit EX-12). The error is read
    with those it was raised from or while handling, as Python chains them, the first answer
    deciding: keystoneauth's DiscoveryFailure carries a Keystone a first sign-in could not reach
    (review RV26-05)."""
    retriable: tuple[type[BaseException], ...]
    try:
        from keystoneauth1.exceptions import RetriableConnectionFailure

        retriable = (RetriableConnectionFailure,)
    except ImportError:  # without openstacksdk no keystoneauth error can arise
        retriable = ()
    link: BaseException | None = exc
    seen: set[int] = set()
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        status = getattr(link, "status_code", None) or getattr(link, "http_status", None)
        if status is not None:  # an answer came: it decides
            return TransientStepError if status in TRANSIENT_STATUS else classify_failure(str(exc))
        if isinstance(link, retriable):
            return TransientStepError
        # the error it was raised from, else the one it was raised while handling - unless its
        # author cut the chain (``raise ... from None``), as Python's traceback shows it
        if link.__cause__ is not None:
            link = link.__cause__
        else:
            link = None if link.__suppress_context__ else link.__context__
    return classify_failure(str(exc))


def _microversion(value: Any) -> tuple[int, int]:
    """A microversion as (major, minor): keystoneauth's parsed tuple, (2, 96), or text, "2.96";
    (0, 0) when it is neither (review RV18-02)."""
    try:
        major, minor = microversion_text(value).split(".")[:2]
        return int(major), int(minor)
    except ValueError:
        return (0, 0)


# volume_image_metadata keys that decide how the guest boots (SDD §7.3 step 7)
BOOT_PROPERTY_PREFIXES = ("hw_", "os_", "img_")
BOOT_PROPERTY_KEYS = frozenset({"architecture"})


def boot_properties(metadata: Any) -> dict[str, str]:
    """Firmware, machine type, buses, NIC model and OS hints of a volume's image metadata."""
    if not isinstance(metadata, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in metadata.items()
        if str(k).startswith(BOOT_PROPERTY_PREFIXES) or str(k) in BOOT_PROPERTY_KEYS
    }


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _cinder_bootable(volume: Any) -> bool:
    value = _attr(volume, "is_bootable")
    if isinstance(value, str):  # Cinder's API answers "true"/"false"
        return value.strip().lower() == "true"
    return bool(value)


def _mark_boot(attachments: list[dict[str, Any]], root_device: str) -> None:
    """Mark the attachment the server boots from (SDD §7.3 step 2): the one at ``root_device``, else
    the Cinder-bootable volume with the lowest device — the inventory's rule for ``Disk.bootable`` —
    else the first disk of another bus. With none of them, no attachment is marked."""
    for att in attachments:
        att["boot"] = att["device"] == root_device
    if any(att["boot"] for att in attachments):
        return
    flagged = sorted((a for a in attachments if a["bootable"]), key=lambda a: a["device"] or "")
    if flagged:
        flagged[0]["boot"] = True
        return
    for device in OTHER_ROOT_DEVICES:
        for att in attachments:
            if att["device"] == device:
                att["boot"] = True
                return


def _not_found(exc: Exception) -> bool:
    return getattr(exc, "status_code", None) == 404 or "NotFound" in type(exc).__name__


def _existing_server(conn: Any, server_id: str) -> Any:
    """The server, or ``None`` when it is already gone (HTTP 404)."""
    try:
        return conn.compute.get_server(server_id)
    except Exception as exc:
        if _not_found(exc):
            return None
        raise


def _destination_network(
    conn: Any, name: str, cloud: str = "the destination", project_only: bool = False
) -> Any:
    """A port's RHOSO network as step 8 finds it (SDD §7.3 step 0): the credential's own network of
    that name, else the only network of that name it sees - the admin credential sees every
    project's, and a name can be in several. ``project_only`` (a plan with a destination project):
    of another project's, only a shared or external one, as the project sees them (§7.2, lab
    finding #37)."""
    own = list(conn.network.networks(name=name, project_id=conn.current_project_id))
    if len(own) == 1:
        return own[0]
    if own:
        raise PermanentStepError(
            f"{cloud} has {len(own)} networks named {name!r} in the credential's project"
        )
    seen = list(conn.network.networks(name=name))
    if project_only:
        seen = [
            n
            for n in seen
            if _attr(n, "is_shared", default=False) or _attr(n, "is_router_external", default=False)
        ]
    if len(seen) == 1:
        return seen[0]
    if not seen:
        raise PermanentStepError(f"{cloud} has no network named {name!r}")
    projects = ", ".join(sorted({str(_attr(n, "project_id")) for n in seen}))
    raise PermanentStepError(
        f"{cloud} has {len(seen)} networks named {name!r}, none in the credential's project "
        f"(projects {projects})"
    )


def _token_roles(conn: Any) -> set[str] | None:
    """The role names of the credential's token, or None when it cannot tell (SDD §6.6)."""
    try:
        return set(conn.session.auth.get_access(conn.session).role_names or [])
    except Exception:  # an auth plugin without access info: that half is not judged
        log.debug("could not read the token's roles", exc_info=True)
        return None


def port_description(source_port_id: str) -> str:
    """The description of a destination port created through Neutron for a source port: how a
    resume finds it again and a rollback deletes it (SDD §6.6, §7.3 step 8). The collection's
    ``server_port.port_description`` writes the same."""
    return f"os-migrate:{source_port_id}"


def rollback_port_description(source_port_id: str) -> str:
    """The description of a source port the handover rollback creates: how a later attempt finds
    one an earlier attempt created whose answer was lost (SDD §7.3 rollback, review RV37A-04)."""
    return f"os-migrate-rollback:{source_port_id}"


def _existing_port(conn: Any, port_id: str) -> Any:
    """The port, or ``None`` when it is gone (HTTP 404): Nova deletes the ports it created."""
    try:
        return conn.network.get_port(port_id)
    except Exception as exc:
        if _not_found(exc):
            return None
        raise


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


async def _in_thread(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """``asyncio.to_thread`` that no cancel cuts short (SDD §7.3): a call in flight cannot be
    stopped, so a cancelled step ends only once its call returned and journaled what it did, and
    the rollback that follows reads the whole journal (audit EX-01)."""
    return await outlive_cancel(asyncio.to_thread(fn, *args, **kwargs))


def _stopping(server: Any) -> bool:
    """Nova powers the server off: its task state while a stop runs, the status still ACTIVE."""
    return str(_attr(server, "task_state") or "").lower() == "powering-off"


def _powering(server: Any) -> bool:
    """Nova powers the server off or on: its task state while a stop runs (the status still
    ACTIVE) or a start runs (the status still SHUTOFF); it refuses a stop or a start meanwhile."""
    return str(_attr(server, "task_state") or "").lower() in ("powering-off", "powering-on")


def _starting(server: Any) -> bool:
    """Nova powers the server on: its task state while a start runs, the status still SHUTOFF."""
    return str(_attr(server, "task_state") or "").lower() == "powering-on"


def _stopped(server: Any) -> bool:
    return str(_attr(server, "status", "")).upper() == "SHUTOFF"


def _active(server: Any) -> bool:
    return str(_attr(server, "status", "")).upper() == "ACTIVE"


def _shutdown_at(server: Any, requested: datetime, read: datetime) -> datetime | None:
    """The shutdown Nova recorded for a server that reads SHUTOFF: its ``updated_at`` - the last
    change of its record, the stop's end -, kept between the stop's request and the read that
    found it (SDD §7.3 step 1, lab finding #36); None when Nova gives no such time."""
    text = _attr(server, "updated_at")
    if not text:
        return None
    try:
        at = text if isinstance(text, datetime) else datetime.fromisoformat(str(text))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)  # Nova's times are UTC
    return max(requested, min(at, read))


def _unbind_port(conn: Any, port: Any) -> None:
    """Clear a port's binding through Neutron - its device and host -, so a deletion of the
    server it was bound to leaves it (SDD §7.3 rollback, review RV36B-02)."""
    conn.network.update_port(port, device_id="", device_owner="", binding_host_id="")


def _free_for_the_source(conn: Any, port: Any) -> bool:
    """Whether ``port`` is free for the recreated source server: unbound, or bound to a server that
    is gone - a failed build Nova deleted, the source whose deletion could not unbind the user's own
    port -, which this unbinds as Nova's deletion would have (SDD §7.3 rollback, reviews RV36B-02,
    RV37A-03). Only a port whose owner is Nova's (``compute:*``) or none: one another service holds
    - a DHCP agent's, a router's, whose device is no server - is never unbound."""
    holder = _attr(port, "device_id")
    if not holder:
        return True
    owner = str(_attr(port, "device_owner") or "")
    if owner and not owner.startswith("compute:"):
        return False
    if _existing_server(conn, holder) is not None:
        return False
    _unbind_port(conn, port)
    return True


def _reached_by_deletion(journal: _Journal, server: Any) -> bool:
    """Whether step 4's deletion reached the source (SDD §7.3, reviews RV34B-02, RV35B-01,
    RV36B-01): Nova accepted it and the server does not read ACTIVE; Nova reads it as being deleted
    or soft-deleted - a cloud with reclaim_instance_interval -, whatever the journal holds; or it
    is in ERROR once the deletion was tried - Nova may take a deletion whose answer is an error, a
    500 once it saved the deleting state, or is lost while the compute host fails it. Nova starts
    no such server, and its deletion - a soft delete's reclaim too - honours
    delete_on_termination."""
    if str(_attr(server, "task_state") or "").lower() in ("deleting", "soft-deleting"):
        return True
    if str(_attr(server, "status", "")).upper() == "SOFT_DELETED":
        return True
    if journal.done("sent:delete_source"):
        return not _active(server)
    return journal.done("try:delete_source") and (
        str(_attr(server, "status", "")).upper() == "ERROR"
    )


def _conflict(exc: BaseException) -> bool:
    """Nova's or Cinder's 409: the action is refused in the resource's present state."""
    return (getattr(exc, "status_code", None) or getattr(exc, "http_status", None)) == 409


def _backend_specs(extra_specs: dict[str, Any]) -> list[str | None]:
    """Every spec of a Cinder volume type on the backend's name - ``volume_backend_name``, also
    scoped ``capabilities:`` - as the scheduler's CapabilitiesFilter matches each of them: an
    empty or null one too, which no backend's name satisfies (review RV28-02)."""
    return [
        None if extra_specs[key] is None else str(extra_specs[key])
        for key in ("volume_backend_name", "capabilities:volume_backend_name")
        if key in extra_specs
    ]


def _boolean(text: Any) -> bool:
    """A word read as a boolean, as oslo.utils' ``bool_from_string`` reads it (not strict)."""
    if isinstance(text, bool):
        return text
    return str(text).strip().lower() in ("1", "t", "true", "on", "y", "yes")


#: the comparison each operator word of a Cinder extra spec names (the scheduler's
#: extra_specs_ops, SDD §7.3 step 0): a capability's value first, the spec's word second
_SPEC_OPERATORS: dict[str, Callable[[Any, str], bool]] = {
    "=": lambda value, word: float(value) >= float(word),
    "==": lambda value, word: float(value) == float(word),
    "!=": lambda value, word: float(value) != float(word),
    ">=": lambda value, word: float(value) >= float(word),
    "<=": lambda value, word: float(value) <= float(word),
    "s==": operator.eq,
    "s!=": operator.ne,
    "s<": operator.lt,
    "s<=": operator.le,
    "s>": operator.gt,
    "s>=": operator.ge,
    "<in>": lambda value, word: word in value,
    "<is>": lambda value, word: _boolean(value) is _boolean(word),
}


def cinder_spec_matches(value: Any, spec: str | None) -> bool:
    """Whether a backend capability ``value`` satisfies the extra spec ``spec`` as Cinder's
    scheduler decides it (CapabilitiesFilter, extra_specs_ops; SDD §7.3 step 0, review RV26-08):
    a spec that starts with an operator word is that comparison with the word after it - ``<or>``
    with each alternative, every other word after it - and any other spec the value itself."""
    if spec is None:
        return value is None
    words = spec.split()
    first = words[0] if words else ""
    compare = _SPEC_OPERATORS.get(first)
    if first != "<or>" and compare is None:
        return bool(value == spec)
    if value is None:
        return False
    if first == "<or>":
        return value in words[1::2]
    try:
        return len(words) > 1 and bool(compare(value, words[1]))  # type: ignore[misc]
    except (ValueError, TypeError):  # a number operator on what is no number
        return False


def _recreated_vm(vm: VMRef, server_id: str, new_ids: dict[str, str]) -> dict[str, Any]:
    """``vm`` as the rollback recreated it: the new server's id, each disk managed back by its new
    volume id (SDD §7.3)."""
    disks = [d.model_copy(update={"id": new_ids.get(d.id, d.id)}) for d in vm.disks]
    return vm.model_copy(update={"source_id": server_id, "disks": disks}).model_dump(mode="json")


class _Journal:
    def __init__(self, path: Path) -> None:
        self.path = path
        if path.exists():
            self.data = json.loads(path.read_text(encoding="utf-8"))
        else:
            self.data = {"done": {}, "order": []}

    def done(self, key: str) -> bool:
        return key in self.data["done"]

    def get(self, key: str) -> dict[str, Any]:
        return self.data["done"].get(key) or {}

    def last(self, key: str) -> int:
        """Where the key's last mark stands in the journal's order; -1 when never marked: a step
        and its undo tell which came last (SDD §7.3, review RV33-01)."""
        order = self.data["order"]
        for index in range(len(order) - 1, -1, -1):
            if order[index] == key:
                return index
        return -1

    def mark(self, key: str, **info: Any) -> None:
        self.data["done"][key] = {"at": utcnow().isoformat(), **info}
        self.data["order"].append(key)
        _write_json(self.path, self.data)

    def archive(self, label: str) -> None:
        if self.path.exists():
            stamp = utcnow().strftime("%Y%m%dT%H%M%S")
            self.path.rename(self.path.with_name(f"handover-journal.{label}-{stamp}.json"))


class HandoverExecutor:
    name = "storage_handover"

    def __init__(
        self,
        settings: Settings,
        conn_factory: Callable[..., Any] | None = None,
        *,
        poll_s: float = 2.0,
        wait_s: int = 900,
        providers: Any = None,
    ) -> None:
        self.settings = settings
        #: (provider) for its own credential, (provider, project_id) for a project's (SDD §27.5)
        self._conn_factory = conn_factory or self._default_conn
        #: per provider id and project (None: its own credential): the fingerprint a connection
        #: was built for, and the connection
        self._conns: dict[tuple[str, str | None], tuple[str, Any]] = {}
        self._conns_lock = asyncio.Lock()
        self.poll_s = poll_s
        self.wait_s = wait_s
        self._providers = providers

    @property
    def providers(self) -> Any:
        """The provider registry step 0 reads a GPU VM's destination inventory through (SDD §7.3
        step 0): the control plane's, which the router passes, else one of its own."""
        if self._providers is None:
            self._providers = ProviderRegistry(self.settings)
        return self._providers

    def _default_conn(self, provider: Provider, project_id: str | None = None) -> Any:
        from ..providers.openstack import connect

        if project_id is None:
            return connect(provider, self.settings)
        return connect(provider, self.settings, project_id=project_id)

    def supports(self, strategy: Strategy) -> bool:
        return Strategy(strategy) == Strategy.storage_handover

    async def prestage(self, plan: Plan, source: Provider, destination: Provider) -> None:
        return None  # resources are prestaged by the Ansible executor

    def run_dir(self, ctx: StepContext) -> Path:
        return run_dir(self.settings, ctx.plan.id, ctx.migration.id)

    async def _conn(self, provider: Provider, project_id: str | None = None) -> Any:
        """The provider's connection - with its credential for the Keystone project
        ``project_id`` when one is given (SDD §7.3, §27.5), never its own instead: a project it
        holds no credential for is a permanent failure -, built again once how it is reached
        changed - a credential rotated while a plan runs (SDD §13.3) - as the provider registry
        does (audit EX-14)."""
        if project_id is not None and project_id not in provider.project_credentials:
            raise PermanentStepError(
                f"credentials unavailable: {provider.id} holds no credential for project "
                f"{project_id}"
            )
        fingerprint = connection_fingerprint(provider, self.settings, project_id)
        key = (provider.id, project_id)
        async with self._conns_lock:
            cached = self._conns.get(key)
            if cached is not None and cached[0] == fingerprint:
                return cached[1]
            if project_id is None:
                conn = await _in_thread(self._conn_factory, provider)
            else:
                conn = await _in_thread(self._conn_factory, provider, project_id)
            self._conns[key] = (fingerprint, conn)
        close = getattr(cached[1], "close", None) if cached is not None else None
        if callable(close):
            with contextlib.suppress(Exception):
                close()  # the replaced connection must not keep its session
        return conn

    @staticmethod
    def _project(plan: Plan | None, side: ProviderRole, step: Step = Step.HANDOVER) -> str | None:
        """The project whose credential the handover acts with on ``side`` (SDD §7.3, §27.5): the
        cutover's source half by id with the source provider's own, the destination half with the
        plan's destination credential; the rollback (``Step.HANDOVER_ROLLBACK``) restores the
        source with the plan's source credential, whose project its volumes and server belong to
        (lab finding #38)."""
        return credential_project(step, side, plan)

    async def _halves(
        self, source: Provider, destination: Provider, plan: Plan | None
    ) -> tuple[Any, Any]:
        """The source's and the destination's connections, each with its half's credential."""
        src = await self._conn(source, self._project(plan, ProviderRole.source))
        return src, await self._conn(destination, self._project(plan, ProviderRole.destination))

    async def _sign_in(
        self, ctx: StepContext, side: ProviderRole, step: Step = Step.HANDOVER
    ) -> None:
        """The sign-in with the project credential of ``side``'s half before its first call (SDD
        §7.1, §27.7, plan task TC7); none for a half that acts with its provider's own credential
        - the cutover's source half, by id -, so a plan that names no project signs in as before."""
        project = self._project(ctx.plan, side, step)
        if project is not None:
            provider = ctx.source if side == ProviderRole.source else ctx.destination
            await sign_in(self.providers, provider, project, str(side))

    async def _call(self, what: str, fn: Callable[..., T]) -> T:
        try:
            return await _in_thread(fn)
        except (PermanentStepError, asyncio.CancelledError):
            raise
        except Exception as exc:
            message = f"{what}: {exc}"
            # retried or not by the error alone: the label names the destination provider, whose
            # name could hold a transient pattern ("... Timeout DC", review RV20-12)
            raise _failure_kind(exc)(message) from exc

    async def run(self, step: StepName, ctx: StepContext) -> StepResult:
        step = StepName(step)
        if step == StepName.CUTOVER:
            return await self._cutover(ctx)
        if step == StepName.ROLLBACK:
            return await self._rollback(ctx)
        if step == StepName.FINALIZE:
            return StepResult(
                details={"source_deleted": True, "note": "the source server was removed at cutover"}
            )
        raise PermanentStepError(f"step {step} does not apply to storage_handover")

    # -- cutover ---------------------------------------------------------------------------------
    def _capture_definition(
        self, conn: Any, server_id: str, port_creation_mode: str = "nova"
    ) -> dict[str, Any]:
        server = conn.compute.get_server(server_id)
        flavor = _attr(server, "flavor") or {}
        networks = []
        for port in conn.network.ports(device_id=server_id):
            network = conn.network.get_network(_attr(port, "network_id"))
            fixed_ips = [
                {"subnet_id": ip.get("subnet_id"), "ip_address": ip.get("ip_address")}
                for ip in _attr(port, "fixed_ips") or []
            ]
            # every port with its id, MAC, addresses, security group ids and port-security flag,
            # for the rollback (SDD §7.3 step 2): Nova applies a server's groups only to the ports
            # it creates. The destination keeps the first address on the mapped network, or every
            # one through Neutron (step 8)
            entry = {
                "network_id": _attr(port, "network_id"),
                "network": _attr(network, "name"),
                "fixed_ip": fixed_ips[0]["ip_address"] if fixed_ips else None,
                "port_id": _attr(port, "id"),
                "mac_address": _attr(port, "mac_address"),
                "fixed_ips": fixed_ips,
                "security_group_ids": list(_attr(port, "security_group_ids") or []),
                "port_security_enabled": _attr(port, "is_port_security_enabled"),
            }
            if port_creation_mode == "neutron":
                # the destination looks them up by name in its own project (step 8)
                entry["security_groups"] = sorted(
                    {
                        str(_attr(conn.network.get_security_group(g), "name"))
                        for g in entry["security_group_ids"]
                    }
                )
            networks.append(entry)
        attachments = []
        for att in conn.compute.volume_attachments(server):
            volume = conn.block_storage.get_volume(_attr(att, "volume_id"))
            device = _attr(att, "device")
            dot = _attr(att, "delete_on_termination")
            attachments.append(
                {
                    "volume_id": _attr(volume, "id"),
                    "device": device,
                    "boot": False,  # decided below, once every attachment is known
                    "bootable": _cinder_bootable(volume),
                    "name": _attr(volume, "name"),
                    "size": _attr(volume, "size"),
                    "volume_type": _attr(volume, "volume_type"),
                    "host": _attr(volume, "host"),
                    "image_metadata": boot_properties(_attr(volume, "volume_image_metadata")),
                    "delete_on_termination": None if dot is None else bool(dot),
                }
            )
        # Nova's root device (an admin attribute; /dev/vda when not shown), as in the inventory
        _mark_boot(attachments, _attr(server, "root_device_name") or "/dev/vda")
        attachments.sort(key=lambda a: (a["boot"], a["device"] or ""))  # data first, boot last
        groups = _attr(server, "security_groups") or []
        return {
            "server_id": server_id,
            "name": _attr(server, "name"),
            "flavor": _attr(flavor, "original_name")
            or _attr(flavor, "name")
            or _attr(flavor, "id"),
            "metadata": dict(_attr(server, "metadata") or {}),
            "security_groups": sorted({_attr(g, "name") for g in groups if _attr(g, "name")}),
            "availability_zone": _attr(server, "availability_zone"),
            "networks": networks,
            "attachments": attachments,
            "port_creation_mode": port_creation_mode,
        }

    @staticmethod
    def _pools(conn: Any, where: str) -> dict[str, dict[str, Any]]:
        """The Cinder pools of ``where`` - "the source", or the destination provider by its label
        (SDD §1 naming, review RV21-05) - by name."""
        try:
            pools = list(conn.block_storage.backend_pools())
        except Exception as exc:
            # read as any call: a 503, a connection failure, the sign-in's blip is retried - at
            # step 2 the source has stopped (SDD §7.3, review RV27-05)
            raise _failure_kind(exc)(
                f"cannot read the Cinder pools of {where} (scheduler-stats/get_pools, admin): "
                f"{exc}; the manage reference depends on the driver family (SDD §7.3.1)"
            ) from exc
        return {str(_attr(p, "name")): dict(_attr(p, "capabilities") or {}) for p in pools}

    def _resolve_storage(
        self,
        src: Any,
        dst: Any,
        attachments: list[dict[str, Any]],
        backend_map: dict[str, str],
        cloud: str = "the destination",
    ) -> dict[str, dict[str, Any]]:
        """Family, source pool and destination host of every volume (§7.3 step 0, §7.3.1); a
        refusal names the destination provider, ``cloud`` (SDD §1 naming)."""
        missing = sorted(
            {
                a["volume_type"] or "<default>"
                for a in attachments
                if (a["volume_type"] or "") not in backend_map
            }
        )
        if missing:
            raise PermanentStepError(f"no handover backend for volume type(s): {missing}")
        src_pools = self._pools(src, "the source")
        dst_backends = [
            {"pool": name, "family": storage_family(caps)}
            for name, caps in self._pools(dst, cloud).items()
        ]
        storage: dict[str, dict[str, Any]] = {}
        for att in attachments:
            vid, host = att["volume_id"], att.get("host")
            if not host or host not in src_pools:
                raise PermanentStepError(
                    f"volume {vid}: Cinder pool {host!r} is not listed by the source "
                    "(admin credentials show os-vol-host-attr:host)"
                )
            family = storage_family(src_pools[host])
            src_pool = split_host(host)[1]
            try:
                dst_host = resolve_destination(
                    family, src_pool, backend_map[att["volume_type"] or ""], dst_backends, cloud
                )
            except StorageError as exc:
                raise PermanentStepError(f"volume {vid}: {exc}") from None
            storage[vid] = {"family": family, "src_pool": src_pool, "dst_host": dst_host}
        return storage

    def _readiness(
        self,
        src: Any,
        dst: Any,
        server_id: str,
        backend_map: dict[str, str],
        plan: Plan | None = None,
        mappings: Mappings | None = None,
        profile: str = "legacy",
        cloud: str = "the destination",
        reported_roles: Collection[str] | None = None,
    ) -> dict[str, Any]:
        """Step 0 as a read-only report: what each volume would become, and every problem; with the
        plan, also what would make step 6 or 8 fail on a port, a security group, the flavor or a
        volume type - ``mappings`` as those steps apply them, the plan's by default; ``profile``
        is the destination's policy profile (§21.5), ``reported_roles`` the roles its check
        report names."""
        mode = plan.port_creation_mode if plan is not None else "nova"
        definition = self._capture_definition(src, server_id, mode)
        attachments = definition["attachments"]
        problems: list[str] = []
        if plan is not None:
            problems.extend(
                self._port_problems(
                    dst, definition["networks"], plan, server_id, profile, cloud, reported_roles
                )
            )
            problems.extend(self._group_problems(dst, definition, cloud))
            problems.extend(
                self._lookup_problems(dst, definition, mappings or plan.mappings, cloud)
            )
        local = self._local_disks(src.compute.get_server(server_id))
        if local:
            # validation rules a handover out for them, but a resize since then shows only here
            problems.append(
                "the server has " + ", ".join(local) + " on its hypervisor, which deleting it at "
                "step 4 would lose: a storage handover moves Cinder volumes only - validate the "
                "plan again for a cold or warm migration"
            )
        if attachments and not any(a["boot"] for a in attachments):
            # the destination server could not be created, nor the source again on rollback
            problems.append(
                "cannot tell which volume the server boots from: no volume is at its root device, "
                "Cinder marks none bootable and none is the first disk of a bus"
            )
        missing = sorted(
            {
                a["volume_type"] or "<default>"
                for a in attachments
                if (a["volume_type"] or "") not in backend_map
            }
        )
        if missing:
            problems.append(f"no handover backend for volume type(s): {missing}")
        src_pools: dict[str, dict[str, Any]] | None = None
        dst_pools: dict[str, dict[str, Any]] = {}
        dst_backends: list[dict[str, Any]] = []
        try:
            src_pools = self._pools(src, "the source")
            dst_pools = self._pools(dst, cloud)
            dst_backends = [
                {"pool": name, "family": storage_family(caps)} for name, caps in dst_pools.items()
            ]
        except PermanentStepError as exc:
            problems.append(str(exc))
        # the backend each destination volume type asks for (step 6's manage, audit EX-10)
        type_backends = (
            {
                str(_attr(t, "name")): _backend_specs(_attr(t, "extra_specs", default={}) or {})
                for t in dst.block_storage.types()
            }
            if plan is not None
            else {}
        )
        volumes: list[dict[str, Any]] = []
        for att in attachments:
            vid, host = att["volume_id"], att.get("host")
            entry: dict[str, Any] = {
                "volume_id": vid,
                "volume_type": att["volume_type"],
                "family": None,
                "source_pool": host,
                "destination_host": None,
                "reference": None,
                "delete_on_termination": att.get("delete_on_termination"),
            }
            target = backend_map.get(att["volume_type"] or "")
            if src_pools is not None and target:
                if not host or host not in src_pools:
                    problems.append(
                        f"volume {vid}: Cinder pool {host!r} is not listed by the source"
                    )
                else:
                    family = storage_family(src_pools[host])
                    entry["family"] = family
                    try:
                        dst_host = resolve_destination(
                            family, split_host(host)[1], target, dst_backends, cloud
                        )
                        entry["destination_host"] = dst_host
                        entry["reference"] = manage_reference(
                            family, split_host(dst_host)[1], f"volume-{vid}"
                        )
                        if plan is not None:
                            vtype = (mappings or plan.mappings).volume_types.get(
                                att["volume_type"] or "", att["volume_type"]
                            )
                            have = (dst_pools.get(dst_host) or {}).get("volume_backend_name")
                            refusing = [
                                spec
                                for spec in type_backends.get(vtype or "") or []
                                if not cinder_spec_matches(have, spec)
                            ]
                            if have and refusing:
                                problems.append(
                                    f"volume {vid}: {cloud}'s volume type {vtype!r} asks for the "
                                    f"backend {refusing[0]!r}, but step 6 manages the volume on "
                                    f"{dst_host}, whose backend is {have!r}: Cinder's scheduler "
                                    "would refuse it - map the volume type to a type of that "
                                    "backend, or its backend to the type's"
                                )
                    except StorageError as exc:
                        problems.append(f"volume {vid}: {exc}")
            volumes.append(entry)
        problems.extend(self._unmanage_blockers(src, attachments, server_id))
        return {"server_id": server_id, "volumes": volumes, "problems": problems}

    async def readiness(
        self,
        source: Provider,
        destination: Provider,
        server_id: str,
        backend_map: dict[str, str],
        plan: Plan | None = None,
        mappings: Mappings | None = None,
    ) -> dict[str, Any]:
        """Read-only handover check of one server (SDD §7.3 step 0): per volume its driver
        family, source pool, destination host and manage reference, and every problem that would
        refuse the handover. Changes nothing; the lab runs it before a real cutover."""
        src, dst = await self._halves(source, destination, plan)
        return await self._call(
            "check the handover readiness",
            lambda: self._readiness(
                src,
                dst,
                server_id,
                backend_map,
                plan,
                mappings,
                policy_profile_of(destination.capabilities, destination),
                destination.label,
                destination.capabilities.get("roles"),
            ),
        )

    async def _restore_admin_refusal(self, ctx: StepContext) -> str | None:
        """Why step 0 refuses the credential the rollback restores the source with (SDD §7.3 step
        0, §9.2, §27.5; lab finding #38): for a plan with a source project, its token's roles - the
        source's check report's when they cannot be read, none when neither names any - without
        admin, which Cinder's manage back needs. None for a plan without a source project, whose
        rollback acts with the provider's own credential, as the cutover does."""
        project = self._project(ctx.plan, ProviderRole.source, Step.HANDOVER_ROLLBACK)
        if project is None:
            return None
        conn = await self._conn(ctx.source, project)
        roles = await _in_thread(_token_roles, conn)
        caps = ctx.source.capabilities
        if roles is None:
            roles = set(project_roles(caps, project) or [])
        if "admin" in roles:
            return None
        named = project_words(project, project_check(caps, project))
        return (
            f"the credential of project {named} at {ctx.source.label}, the plan's source project, "
            "lacks admin: the rollback manages the volumes back and recreates the server with it"
        )

    async def _gpu_mapping_refusal(self, ctx: StepContext) -> str | None:
        """Why step 0 refuses a GPU VM's mapping (SDD §7.3 step 0, §22.4): it no longer applies to
        the destination's flavors, read once for the step before the stop - for a GPU VM only,
        its GPUs read with the profile its source declares for its flavor -, and step 8 would
        create its server with a same-named flavor or without its GPU. None for a VM without a
        GPU and for a mapping that applies; flavors that cannot be read are a transient failure."""
        vm = ctx.migration.vm
        declared = declared_gpu_profile(vm, ctx.source)
        if not vm_gpus(vm, declared):
            return None
        where = ctx.destination.label
        try:
            # the plan's destination credential (SDD §7.3, §27.5)
            inventory = await for_step(
                self.providers, Step.HANDOVER, ctx.destination, ctx.plan
            ).inventory()
        except ProviderError as exc:
            raise TransientStepError(
                f"could not read the flavors of {where} for the GPU flavor of {vm.name}: {exc}"
            ) from exc
        return gpu_mapping_refusal(
            vm, ctx.plan, ctx.source.kind, inventory, where, declared_profile=declared
        )

    @staticmethod
    def _local_disks(server: Any) -> list[str]:
        """The server's disks on its hypervisor, read as the inventory reads them (SDD §4.2): a
        root disk from an image, the ephemeral (GiB) and swap (MiB) disks of the flavor Nova embeds
        - from compute 2.47 on; a source without 2.85 is refused anyway (review RV26-09)."""
        flavor = _attr(server, "flavor", default={}) or {}
        ephemeral, swap = _attr(flavor, "ephemeral"), _attr(flavor, "swap")
        disks = []
        if _attr(_attr(server, "image", default={}) or {}, "id"):
            disks.append("a root disk from an image")
        if int(ephemeral or 0) > 0:
            disks.append(f"an ephemeral disk of {int(ephemeral)} GiB")
        if int(swap or 0) > 0:
            disks.append(f"a swap disk of {int(swap)} MiB")
        return disks

    @staticmethod
    def _port_problems(
        dst: Any,
        networks: list[dict[str, Any]],
        plan: Plan,
        vm_id: str,
        profile: str = "legacy",
        cloud: str = "the destination",
        reported_roles: Collection[str] | None = None,
    ) -> list[str]:
        """What would make step 8 fail on a port, or put it where it must not go, found while the
        VM still runs (§7.3 step 0): its RHOSO network does not resolve with step 8's lookup, the
        credential may not put a port there, or an address step 8 would give it is one Neutron
        refuses there (§6.6)."""
        neutron = plan.port_creation_mode == "neutron"
        # the token's roles read for the run - the destination's check report's when they cannot
        # be read; when neither names any, a port that needs a role is refused, as the kit refuses
        # it (SDD §7.3 step 0, §7.2, review RV20-07)
        roles = _token_roles(dst)
        if roles is None and reported_roles is not None:
            roles = set(reported_roles)
        problems: list[str] = []
        for n in networks:
            target, addresses = HandoverExecutor._destination_nic(plan, vm_id, n)
            where = f"port {n.get('port_id')} ({n.get('mac_address')})"
            try:
                network = _destination_network(
                    dst, target, cloud, plan.destination_project is not None
                )
            except PermanentStepError as exc:
                problems.append(f"{where}: {exc}")
                continue
            # another project's network only when shared or external, and from a role the
            # destination's policy profile counts: the admin credential sees every project's
            # private networks (§6.6, §21.5)
            project = _attr(network, "project_id")
            why_not = port_refusal_at_run(
                {
                    "own": project == dst.current_project_id,
                    "shared": bool(_attr(network, "is_shared", False)),
                    "external": bool(_attr(network, "is_router_external", False)),
                },
                roles,
                profile,
                where=cloud,
            )
            if why_not:
                problems.append(f"{where} on {target!r} of {cloud} (project {project}): {why_not}")
            net_id = _attr(network, "id")
            subnets = list(dst.network.subnets(network_id=net_id))
            # Nova keeps one address per port (step 8)
            given = addresses if neutron else addresses[:1]
            for address in given:
                why = address_refusal(address, subnets, neutron=neutron, mac=n.get("mac_address"))
                if why:
                    problems.append(f"{where} on {target!r} of {cloud}: {address} {why}")
            # what another port of the network holds: Neutron refuses its address, and with the MAC
            # kept the MAC - all but the earlier attempt's own port, which step 8 uses again
            mine = (
                {
                    _attr(p, "id")
                    for p in HandoverExecutor._earlier_ports(dst, n, network, addresses)
                }
                if neutron and n.get("port_id")
                else set()
            )
            for address in given:
                holders = [
                    _attr(p, "id")
                    for p in dst.network.ports(
                        network_id=net_id, fixed_ips=[f"ip_address={address}"]
                    )
                    if address in [ip.get("ip_address") for ip in _attr(p, "fixed_ips") or []]
                    and _attr(p, "id") not in mine
                ]
                if holders:
                    problems.append(
                        f"{where} on {target!r} of {cloud}: {address} is held by port {holders[0]}"
                    )
            mac = str(n.get("mac_address") or "").lower()
            if neutron and mac:
                holders = [
                    _attr(p, "id")
                    for p in dst.network.ports(network_id=net_id, mac_address=mac)
                    if str(_attr(p, "mac_address") or "").lower() == mac
                    and _attr(p, "id") not in mine
                ]
                if holders:
                    problems.append(
                        f"{where} on {target!r} of {cloud}: MAC {mac} is held by port {holders[0]}"
                    )
        return problems

    @staticmethod
    def _group_problems(
        dst: Any, definition: dict[str, Any], cloud: str = "the destination"
    ) -> list[str]:
        """The security groups step 8 asks for by name that are not exactly one group of the
        credential's project, found while the VM still runs (§7.3 step 0): the server's, which
        Nova looks up by name (``default`` aside), and each port's, which ``definition`` names in
        "neutron" mode only (step 2) and step 8 looks up for the port it creates. Step 8 runs after
        the source server was deleted."""
        askers: dict[str, list[str]] = {}
        for name in definition.get("security_groups") or []:
            if name != "default":
                askers.setdefault(name, []).append("the server")
        for n in definition["networks"]:
            for name in n.get("security_groups") or []:
                askers.setdefault(name, []).append(f"port {n.get('port_id')}")
        problems: list[str] = []
        for name, who in askers.items():
            found = list(dst.network.security_groups(name=name, project_id=dst.current_project_id))
            if len(found) != 1:
                many = f"{len(found)} security groups" if found else "no security group"
                problems.append(
                    f"{', '.join(who)}: {cloud} has {many} named {name!r} in the credential's "
                    "project"
                )
        return problems

    @staticmethod
    def _lookup_problems(
        dst: Any, definition: dict[str, Any], mappings: Mappings, cloud: str = "the destination"
    ) -> list[str]:
        """The flavor step 8 and the volume types step 6 would ask RHOSO for and it lacks, found
        while the VM still runs (§7.3 step 0): both steps run after the source server was deleted.
        Each is chosen as those steps choose it - the mapping, else the source's own name."""
        problems: list[str] = []
        source = definition["flavor"]
        flavor = mappings.flavors.get(source, source)
        if flavor and dst.compute.find_flavor(flavor, ignore_missing=True) is None:
            problems.append(
                f"the server's flavor {source!r}: {cloud} has no flavor named {flavor!r}"
            )
        known = {str(_attr(t, "name")) for t in dst.block_storage.types()}
        missing: dict[str, list[str]] = {}
        for att in definition["attachments"]:
            vtype = mappings.volume_types.get(att["volume_type"] or "", att["volume_type"])
            if vtype and vtype not in known:
                missing.setdefault(vtype, []).append(str(att["volume_id"]))
        for vtype, volumes in missing.items():
            which = f"volume {volumes[0]}" if len(volumes) == 1 else f"volumes {', '.join(volumes)}"
            problems.append(f"{which}: {cloud} has no volume type named {vtype!r}")
        return problems

    @staticmethod
    def _unmanage_blockers(
        src: Any, attachments: list[dict[str, Any]], server_id: str
    ) -> list[str]:
        """What would make step 3, 4 or 5 fail, found while the VM still runs (§7.3 step 0).

        Cinder refuses to unmanage encrypted volumes, volumes with snapshots and volumes in a
        group (``volume.api.API.delete(unmanage_only=True)``, Wallaby and later); keeping a volume
        when its server is deleted needs compute microversion 2.85; a volume another server holds
        too never becomes available when the source server is deleted (audit EX-09).
        """
        problems: list[str] = []
        version = _attr(src.compute.get_endpoint_data(), "max_microversion")
        if _microversion(version) < _microversion(KEEP_MICROVERSION):
            problems.append(
                "the source compute API supports microversion "
                f"{microversion_text(version) or 'unknown'}; keeping the volumes when the source "
                f"server is deleted needs {KEEP_MICROVERSION}"
            )
        for att in attachments:
            vid = att["volume_id"]
            volume = src.block_storage.get_volume(vid)
            if _attr(volume, "encryption_key_id") or _attr(volume, "is_encrypted") is True:
                problems.append(f"volume {vid} is encrypted: Cinder cannot unmanage it")
            if _attr(volume, "group_id") or _attr(volume, "consistency_group_id"):
                problems.append(f"volume {vid} belongs to a group: remove it from the group first")
            holders = sorted(
                {
                    str(_attr(a, "server_id") or "an attachment without a server")
                    for a in _attr(volume, "attachments") or []
                    if _attr(a, "server_id") != server_id
                }
            )
            if holders:
                problems.append(
                    f"volume {vid} is attached to another server too ({', '.join(holders)}): it "
                    "would never become available once the source server is deleted - detach it "
                    "there first"
                )
            snapshots = len(
                list(src.block_storage.snapshots(details=False, all_projects=True, volume_id=vid))
            )
            if snapshots:
                problems.append(
                    f"volume {vid} has {snapshots} snapshot(s): Cinder cannot unmanage it "
                    "until they are deleted"
                )
        return problems

    def _set_delete_on_termination(
        self, conn: Any, server_id: str, volume_id: str, value: bool
    ) -> None:
        """PUT os-volume_attachments (microversion 2.85) and read it back (§7.3 step 3)."""
        url = f"/servers/{server_id}/os-volume_attachments/{volume_id}"
        _checked(
            conn.compute.put(
                url,
                json={"volumeAttachment": {"volumeId": volume_id, "delete_on_termination": value}},
                microversion=KEEP_MICROVERSION,
            ),
            f"Nova refused delete_on_termination={value} on {volume_id}",
        )
        shown = _checked(
            conn.compute.get(url, microversion=KEEP_MICROVERSION),
            f"reading the attachment of {volume_id}",
        ).json()["volumeAttachment"]
        if shown.get("delete_on_termination") is not value:
            raise PermanentStepError(
                f"Nova did not set delete_on_termination={value} on {volume_id} "
                f"(it reports {shown.get('delete_on_termination')!r})"
            )

    def _wait_available(self, conn: Any, volume_ids: list[str]) -> None:
        """Wait until each volume is available: Nova builds a server only on available ones."""
        for volume_id in volume_ids:
            conn.block_storage.wait_for_status(
                conn.block_storage.get_volume(volume_id),
                status="available",
                failures=["error"],
                interval=self.poll_s,
                wait=self.wait_s,
            )

    @staticmethod
    def _set_boot_properties(conn: Any, volume_id: str, metadata: dict[str, str]) -> None:
        _checked(
            conn.block_storage.post(
                f"/volumes/{volume_id}/action",
                json={"os-set_image_metadata": {"metadata": metadata}},
            ),
            f"Cinder refused the boot properties of {volume_id}",
        )

    def _unmanage(self, conn: Any, volume_id: str, journal: _Journal, sent: str) -> None:
        """``os-unmanage``, journaled as ``sent`` once Cinder accepts it (SDD §7.3): after a crash
        during the wait a resume waits again, or goes on when Cinder no longer knows the volume."""
        try:
            volume = conn.block_storage.get_volume(volume_id)
        except Exception as exc:
            if journal.done(sent) and _not_found(exc):
                return
            raise
        if not journal.done(sent):
            _checked(
                conn.block_storage.post(f"/volumes/{volume_id}/action", json={"os-unmanage": None}),
                f"Cinder refused to unmanage {volume_id}",
            )
            journal.mark(sent)
        conn.block_storage.wait_for_delete(volume, interval=self.poll_s, wait=self.wait_s)

    def _manage(
        self,
        conn: Any,
        host: str,
        ref: dict[str, str],
        name: str | None,
        volume_type: str | None,
        bootable: bool,
        journal: _Journal,
        sent: str,
    ) -> str:
        """``manage`` at block storage microversion 3.8, journaled as ``sent`` with the new volume
        id once Cinder accepts it (SDD §7.3 step 6): after a crash during the wait a resume waits
        for that volume instead of managing the object again, which the first manage renamed."""
        if journal.done(sent):
            volume_id = journal.get(sent)["volume_id"]
            conn.block_storage.wait_for_status(
                conn.block_storage.get_volume(volume_id),
                status="available",
                failures=["error", "error_managing"],
                interval=self.poll_s,
                wait=self.wait_s,
            )
            return str(volume_id)
        body: dict[str, Any] = {
            "host": host,
            "ref": ref,
            "name": name,
            "bootable": bootable,
        }
        if volume_type:
            body["volume_type"] = volume_type
        response = _checked(
            conn.block_storage.post(
                "/manageable_volumes", json={"volume": body}, microversion=MANAGE_MICROVERSION
            ),
            f"Cinder refused to manage {ref} on {host}",
        )
        volume_id = response.json()["volume"]["id"]
        journal.mark(sent, volume_id=str(volume_id))
        conn.block_storage.wait_for_status(
            conn.block_storage.get_volume(volume_id),
            status="available",
            failures=["error", "error_managing"],
            interval=self.poll_s,
            wait=self.wait_s,
        )
        return str(volume_id)

    @staticmethod
    def _bdm(attachments: list[dict[str, Any]], ids: dict[str, str]) -> list[dict[str, Any]]:
        """Block-device mapping in device order, every volume kept: the destination never deletes
        its volumes, and a build Nova aborts deletes those flagged delete_on_termination - a
        recreated source gets its journaled flags back only once it runs (SDD §7.3, review
        RV35B-04)."""
        ordered = sorted(attachments, key=lambda a: (not a["boot"], a["device"] or ""))
        return [
            {
                "boot_index": 0 if a["boot"] else -1,
                "uuid": ids[a["volume_id"]],
                "source_type": "volume",
                "destination_type": "volume",
                "delete_on_termination": False,
            }
            for a in ordered
        ]

    @staticmethod
    def _source_ports(
        conn: Any, networks: list[dict[str, Any]], journal: _Journal
    ) -> list[dict[str, str]]:
        """The source server's NICs for its recreation (SDD §7.3 rollback): a port a user created
        survives the server's deletion and is used again - unbound, or unbound now when Nova's
        deletion could not; a port Nova created is gone and is recreated with its MAC, every fixed
        IP, its security groups, its port-security flag and the rollback's description (journaled,
        so a resume does not create it twice; one created while its answer was lost is found by
        that description). A definition journaled without ports keeps its network and first
        address."""
        nics: list[dict[str, str]] = []
        for n in networks:
            if not n.get("port_id"):
                nic = {"uuid": n["network_id"]}
                if n.get("fixed_ip"):
                    nic["fixed_ip"] = n["fixed_ip"]
                nics.append(nic)
                continue
            key = f"rb:port:{n['port_id']}"
            if journal.done(key):
                port = _existing_port(conn, journal.get(key)["port_id"])
                if port is not None:
                    _free_for_the_source(conn, port)  # bound to a server that is gone (RV36B-02)
            if not journal.done(key) or port is None:
                # none yet, or the journaled one gone - with a failed build Nova deleted, by
                # hand -: created again and journaled anew (SDD §7.3 rollback, review RV36B-02)
                port = _existing_port(conn, n["port_id"])
                if port is not None and _free_for_the_source(conn, port):
                    port_id = n["port_id"]  # the user's own, left bound or not (review RV37A-03)
                elif (earlier := HandoverExecutor._earlier_source_port(conn, n)) is not None:
                    port_id = str(_attr(earlier, "id"))  # its answer lost (review RV37A-04)
                else:
                    fixed_ips = [{k: v for k, v in ip.items() if v} for ip in n["fixed_ips"]]
                    # never an address the source's Neutron derives from the kept MAC itself:
                    # sent, it is refused or allocated twice (SLAAC, DHCPv6-stateless, §7.3)
                    subnets = list(conn.network.subnets(network_id=n["network_id"]))
                    attrs: dict[str, Any] = {
                        "network_id": n["network_id"],
                        "mac_address": n["mac_address"],
                        "fixed_ips": requested_ips(fixed_ips, subnets),
                        "description": rollback_port_description(n["port_id"]),
                    }
                    # a definition journaled before step 2 recorded them has none
                    if n.get("security_group_ids") is not None:
                        attrs["security_group_ids"] = n["security_group_ids"]
                    if n.get("port_security_enabled") is not None:
                        attrs["is_port_security_enabled"] = n["port_security_enabled"]
                    created = conn.network.create_port(**attrs)
                    port_id = str(_attr(created, "id"))
                journal.mark(key, port_id=port_id)
            nics.append({"port": journal.get(key)["port_id"]})
        return nics

    @staticmethod
    def _earlier_source_port(conn: Any, n: dict[str, Any]) -> Any:
        """The unbound port an earlier rollback attempt created for the journaled port ``n`` while
        its answer was lost, or ``None`` (SDD §7.3 rollback, review RV37A-04): on the source network
        with the MAC - Neutron gives a MAC to one port of a network - and the rollback's
        description."""
        description = rollback_port_description(n["port_id"])
        return next(
            (
                p
                for p in conn.network.ports(
                    network_id=n["network_id"], mac_address=n["mac_address"]
                )
                if _attr(p, "description") == description and not _attr(p, "device_id")
            ),
            None,
        )

    @staticmethod
    def _earlier_ports(
        conn: Any, n: dict[str, Any], network: Any, addresses: list[str]
    ) -> list[Any]:
        """The unbound port an earlier attempt of step 8 created for the journaled port ``n``, which
        step 8 uses again: its description, on the target network, in the credential's project,
        with the MAC and exactly the addresses. The admin credential sees every project's ports,
        and a cold or warm migration of the same VM may have left one (§7.3)."""
        description = port_description(n["port_id"])
        mac = str(n.get("mac_address") or "").lower()
        # not counting the addresses Neutron derives itself on SLAAC or DHCPv6-stateless subnets:
        # it adds them to every port it creates (§6.6)
        subnets = list(conn.network.subnets(network_id=_attr(network, "id")))
        wanted = sorted(
            ip["ip_address"]
            for ip in requested_ips([{"ip_address": a} for a in addresses], subnets)
        )
        return [
            p
            for p in conn.network.ports(description=description)
            if _attr(p, "description") == description
            and not _attr(p, "device_id")
            and _attr(p, "network_id") == _attr(network, "id")
            and str(_attr(p, "mac_address") or "").lower() == mac
            and sorted(
                ip.get("ip_address") or ""
                for ip in requested_ips(list(_attr(p, "fixed_ips") or []), subnets)
            )
            == wanted
            and _attr(p, "project_id") == conn.current_project_id
        ]

    @staticmethod
    def _destination_nic(plan: Plan, vm_id: str, n: dict[str, Any]) -> tuple[str, list[str]]:
        """A journaled port's RHOSO network and addresses (SDD §7.3 step 8): its NIC override's
        network, else the mapped one; the override's addresses, else its own."""
        entry = plan.nic_override(vm_id, n.get("mac_address"))
        network = (entry.network if entry is not None else None) or plan.mappings.networks.get(
            n["network"], n["network"]
        )
        if entry is not None and entry.fixed_ips is not None:
            return network, list(entry.fixed_ips)
        own = [ip["ip_address"] for ip in n.get("fixed_ips") or []]
        # a definition journaled before every address was: its first one
        return network, own or ([n["fixed_ip"]] if n.get("fixed_ip") else [])

    @staticmethod
    def _destination_ports(
        conn: Any,
        definition: dict[str, Any],
        plan: Plan,
        vm_id: str,
        journal: _Journal,
        cloud: str = "the destination",
    ) -> list[dict[str, str]]:
        """Each port created first through Neutron on the mapped network with its MAC, every fixed
        IP, its security groups and its port-security flag (SDD §7.3 step 8), journaled: a resume
        boots on the journaled port, or on the one a create sent before a crash made - unbound,
        with its description, on the target network, in the credential's project, with the MAC and
        exactly the addresses. Nova applies a server's security groups only to ports it creates."""
        nics: list[dict[str, str]] = []
        for n in definition["networks"]:
            key = f"dst_port:{n['port_id']}"
            if not journal.done(key):
                description = port_description(n["port_id"])
                target, addresses = HandoverExecutor._destination_nic(plan, vm_id, n)
                network = _destination_network(
                    conn, target, cloud, plan.destination_project is not None
                )
                project_id = conn.current_project_id
                earlier = HandoverExecutor._earlier_ports(conn, n, network, addresses)
                if earlier:
                    port = earlier[0]
                else:
                    subnets = list(conn.network.subnets(network_id=_attr(network, "id")))
                    attrs: dict[str, Any] = {
                        "network_id": _attr(network, "id"),
                        "mac_address": n["mac_address"],
                        # by address: Neutron picks the destination subnet that holds it; never
                        # one Neutron derives from the MAC itself (SLAAC, DHCPv6-stateless, §6.6)
                        "fixed_ips": requested_ips([{"ip_address": a} for a in addresses], subnets),
                        "security_group_ids": [
                            _attr(
                                conn.network.find_security_group(
                                    name, ignore_missing=False, project_id=project_id
                                ),
                                "id",
                            )
                            for name in n.get("security_groups") or []
                        ],
                        "description": description,
                    }
                    if n.get("port_security_enabled") is not None:
                        attrs["is_port_security_enabled"] = n["port_security_enabled"]
                    port = conn.network.create_port(**attrs)
                journal.mark(key, port_id=str(_attr(port, "id")))
            nics.append({"port": journal.get(key)["port_id"]})
        return nics

    def _create_server(
        self,
        conn: Any,
        definition: dict[str, Any],
        flavor: str,
        networks: list[dict[str, Any]],
        bdm: list[dict[str, Any]],
        journal: _Journal,
        sent: str,
    ) -> str:
        """Create a server, journaled as ``sent`` with its id once Nova accepts it (SDD §7.3): after
        a crash or a timeout while Nova builds it a resume waits for that server instead of
        creating a second one on the same volumes; one Nova no longer knows is created again."""
        if journal.done(sent):
            server = _existing_server(conn, journal.get(sent)["server_id"])
            if server is not None:
                conn.compute.wait_for_server(
                    server,
                    status="ACTIVE",
                    failures=["ERROR"],
                    interval=self.poll_s,
                    wait=self.wait_s,
                )
                return str(_attr(server, "id"))
        flavor_obj = conn.compute.find_flavor(flavor, ignore_missing=False)
        params: dict[str, Any] = {
            "name": definition["name"],
            "flavor_id": _attr(flavor_obj, "id"),
            "networks": networks,
            "block_device_mapping": bdm,
            "metadata": definition.get("metadata") or {},
        }
        if definition.get("security_groups"):
            params["security_groups"] = [{"name": n} for n in definition["security_groups"]]
        server = conn.compute.create_server(**params)
        journal.mark(sent, server_id=str(_attr(server, "id")))
        conn.compute.wait_for_server(
            server, status="ACTIVE", failures=["ERROR"], interval=self.poll_s, wait=self.wait_s
        )
        return str(_attr(server, "id"))

    async def _cutover(self, ctx: StepContext) -> StepResult:
        rdir = self.run_dir(ctx)
        journal = await _in_thread(_Journal, rdir / JOURNAL_FILE)
        if journal.done("rb:create_source"):
            # a Retry after a rollback attempt that recreated the source: that rollback unmanaged
            # every volume at RHOSO, so this journal's cutover can never complete, and the source
            # runs - refused before any call and before the clock opens (SDD §7.3, RV36B-03)
            recreated = journal.get("rb:create_source")["server_id"]
            raise PermanentStepError(
                f"a rollback attempt recreated the source server {recreated}, which runs: roll "
                "back to finish it"
            )
        if not journal.data["order"] and ctx.destination.kind == ProviderKind.rhoso:
            # RHOSO 18.0's computes cannot attach a volume Cinder's manage adopted: a migration
            # validated before the rule is refused before any call, its VM running; a cutover
            # begun finishes or rolls back (SDD §7.3 step 0, §9.2, lab finding #29)
            raise PermanentStepError(
                "storage handover refused: "
                + RHOSO_MANAGE_REASON.format(destination=ctx.destination.label)
            )
        # each half's project credential signs in before the first call, a resumed cutover's too:
        # one that cannot fails the attempt before anything of it - a first attempt with its
        # source running (SDD §7.1, §27.7)
        for side in (ProviderRole.source, ProviderRole.destination):
            await self._sign_in(ctx, side)
        src, dst = await self._halves(ctx.source, ctx.destination, ctx.plan)
        # the plan's mappings overlaid with the flavor preflight matched: what steps 6 and 8 apply
        # (SDD §7.2)
        mappings = effective_mappings(ctx.plan.mappings, ctx.migration.resolved_mappings)
        backend_map = ctx.plan.handover.backend_map
        server_id = ctx.migration.vm.source_id

        if not journal.data["order"]:
            # step 0: everything that can be checked while the VM still runs (§7.3, §7.3.1)
            report = await self.readiness(
                ctx.source, ctx.destination, server_id, backend_map, ctx.plan, mappings
            )
            problems = list(report["problems"])
            try:
                gpu = await self._gpu_mapping_refusal(ctx)
            except TransientStepError:
                if not problems:
                    raise
                gpu = None  # refused anyway: the next attempt judges the GPU flavor
            if gpu:
                problems.append(gpu)
            restorer = await self._restore_admin_refusal(ctx)
            if restorer:
                problems.append(restorer)
            if problems:
                raise PermanentStepError("storage handover refused: " + "; ".join(problems))

        def settle(server: Any) -> Any:
            """The server once a start Nova runs ended: a rollback's, its wait cut off, reads
            SHUTOFF until the guest runs, and Nova refuses a stop meanwhile (SDD §7.3 step 1,
            review RV33-02)."""
            deadline = time.monotonic() + self.wait_s
            while _starting(server):
                if time.monotonic() > deadline:
                    raise TimeoutError(
                        f"Timeout waiting for the start of server {server_id} to end"
                    )
                time.sleep(self.poll_s or 0.1)
                server = src.compute.get_server(server_id)
            return server

        def stop(server: Any, again: bool = False) -> Any:
            server = settle(server)
            if not _stopped(server):
                # a stop that runs - the one a retry finds, the server reading ACTIVE until the
                # guest is down - is waited for: Nova refuses a second (409), as it refuses a stop
                # of a server another stop ended meanwhile (RV27-03)
                if not _stopping(server):
                    try:
                        src.compute.stop_server(server)
                    except Exception as exc:
                        if not _conflict(exc):
                            raise
                        again_read = src.compute.get_server(server_id)
                        if not (_stopping(again_read) or _stopped(again_read)):
                            raise
                # Nova accepted a stop: should the wait fail, a rollback starts the source; the
                # first one's time stays, the clock's start (SDD §7.3 step 1) - a re-stop's is the
                # start of a new outage (review RV33-04)
                if not journal.done("sent:stop_source"):
                    journal.mark("sent:stop_source")
                if again:
                    journal.mark("sent:restop_source")
            # the server as it reads SHUTOFF: Nova's record of the shutdown (SDD §7.3 step 1)
            return src.compute.wait_for_server(
                server, status="SHUTOFF", interval=self.poll_s, wait=self.wait_s
            )

        def to_stop_again() -> Any:
            # resumed past the stop: a rollback's start Nova performed while its wait failed -
            # which journals nothing - or an operator's start runs the source again, and a later
            # step deletes it; a source already gone was deleted by the attempt before, which
            # failed before it journaled that (SDD §7.3 step 1, review 31)
            server = _existing_server(src, server_id)
            if server is None:
                return None
            if _reached_by_deletion(journal, server):
                # Nova starts no server it deletes or that a failed deletion left in ERROR, and
                # its stop of one never reads SHUTOFF - step 4 sends the deletion again (reviews
                # RV33-03, RV35B-01)
                return None
            return settle(server)

        restopping = False
        restops_before = journal.last("sent:restop_source")
        # the source as the step last read it SHUTOFF: the shutdown the clock starts at (§7.3)
        shut: Any = None
        try:
            if not journal.done("stop_source"):
                server = await self._call(
                    "stop source server", lambda: settle(src.compute.get_server(server_id))
                )
                if journal.done("sent:stop_source") and _active(server) and not _stopping(server):
                    # only the first stop was journaled as sent, its wait failed or cut off: a
                    # rollback's start Nova performed, or an operator's, ran the source since -
                    # that outage ended and this stop opens a new one (SDD §5.2, §7.3 step 1,
                    # review RV34B-04) - marked first: a close that fails never reopens the clock
                    # at the first stop (review RV35B-03)
                    restopping = True
                    await outlive_cancel(ctx.mark_downtime_end())
                    shut = await self._call("stop source server", lambda: stop(server, again=True))
                else:
                    shut = await self._call("stop source server", lambda: stop(server))
                await _in_thread(journal.mark, "stop_source")
            elif not journal.done("delete_source"):
                server = await self._call("stop source server", to_stop_again)
                shut = server
                if server is not None and not _stopped(server):
                    # it ran since the first stop: that outage ended - the clock closes - and this
                    # stop opens a new one (SDD §5.2, §7.3 step 1, reviews RV33-04, RV35B-03)
                    restopping = True
                    await outlive_cancel(ctx.mark_downtime_end())
                    shut = await self._call("stop source server", lambda: stop(server, again=True))
        except (Exception, asyncio.CancelledError):
            # SDD §7.3 step 1: the stop Nova accepted may have stopped the source - the clock opens
            # at its request, so the rollback starts the source again and a cancel is refused; a
            # re-stop opens the new outage only once Nova accepted it (refused, the source runs)
            if not restopping:
                stop_key = "sent:stop_source"
            elif journal.last("sent:restop_source") > restops_before:
                stop_key = "sent:restop_source"
            else:
                stop_key = ""
            sent = journal.get(stop_key) if stop_key else {}
            if sent:
                at = datetime.fromisoformat(sent["at"])
                await outlive_cancel(ctx.mark_downtime_start(at=at))
                # that time stands in for a shutdown no read has seen: the attempt that reads the
                # source SHUTOFF moves the clock to it (SDD §7.3 step 1, lab finding #36)
                if journal.last("clock_at_request") < journal.last(stop_key):
                    await outlive_cancel(
                        _in_thread(journal.mark, "clock_at_request", stop=stop_key)
                    )
            raise
        if not restopping:
            # a re-stop's outage opens below, after its own shutdown: nothing of it stood in
            await self._move_clock(ctx, journal, shut)
        await outlive_cancel(ctx.mark_downtime_start())

        definition_path = rdir / DEFINITION_FILE
        if not journal.done("save_definition"):
            mode = ctx.plan.port_creation_mode
            definition = await self._call(
                "record source definition",
                lambda: self._capture_definition(src, server_id, mode),
            )
            definition["storage"] = await _in_thread(
                self._resolve_storage,
                src,
                dst,
                definition["attachments"],
                backend_map,
                ctx.destination.label,
            )
            await _in_thread(_write_json, definition_path, definition)
            await _in_thread(journal.mark, "save_definition")
        definition = await _in_thread(_read_json, definition_path)
        attachments: list[dict[str, Any]] = definition["attachments"]

        # step 3: keep every volume when the server is deleted (runs journaled before this order
        # had detached and unmanaged volumes already: nothing to keep for those). A rollback
        # attempt since the last keep may have given delete_on_termination back - even with its
        # answer lost: kept again while the source server exists (SDD §7.3 step 3, RV33-01)
        exists: list[bool] = []  # read once, for the first volume a rollback attempt followed
        for att in attachments:
            vid = att["volume_id"]
            if journal.done(f"detach:{vid}") or journal.done(f"unmanage_src:{vid}"):
                continue
            key = f"keep:{vid}"
            if journal.done(key):
                if journal.done("delete_source") or journal.last(key) > journal.last("rb:attempt"):
                    continue
                if not exists:
                    found = await self._call(
                        "read the source server", lambda: _existing_server(src, server_id)
                    )
                    exists.append(found is not None)
                if not exists[0]:
                    continue  # gone: Nova settled its volumes with it
            await self._call(
                f"keep {vid} when the source server is deleted",
                lambda v=vid: self._set_delete_on_termination(src, server_id, v, False),
            )
            await _in_thread(journal.mark, key)

        # step 4: delete the source server; its volumes become available
        if not journal.done("delete_source"):

            def delete_source() -> None:
                server = _existing_server(src, server_id)
                if server is not None:
                    # tried first: Nova may take the deletion while its answer is an error or
                    # lost, which journals nothing as sent (SDD §7.3, review RV35B-01)
                    if not journal.done("try:delete_source"):
                        journal.mark("try:delete_source")
                    src.compute.delete_server(server, ignore_missing=True)
                    # Nova accepted it: a retry stops no server Nova deletes (step 1, RV33-03)
                    if not journal.done("sent:delete_source"):
                        journal.mark("sent:delete_source")
                    src.compute.wait_for_delete(server, interval=self.poll_s, wait=self.wait_s)
                for att in attachments:
                    if journal.done(f"unmanage_src:{att['volume_id']}"):
                        continue
                    src.block_storage.wait_for_status(
                        src.block_storage.get_volume(att["volume_id"]),
                        status="available",
                        failures=["error"],
                        interval=self.poll_s,
                        wait=self.wait_s,
                    )

            await self._call("delete the source server", delete_source)
            await _in_thread(journal.mark, "delete_source")

        # step 5: unmanage at the source (Cinder refuses attached volumes)
        for att in attachments:
            key = f"unmanage_src:{att['volume_id']}"
            if not journal.done(key):
                await self._call(
                    f"unmanage {att['volume_id']} at the source",
                    lambda vid=att["volume_id"]: self._unmanage(
                        src, vid, journal, f"sent:unmanage_src:{vid}"
                    ),
                )
                await _in_thread(journal.mark, key)

        storage: dict[str, dict[str, Any]] = definition.get("storage") or {}
        dest_ids: dict[str, str] = {}
        for att in attachments:
            key = f"manage_dst:{att['volume_id']}"
            if not journal.done(key):
                vtype = att["volume_type"] or ""
                ref = storage.get(att["volume_id"])
                if ref:
                    host = ref["dst_host"]
                    manage_ref = manage_reference(
                        ref["family"], split_host(host)[1], f"volume-{att['volume_id']}"
                    )
                else:  # a definition journaled before §7.3.1: RBD
                    host = backend_map[vtype]
                    manage_ref = {"source-name": f"volume-{att['volume_id']}"}
                dest_id = await self._call(
                    f"manage {att['volume_id']} in {ctx.destination.label}",
                    lambda a=att, t=vtype, h=host, r=manage_ref: self._manage(
                        dst,
                        h,
                        r,
                        a["name"],
                        mappings.volume_types.get(t, a["volume_type"]),
                        a["boot"],
                        journal,
                        f"sent:manage_dst:{a['volume_id']}",
                    ),
                )
                await _in_thread(journal.mark, key, dest_id=dest_id)
            dest_ids[att["volume_id"]] = journal.get(key)["dest_id"]

        for att in attachments:
            metadata = att.get("image_metadata") or {}
            key = f"meta_dst:{att['volume_id']}"
            if metadata and not journal.done(key):
                await self._call(
                    f"restore the boot properties of {att['volume_id']} in {ctx.destination.label}",
                    lambda v=dest_ids[att["volume_id"]], m=metadata: self._set_boot_properties(
                        dst, v, m
                    ),
                )
                await _in_thread(journal.mark, key)

        if not journal.done("create_server"):

            def create() -> str:
                # the mode the definition was recorded in (step 2), as a resume must keep it
                vm_id = ctx.migration.vm.source_id
                if definition.get("port_creation_mode") == "neutron":
                    networks = self._destination_ports(
                        dst, definition, ctx.plan, vm_id, journal, ctx.destination.label
                    )
                else:
                    networks = []
                    for n in definition["networks"]:
                        target, addresses = self._destination_nic(ctx.plan, vm_id, n)
                        network = _destination_network(
                            dst,
                            target,
                            ctx.destination.label,
                            ctx.plan.destination_project is not None,
                        )
                        net = {"uuid": _attr(network, "id")}
                        # Nova keeps one address per port: its override's, else its first
                        if addresses:
                            net["fixed_ip"] = addresses[0]
                        networks.append(net)
                flavor = mappings.flavors.get(definition["flavor"], definition["flavor"])
                return self._create_server(
                    dst,
                    definition,
                    flavor,
                    networks,
                    self._bdm(attachments, dest_ids),
                    journal,
                    "sent:create_server",
                )

            new_id = await self._call(f"create the server in {ctx.destination.label}", create)
            await _in_thread(journal.mark, "create_server", server_id=new_id)
        return StepResult(
            destination_server_id=journal.get("create_server")["server_id"],
            details={"journal": list(journal.data["order"])},
        )

    # -- rollback --------------------------------------------------------------------------------
    async def _rollback(self, ctx: StepContext) -> StepResult:
        rdir = self.run_dir(ctx)
        journal = await _in_thread(_Journal, rdir / JOURNAL_FILE)
        rollback = Step.HANDOVER_ROLLBACK
        # the source's restore with the plan's source credential: Cinder's manage adopts the
        # volumes into its project and Nova creates the server there, so a project's VM comes back
        # in its own project, never the provider's (SDD §7.3, §27.5, lab finding #38)
        src = await self._conn(ctx.source, self._project(ctx.plan, ProviderRole.source, rollback))
        server_id = ctx.migration.vm.source_id
        definition_path = rdir / DEFINITION_FILE
        if not journal.data["order"]:
            # a rollback that archived its journal before the migration recorded what it did - a
            # stop or a failed save in between - reports the VM it recreated again (audit EX-04)
            recreated = await _in_thread(self._archived_outcome, rdir, ctx.migration.vm)
            if recreated is not None:
                return StepResult(details={"source_running": True, "vm": recreated})
            return StepResult(details={"source_running": True, "note": "nothing to roll back"})
        # the source's project credential signs in before the rollback's first call there (SDD
        # §7.1, §27.7): one that cannot changes nothing
        await self._sign_in(ctx, ProviderRole.source, rollback)
        # before its first call: a cutover resumed after this attempt keeps the volumes again, as
        # it may give delete_on_termination back with Nova's answer lost (SDD §7.3, RV33-01)
        await _in_thread(journal.mark, "rb:attempt")
        if not await _in_thread(definition_path.exists):
            # stopped but nothing else happened yet: just start the source again
            if not journal.done("rb:start_source"):
                await self._start_as_one(ctx, journal, src, server_id)
            await _in_thread(journal.archive, "rolled-back")
            return StepResult(details={"source_running": True})

        dst = await self._conn(
            ctx.destination, self._project(ctx.plan, ProviderRole.destination, rollback)
        )
        definition = await _in_thread(_read_json, definition_path)
        attachments: list[dict[str, Any]] = definition["attachments"]
        signed_in: list[bool] = []

        async def at_destination() -> None:
            """The destination half's sign-in, once, before the rollback's first call there (SDD
            §7.1): a rollback with nothing to undo there starts the source without it."""
            if not signed_in:
                await self._sign_in(ctx, ProviderRole.destination, rollback)
                signed_in.append(True)

        # a create only sent before a crash or a timeout left a server too (SDD §7.3)
        dest_created = journal.get("create_server") or journal.get("sent:create_server")
        if dest_created and not journal.done("rb:delete_destination"):
            dest_server = dest_created["server_id"]

            def delete_destination() -> None:
                server = _existing_server(dst, dest_server)
                if server is not None:
                    dst.compute.delete_server(server, ignore_missing=True)
                    dst.compute.wait_for_delete(server, interval=self.poll_s, wait=self.wait_s)

            await at_destination()
            await self._call(f"delete the server in {ctx.destination.label}", delete_destination)
            await _in_thread(journal.mark, "rb:delete_destination")

        if definition.get("port_creation_mode") == "neutron":
            # step 8's ports through Neutron: Nova keeps them when it deletes their server, and a
            # cutover can fail between them and the server (SDD §7.3 rollback)
            deleted_server = (dest_created or {}).get("server_id")
            for n in definition["networks"]:
                key = f"rb:delete_dst_port:{n['port_id']}"
                if journal.done(key):
                    continue
                journaled_id = journal.get(f"dst_port:{n['port_id']}").get("port_id")

                def delete_ports(n: dict[str, Any] = n, journaled: Any = journaled_id) -> None:
                    ports = []
                    if journaled:
                        port = _existing_port(dst, journaled)
                        ports += [port] if port is not None else []
                    # one a create sent before a crash made: what step 8 would use again - on
                    # the target network, in the credential's project, with the MAC and exactly
                    # the addresses. Another port with the description is not the rollback's:
                    # an earlier cold or warm migration's, or another project's (lab finding #40)
                    target, addresses = self._destination_nic(
                        ctx.plan, ctx.migration.vm.source_id, n
                    )
                    try:
                        network = _destination_network(
                            dst,
                            target,
                            ctx.destination.label,
                            ctx.plan.destination_project is not None,
                        )
                    except PermanentStepError:
                        network = None  # no network of that name: step 8 made no port there
                    if network is not None:
                        seen = {_attr(p, "id") for p in ports}
                        ports += [
                            p
                            for p in self._earlier_ports(dst, n, network, addresses)
                            if _attr(p, "id") not in seen
                        ]
                    for port in ports:
                        bound = _attr(port, "device_id")
                        if not bound or bound == deleted_server:
                            dst.network.delete_port(port, ignore_missing=True)

                await at_destination()
                await self._call(
                    f"delete the port made for {n['port_id']} in {ctx.destination.label}",
                    delete_ports,
                )
                await _in_thread(journal.mark, key)

        def managed_at_rhoso(vid: str) -> str | None:
            """The RHOSO volume a manage created, confirmed or only sent before a crash (§7.3)."""
            if journal.done(f"manage_dst:{vid}"):
                return str(journal.get(f"manage_dst:{vid}")["dest_id"])
            if journal.done(f"sent:manage_dst:{vid}"):
                return str(journal.get(f"sent:manage_dst:{vid}")["volume_id"])
            return None

        for att in reversed(attachments):
            dest_id = managed_at_rhoso(att["volume_id"])
            key = f"rb:unmanage_dst:{att['volume_id']}"
            if dest_id and not journal.done(key):
                await at_destination()
                status = None
                if not journal.done(f"sent:{key}"):
                    # what RHOSO's manage ended in tells which name its object holds (finding #28)
                    status = await self._call(
                        f"read {dest_id} in {ctx.destination.label}",
                        lambda v=dest_id: _attr(dst.block_storage.get_volume(v), "status"),
                    )
                await self._call(
                    f"unmanage {dest_id} in {ctx.destination.label}",
                    lambda v=dest_id, k=key: self._unmanage(dst, v, journal, f"sent:{k}"),
                )
                await _in_thread(journal.mark, key, status=status)

        async def manage_back(att: dict[str, Any], key: str) -> str:
            """Manage a volume's object back at the source (SDD §7.3 rollback). It is named
            ``volume-<rhoso id>`` once RHOSO's manage renamed it, and keeps the name it had at the
            source when that manage ended in ``error`` before the rename (lab finding #28: RHOSO's
            Ceph user could not open a clone). The likelier name goes first - an attempt already
            sent, then the kept one when RHOSO's volume was in ``error`` as the rollback unmanaged
            it, else the renamed one -; a manage that ends in ``error`` renamed nothing, so its
            volume is unmanaged and the other name is managed."""
            vid = att["volume_id"]
            dest_id = managed_at_rhoso(vid)
            kept = f"volume-{vid}"
            names = [kept]
            if dest_id:
                renamed = f"volume-{dest_id}"
                status = journal.get(f"rb:unmanage_dst:{vid}").get("status")
                failed_there = status in ("error", "error_managing")
                names = [kept, renamed] if failed_there else [renamed, kept]
            # a journal of an earlier release: one attempt, by volume-<rhoso id> once sent there
            legacy, legacy_name = f"sent:{key}", f"volume-{dest_id}" if dest_id else kept

            def sent_of(name: str) -> str:
                if name == legacy_name and journal.done(legacy):
                    return legacy
                return f"sent:{key}:{name}"

            names.sort(key=lambda n: not journal.done(sent_of(n)))
            ref = (definition.get("storage") or {}).get(vid)
            for name in names:
                failed = f"rb:manage_src_failed:{vid}:{name}"
                if journal.done(failed):
                    continue
                sent = sent_of(name)
                back = (
                    manage_reference(ref["family"], ref["src_pool"], name)
                    if ref
                    else {"source-name": name}
                )
                try:
                    return await self._call(
                        f"manage {name} back at the source",
                        lambda r=back, s=sent: self._manage(
                            src,
                            att["host"],
                            r,
                            att["name"],
                            att["volume_type"],
                            att["boot"],
                            journal,
                            s,
                        ),
                    )
                except PermanentStepError:
                    if not journal.done(sent):
                        raise  # refused, or never sent: no object's name decided it
                    failed_id = str(journal.get(sent)["volume_id"])
                    dropped = f"sent:rb:unmanage_failed_src:{vid}:{name}"
                    if not journal.done(dropped):
                        status = await self._call(
                            f"read {failed_id} at the source",
                            lambda v=failed_id: _attr(src.block_storage.get_volume(v), "status"),
                        )
                        if status not in ("error", "error_managing"):
                            raise
                    await self._call(
                        f"unmanage {failed_id}, whose manage of {name} failed, at the source",
                        lambda v=failed_id, d=dropped: self._unmanage(src, v, journal, d),
                    )
                    await _in_thread(journal.mark, failed, volume_id=failed_id)
            raise PermanentStepError(
                f"manage {vid} back at the source: Cinder failed to manage its object as "
                f"{' and as '.join(names)}; the object is kept in the pool, unmanaged"
            )

        new_ids: dict[str, str] = {}
        for att in reversed(attachments):
            vid = att["volume_id"]
            if not journal.done(f"unmanage_src:{vid}"):
                if not journal.done(f"sent:unmanage_src:{vid}"):
                    new_ids[vid] = vid  # never unmanaged: still the source's volume
                    continue
                # sent before a crash: let Cinder finish it, then manage back as any other
                await self._call(
                    f"finish the unmanage of {vid} at the source",
                    lambda v=vid: self._unmanage(src, v, journal, f"sent:unmanage_src:{v}"),
                )
                await _in_thread(journal.mark, f"unmanage_src:{vid}")
            key = f"rb:manage_src:{vid}"
            if not journal.done(key):
                new_id = await manage_back(att, key)
                await _in_thread(journal.mark, key, volume_id=new_id)
            new_ids[vid] = journal.get(key)["volume_id"]
            metadata = att.get("image_metadata") or {}
            meta_key = f"rb:meta_src:{vid}"
            if metadata and not journal.done(meta_key):
                await self._call(
                    f"restore the boot properties of {new_ids[vid]} at the source",
                    lambda v=new_ids[vid], m=metadata: self._set_boot_properties(src, v, m),
                )
                await _in_thread(journal.mark, meta_key)

        any_unmanaged = any(journal.done(f"unmanage_src:{a['volume_id']}") for a in attachments)
        source_gone = journal.done("delete_source")
        if not source_gone:
            found = await self._call(
                "read the source server", lambda: _existing_server(src, server_id)
            )
            # step 4's deletion reached it - accepted, or taken with an error or a lost answer:
            # Nova starts no such server, and a deletion it finishes honours the
            # delete_on_termination it finds - recreated as one gone (SDD §7.3 rollback, reviews
            # RV34B-02, RV35B-01)
            source_gone = found is None or _reached_by_deletion(journal, found)
        new_server_id = server_id
        if any_unmanaged or source_gone:
            if not journal.done("delete_source") and not journal.done("rb:delete_stale_source"):

                def delete_stale() -> None:
                    server = _existing_server(src, server_id)
                    if server is not None:
                        src.compute.delete_server(server, ignore_missing=True)
                        src.compute.wait_for_delete(server, interval=self.poll_s, wait=self.wait_s)
                    # the volumes it held, never unmanaged, carry the recreated server: Nova takes
                    # only an available one, as after step 4 (review RV34B-02)
                    self._wait_available(src, [v for k, v in new_ids.items() if k == v])

                await self._call("delete the stale source server", delete_stale)
                await _in_thread(journal.mark, "rb:delete_stale_source")
            if not journal.done("rb:create_source"):

                def delete_failed_build() -> None:
                    sent = journal.get("sent:rb:create_source")
                    server = _existing_server(src, sent["server_id"]) if sent else None
                    if server is None and sent:
                        # gone already: the attempt that deleted it may have died in the wait
                        # below, Cinder still detaching its volumes - waited for, as for a stale
                        # source (SDD §7.3 rollback, review RV36B-04)
                        self._wait_available(src, list(new_ids.values()))
                    if server is None or str(_attr(server, "status", "")).upper() != "ERROR":
                        return
                    # a build Nova failed: deleted, its volumes kept, and created again below
                    # (SDD §7.3 rollback, review RV35B-04) - its journaled ports unbound first:
                    # Nova's deletion takes every port its network cache no longer keeps (RV36B-02)
                    for key in [k for k in journal.data["order"] if k.startswith("rb:port:")]:
                        port = _existing_port(src, journal.get(key)["port_id"])
                        if port is not None and _attr(port, "device_id") == sent["server_id"]:
                            _unbind_port(src, port)
                    src.compute.delete_server(server, ignore_missing=True)
                    src.compute.wait_for_delete(server, interval=self.poll_s, wait=self.wait_s)
                    self._wait_available(src, list(new_ids.values()))

                await self._call(
                    "delete the source server Nova failed to build", delete_failed_build
                )
                networks = await self._call(
                    "recreate the source ports",
                    lambda: self._source_ports(src, definition["networks"], journal),
                )

                async def recreate() -> None:
                    created = await self._call(
                        "recreate the source server",
                        lambda: self._create_server(
                            src,
                            definition,
                            definition["flavor"],
                            networks,
                            self._bdm(attachments, new_ids),
                            journal,
                            "sent:rb:create_source",
                        ),
                    )
                    await _in_thread(journal.mark, "rb:create_source", server_id=created)
                    await ctx.mark_downtime_end()  # it runs: the clock closes (review RV36B-03)

                # the recreate, its journal mark and the clock's close as one: a cancel - the step
                # timeout, a shutdown - waits them out as it does the call (SDD §7.3, RV37A-01)
                await outlive_cancel(recreate())
            else:
                # found journaled, it runs: the clock closes on every attempt, so one whose
                # give-back fails leaves the source counted as running (SDD §5.2, RV36B-03)
                await outlive_cancel(ctx.mark_downtime_end())
            new_server_id = journal.get("rb:create_source")["server_id"]
            # each volume's journaled delete_on_termination, once the recreated server runs: kept
            # while Nova built it (SDD §7.3 rollback, review RV35B-04)
            for att in attachments:
                key = f"rb:created_dot:{att['volume_id']}"
                if att.get("delete_on_termination") is True and not journal.done(key):
                    volume_id = new_ids[att["volume_id"]]
                    await self._call(
                        f"restore delete_on_termination of {volume_id}",
                        lambda v=volume_id, s=new_server_id: self._set_delete_on_termination(
                            src, s, v, True
                        ),
                    )
                    await _in_thread(journal.mark, key)
        else:
            # the server still exists: give back the delete_on_termination step 3 changed
            for att in attachments:
                vid = att["volume_id"]
                key = f"rb:dot:{vid}"
                # given back unless done since its last keep - a cutover resumed after an earlier
                # attempt keeps it again (SDD §7.3 rollback, review RV33-01)
                if (
                    journal.done(f"keep:{vid}")
                    and att.get("delete_on_termination") is True
                    and journal.last(f"keep:{vid}") > journal.last(key)
                ):
                    await self._call(
                        f"restore delete_on_termination of {vid}",
                        lambda v=vid: self._set_delete_on_termination(src, server_id, v, True),
                    )
                    await _in_thread(journal.mark, key)
            for att in attachments:
                key = f"rb:attach:{att['volume_id']}"
                if journal.done(f"detach:{att['volume_id']}") and not journal.done(key):
                    await self._call(
                        f"reattach {att['volume_id']}",
                        lambda a=att: src.compute.create_volume_attachment(
                            server_id, volume_id=a["volume_id"], device=a["device"]
                        ),
                    )
                    await _in_thread(journal.mark, key)
            if not journal.done("rb:start_source"):
                await self._start_as_one(ctx, journal, src, server_id)

        details: dict[str, Any] = {"source_running": True}
        if new_server_id != server_id or any(k != v for k, v in new_ids.items()):
            details["vm"] = _recreated_vm(ctx.migration.vm, new_server_id, new_ids)
        await _in_thread(journal.archive, "rolled-back")
        return StepResult(details=details)

    @staticmethod
    def _archived_outcome(rdir: Path, vm: VMRef) -> dict[str, Any] | None:
        """The VM the newest archived rollback recreated, while the migration still names the
        server that rollback replaced (the one its definition recorded, SDD §7.3); None once the
        migration follows it, or when no rollback recreated one."""
        definition_path = rdir / DEFINITION_FILE
        archives = sorted(rdir.glob("handover-journal.rolled-back-*.json"))
        if not archives or not definition_path.exists():
            return None
        definition = _read_json(definition_path)
        done = _read_json(archives[-1]).get("done") or {}
        created = done.get("rb:create_source")
        if definition.get("server_id") != vm.source_id or not created:
            return None
        new_ids = {
            a["volume_id"]: str(done.get(f"rb:manage_src:{a['volume_id']}", {}).get("volume_id"))
            for a in definition["attachments"]
            if f"rb:manage_src:{a['volume_id']}" in done
        }
        return _recreated_vm(vm, str(created["server_id"]), new_ids)

    async def _move_clock(self, ctx: StepContext, journal: _Journal, server: Any) -> None:
        """Move the clock's start to the shutdown Nova recorded, once a step reads the source
        SHUTOFF after an attempt opened the clock at a stop's request (SDD §5.2, §7.3 step 1; lab
        finding #36): the server's ``updated_at``, kept between that request and now; once per
        such request (``clock_moved``). Nothing moves without a time Nova recorded."""
        pending = journal.get("clock_at_request")
        if (
            not pending
            or journal.last("clock_moved") > journal.last("clock_at_request")
            or server is None
            or not _stopped(server)
            or ctx.move_downtime_start is None
        ):
            return
        requested = journal.get(str(pending.get("stop") or "")).get("at")
        if not requested:
            return
        at = _shutdown_at(server, datetime.fromisoformat(requested), utcnow())
        if at is None:
            return
        await outlive_cancel(ctx.move_downtime_start(at))
        await _in_thread(journal.mark, "clock_moved", to=at.isoformat())

    async def _start_as_one(
        self, ctx: StepContext, journal: _Journal, conn: Any, server_id: str
    ) -> None:
        """Start the source server, close the clock and journal ``rb:start_source`` as one: a cancel
        - the step timeout, a shutdown - that lands during the start waits out the rest with it, so
        a source that runs is never left with its clock open (SDD §5.2, §7.3, review RV37A-01).
        The clock's start first moves to the shutdown the start read, when a stop's request stood
        in for it (§7.3 step 1, lab finding #36)."""

        async def start() -> None:
            read = await self._call("start the source server", lambda: self._start(conn, server_id))
            await self._move_clock(ctx, journal, read)
            await ctx.mark_downtime_end()  # it runs: the clock closes now (review RV36B-03)
            await _in_thread(journal.mark, "rb:start_source")

        await outlive_cancel(start())

    def _start(self, conn: Any, server_id: str) -> Any:
        """Start the source server and wait until it runs; the server as it read before the
        start - SHUTOFF when it was stopped, the shutdown Nova recorded in it (§7.3 step 1)."""
        server = conn.compute.get_server(server_id)
        deadline = time.monotonic() + self.wait_s
        while _powering(server):
            # Nova still powers the guest off - the server reads ACTIVE until it is down - or on
            # - it reads SHUTOFF until it runs (an earlier attempt's start) -, and refuses a start
            # meanwhile. Wait until that ended - SHUTOFF, or ACTIVE again when Nova gave the
            # power-off up, ACTIVE once it booted - then start it unless it runs (RV26-01,
            # RV27-04, RV29-06)
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"Timeout waiting for the stop or start of server {server_id} to end"
                )
            time.sleep(self.poll_s or 0.1)
            server = conn.compute.get_server(server_id)
        # a copy: the wait below may refresh the server it is given in place
        before = SimpleNamespace(
            status=_attr(server, "status"),
            task_state=_attr(server, "task_state"),
            updated_at=_attr(server, "updated_at"),
        )
        if str(_attr(server, "status", "")).upper() != "ACTIVE":
            conn.compute.start_server(server)
        conn.compute.wait_for_server(
            server, status="ACTIVE", interval=self.poll_s, wait=self.wait_s
        )
        return before
