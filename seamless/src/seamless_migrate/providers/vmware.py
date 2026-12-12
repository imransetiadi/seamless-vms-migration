"""VMware vSphere source provider on pyVmomi (lazily imported; blocking calls in threads)."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from ..ai.redaction import redact_cut
from ..config import Settings
from ..domain.models import Disk, GpuDevice, Nic, Provider, VMRef
from ..planning.preflight import SourceInventory
from ..security.destinations import DestinationNotAllowed, check_destination
from ..security.secrets import SecretNotFound, resolve
from .base import ProviderError, VMNotFound, missing_dependency
from .openstack import PROVIDER_API_TIMEOUT_S, PROVIDER_CALL_TIMEOUT_S

log = logging.getLogger(__name__)

GIB = 2**30
_POWER = {"poweredOn": "running", "poweredOff": "stopped", "suspended": "paused"}
#: how long a rollback's power-on looks again at a VM still on whose installed VMware Tools no
#: longer run - the last seconds of a guest shutdown, or a guest still starting (SDD §7.2)
TOOLS_STOPPED_LOOK_S = 120
#: how long the provider remembers a guest shutdown a power-on saw, for the rollback's retry
#: that comes after the call's bound ended (SDD §7.2, review RV29-08)
SHUTDOWN_MEMORY_S = 1800
#: vCenter's events of a VM that ran: a power-on, DRS's, a resume from suspend (SDD §7.2,
#: review RV30-03)
POWER_ON_EVENTS = ("VmPoweredOnEvent", "DrsVmPoweredOnEvent", "VmResumedEvent")

Connector = Callable[..., Any]


_PRETTY_NAME = re.compile(r"prettyName='([^']+)'")


def _tools_os_name(guest: Any) -> str | None:
    """The exact release VMware Tools report (``guestDetailedData`` prettyName), if any."""
    detailed = str(getattr(guest, "guestDetailedData", "") or "")
    match = _PRETTY_NAME.search(detailed)
    return match.group(1).strip() or None if match else None


def _tools_installed(guest: Any) -> bool:
    """Whether the guest has VMware Tools installed (``toolsVersionStatus2``); unknown reads as
    not installed."""
    status = str(getattr(guest, "toolsVersionStatus2", "") or "")
    return bool(status) and status != "guestToolsNotInstalled"


def _import_pyvmomi() -> tuple[Any, Any, Any]:
    try:
        from pyVim.connect import Disconnect, SmartConnect
        from pyVmomi import vim
    except ImportError:
        raise missing_dependency("vmware", "pyvmomi") from None
    return SmartConnect, Disconnect, vim


def _bounded(context: ssl.SSLContext) -> ssl.SSLContext:
    """The context, giving every socket it wraps without a timeout the provider API timeout:
    SmartConnect's version probe opens its connection with none and takes no timeout of its own
    (SDD §10, review PV-02)."""
    wrap = context.wrap_socket

    def wrap_socket(sock: socket.socket, *args: Any, **kwargs: Any) -> ssl.SSLSocket:
        if sock.gettimeout() is None:
            sock.settimeout(PROVIDER_API_TIMEOUT_S)
        return wrap(sock, *args, **kwargs)

    context.wrap_socket = wrap_socket  # type: ignore[method-assign]
    return context


def default_connector(
    host: str, port: int, user: str, pwd: str, verify: bool, ca_cert: str | None
) -> Any:
    smart_connect, _, _ = _import_pyvmomi()
    if verify:
        context = ssl.create_default_context(cafile=ca_cert)
    else:
        log.warning("%s: TLS certificate verification is disabled (verify_tls=false)", host)
        # the provider's own unverified context: pyVmomi's (disableSslCertValidation) would
        # replace the bounded one
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    # every request, the version probe included, gives up after the provider API timeout: a
    # vCenter that never answers must not pin the worker thread for ever (SDD §10, review PV-02)
    return smart_connect(
        host=host,
        port=port,
        user=user,
        pwd=pwd,
        sslContext=_bounded(context),
        httpConnectionTimeout=PROVIDER_API_TIMEOUT_S,
    )


def parse_endpoint(endpoint: str) -> tuple[str, int]:
    url = urlparse(endpoint if "://" in endpoint else f"https://{endpoint}")
    if not url.hostname:
        raise ProviderError(f"invalid vCenter endpoint {endpoint!r}")
    return url.hostname, url.port or 443


def _count_snapshots(nodes: Iterable[Any] | None) -> int:
    total = 0
    for node in nodes or []:
        total += 1 + _count_snapshots(getattr(node, "childSnapshotList", None))
    return total


def _disk_usage(vm: Any) -> dict[int, int]:
    """Bytes each virtual disk really occupies on its datastore (``vm.layoutEx``): the sum of
    the extent files behind the disk's chain, which is the used space of a thin disk. Without
    the layout the estimator falls back to its 60 % rule (SDD §4.2)."""
    layout = getattr(vm, "layoutEx", None)
    files = {
        int(getattr(f, "key", -1)): int(getattr(f, "size", 0) or 0)
        for f in (getattr(layout, "file", None) or [])
    }
    out: dict[int, int] = {}
    for disk in getattr(layout, "disk", None) or []:
        keys = [
            int(k)
            for chain in (getattr(disk, "chain", None) or [])
            for k in (getattr(chain, "fileKey", None) or [])
        ]
        if keys:
            out[int(getattr(disk, "key", -1))] = sum(files.get(k, 0) for k in keys)
    return out


def _pci_id(value: Any) -> str | None:
    """A PCI vendor or device id as four lower-case hex digits: a number - vSphere's signed
    16-bit vendorId among them - read modulo 2^16, or hex text (SDD §22.2)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return f"{value % 0x10000:04x}"
    text = str(value).strip().lower().removeprefix("0x")
    return text.zfill(4) if re.fullmatch(r"[0-9a-f]{1,4}", text) else None


def _gpu_device(backing: Any) -> GpuDevice:
    """What a VirtualPCIPassthrough device is, by its backing (SDD §22.2): a VmiopBackingInfo is a
    vGPU with its profile; a DynamicBackingInfo a passthrough device with the ids of its first
    allowed device, a DeviceBackingInfo one with its own; any other a passthrough device without
    ids."""
    profile = getattr(backing, "vgpu", None)
    if profile:
        return GpuDevice(kind="vgpu", profile=str(profile))
    allowed = getattr(backing, "allowedDevice", None) or []
    ids = allowed[0] if allowed else backing
    vendor = _pci_id(getattr(ids, "vendorId", None))
    device = _pci_id(getattr(ids, "deviceId", None))
    if vendor and device:
        return GpuDevice(kind="passthrough", vendor_id=vendor, device_id=device)
    return GpuDevice(kind="passthrough")


def map_vm(
    vm: Any,
    vim: Any,
    portgroups: dict[str, str] | None = None,
    fields: dict[int, str] | None = None,
) -> VMRef:
    """Map a ``vim.VirtualMachine`` (or a duck-typed stub) to :class:`VMRef`."""
    portgroups = portgroups or {}
    fields = fields or {}
    config = vm.config
    source_id = str(getattr(config, "instanceUuid", None) or getattr(vm, "_moId", vm.name))
    devices = list(getattr(config.hardware, "device", []) or [])
    disk_cls = vim.vm.device.VirtualDisk
    nic_cls = vim.vm.device.VirtualEthernetCard

    used_by_key = _disk_usage(vm)
    disks: list[Disk] = []
    for dev in sorted((d for d in devices if isinstance(d, disk_cls)), key=lambda d: d.key):
        size_bytes = getattr(dev, "capacityInBytes", None) or int(dev.capacityInKB) * 1024
        backing = getattr(dev, "backing", None)
        mode = str(getattr(backing, "diskMode", "") or "")
        used = used_by_key.get(int(dev.key))
        disks.append(
            Disk(
                id=str(getattr(backing, "uuid", None) or f"{source_id}:{dev.key}"),
                name=getattr(getattr(dev, "deviceInfo", None), "label", None),
                size_gb=math.ceil(size_bytes / GIB),
                used_gb=None if used is None else round(min(used, size_bytes) / GIB, 3),
                bootable=not disks,
                device=getattr(getattr(dev, "deviceInfo", None), "label", None),
                kind="vmdk",
                independent="independent" in mode,
            )
        )

    guest = getattr(vm, "guest", None)
    guest_ips: dict[str, list[str]] = {}
    for entry in getattr(guest, "net", None) or []:
        mac = str(getattr(entry, "macAddress", "") or "").lower()
        guest_ips[mac] = [str(ip) for ip in (getattr(entry, "ipAddress", None) or [])]

    nics: list[Nic] = []
    for dev in (d for d in devices if isinstance(d, nic_cls)):
        backing = getattr(dev, "backing", None)
        port = getattr(backing, "port", None)
        group_key = getattr(port, "portgroupKey", None)
        network = getattr(backing, "deviceName", None)
        if not network:
            network = portgroups.get(group_key, group_key) if group_key else None
        if not network:
            network = getattr(backing, "opaqueNetworkId", None) or "unknown"
        mac = str(getattr(dev, "macAddress", "") or "")
        # what the migration kit maps the NIC by, as vmware.vmware's guest facts report it: the
        # distributed port group's key, else the device summary (SDD §7.2)
        summary = getattr(getattr(dev, "deviceInfo", None), "summary", None)
        nics.append(
            Nic(
                network=str(network),
                mac=mac or None,
                fixed_ips=guest_ips.get(mac.lower(), []),
                network_key=str(group_key or summary or network),
            )
        )

    # each PCI passthrough device by its backing, identical ones one entry with their count; none
    # is written as a flavor extra spec, as a VMware VM has no flavor (SDD §22.2, plan task G2)
    gpus: dict[tuple[str, str | None, str | None, str | None], GpuDevice] = {}
    pci_cls: Any = getattr(getattr(vim, "vm", None), "device", None)
    pci_cls = getattr(pci_cls, "VirtualPCIPassthrough", None)
    for dev in devices if pci_cls is not None else []:
        if not isinstance(dev, pci_cls):
            continue
        gpu = _gpu_device(getattr(dev, "backing", None))
        key = (gpu.kind, gpu.profile, gpu.vendor_id, gpu.device_id)
        seen = gpus.get(key)
        gpus[key] = seen.model_copy(update={"count": seen.count + 1}) if seen else gpu

    runtime = getattr(vm, "runtime", None)
    host = getattr(getattr(runtime, "host", None), "name", None)
    snapshot = getattr(vm, "snapshot", None)
    tags = {
        fields[cv.key]: str(cv.value)
        for cv in (getattr(vm, "customValue", None) or [])
        if getattr(cv, "key", None) in fields
    }
    return VMRef(
        source_id=source_id,
        name=str(vm.name),
        project=None,
        flavor=None,
        vcpus=int(getattr(config.hardware, "numCPU", 0) or 0),
        ram_mb=int(getattr(config.hardware, "memoryMB", 0) or 0),
        disks=disks,
        nics=nics,
        power_state=_POWER.get(str(getattr(runtime, "powerState", "")), "unknown"),  # type: ignore[arg-type]
        os_type=_tools_os_name(guest) or getattr(config, "guestId", None),
        host=str(host) if host else None,
        tags=tags,
        gpus=list(gpus.values()),
        cbt_enabled=bool(getattr(config, "changeTrackingEnabled", False)),
        snapshot_count=_count_snapshots(getattr(snapshot, "rootSnapshotList", None)),
        tools_ok=str(getattr(guest, "toolsRunningStatus", "")) == "guestToolsRunning",
    )


class VMwareProvider:
    """Source provider for ``vmware`` (vCenter) providers."""

    def __init__(
        self,
        provider: Provider,
        settings: Settings,
        *,
        connector: Connector | None = None,
        vim: Any = None,
    ) -> None:
        self.provider = provider
        self.settings = settings
        self._connector = connector
        self._vim_module = vim
        #: VM instanceUuid -> when a power-on last saw its guest shut down (monotonic seconds)
        self._shutdowns_seen: dict[str, float] = {}

    # -- plumbing ----------------------------------------------------------------------------
    def _vim(self) -> Any:
        return self._vim_module if self._vim_module is not None else _import_pyvmomi()[2]

    def _connect(self) -> Any:
        self._vim()  # fail fast (ProviderError) when pyVmomi is missing
        if not self.provider.credentials_secret:
            raise ProviderError(f"{self.provider.id}: no credentials_secret configured")
        try:
            creds = resolve(self.provider.credentials_secret, self.settings)
        except SecretNotFound as exc:
            raise ProviderError(f"{self.provider.id}: {exc}") from None
        host, port = parse_endpoint(self.provider.endpoint)
        try:  # the control plane connects only where it may (SDD §13.5)
            check_destination(host, self.settings, field="endpoint")
        except DestinationNotAllowed as exc:
            raise ProviderError(f"{self.provider.id}: {exc}") from None
        connector = self._connector or default_connector
        return connector(
            host=host,
            port=port,
            user=creds["username"],
            pwd=creds["password"],
            verify=self.provider.verify_tls,
            ca_cert=self.provider.ca_cert_path,
        )

    def _disconnect(self, si: Any) -> None:
        if self._connector is not None:
            return
        try:
            _import_pyvmomi()[1](si)
        except Exception:  # best effort logout
            pass

    async def _run(self, fn: Callable[[Any, Any], Any]) -> Any:
        def work() -> Any:
            try:
                si = self._connect()
                try:
                    return fn(si.RetrieveContent(), self._vim())
                finally:
                    self._disconnect(si)
            except TimeoutError:
                # a request's own bound, not the call's (SDD §10, review PV-02)
                raise ProviderError(
                    f"{self.provider.id}: vCenter did not answer within "
                    f"{PROVIDER_API_TIMEOUT_S:g} s"
                ) from None

        try:
            return await asyncio.wait_for(asyncio.to_thread(work), PROVIDER_CALL_TIMEOUT_S)
        except ProviderError:
            raise
        except TimeoutError:
            raise ProviderError(
                f"{self.provider.id}: call timed out after {PROVIDER_CALL_TIMEOUT_S:g} s"
            ) from None
        except Exception as exc:
            message = str(getattr(exc, "msg", "") or exc).strip() or type(exc).__name__
            raise ProviderError(f"{self.provider.id}: {redact_cut(message, 500)}") from exc

    @staticmethod
    def _find_by_uuid(content: Any, source_id: str) -> Any:
        """One SOAP call instead of a walk over every VM (``instanceUuid`` lookup)."""
        return VMwareProvider._lookup_by_uuid(content, source_id)[0]

    @staticmethod
    def _lookup_by_uuid(content: Any, source_id: str) -> tuple[Any, bool]:
        """The VM the ``instanceUuid`` index finds, and whether the index answered at all: none
        on a vCenter without one, or a fault (SDD §10)."""
        index = getattr(content, "searchIndex", None)
        find = getattr(index, "FindByUuid", None)
        if not callable(find):
            return None, False
        try:
            return find(None, source_id, True, True), True
        except Exception:
            return None, False

    @staticmethod
    def _objects(content: Any, vim: Any, type_name: str) -> list[Any]:
        cls = getattr(vim, type_name, None)
        if cls is None:
            return []
        view = content.viewManager.CreateContainerView(content.rootFolder, [cls], True)
        try:
            return [obj for obj in view.view if isinstance(obj, cls)]
        finally:
            view.Destroy()

    def _context(self, content: Any, vim: Any) -> tuple[dict[int, str], dict[str, str]]:
        """Custom-field names and DVS portgroup names used while mapping VMs."""
        fields = {
            f.key: f.name
            for f in (getattr(getattr(content, "customFieldsManager", None), "field", None) or [])
        }
        portgroups: dict[str, str] = {}
        dvs = getattr(vim, "dvs", None)
        if dvs is not None and hasattr(dvs, "DistributedVirtualPortgroup"):
            view = content.viewManager.CreateContainerView(
                content.rootFolder, [dvs.DistributedVirtualPortgroup], True
            )
            try:
                portgroups = {pg.key: pg.name for pg in view.view if hasattr(pg, "key")}
            finally:
                view.Destroy()
        return fields, portgroups

    def _vms(self, content: Any, vim: Any) -> list[VMRef]:
        fields, portgroups = self._context(content, vim)
        out = []
        for vm in self._objects(content, vim, "VirtualMachine"):
            config = getattr(vm, "config", None)
            if config is None or getattr(config, "template", False):
                continue
            out.append(map_vm(vm, vim, portgroups, fields))
        return out

    # -- protocol ----------------------------------------------------------------------------
    async def check(self) -> dict[str, Any]:
        def work(content: Any, vim: Any) -> dict[str, Any]:
            vms = self._vms(content, vim)
            about = content.about
            return {
                "api_version": str(getattr(about, "apiVersion", "")),
                "version": str(getattr(about, "version", "")),
                "vm_count": len(vms),
                "cbt_enabled_vms": sum(1 for v in vms if v.cbt_enabled),
                "vms_with_snapshots": sum(1 for v in vms if v.snapshot_count),
                "vms_with_independent_disks": sum(
                    1 for v in vms if any(d.independent for d in v.disks)
                ),
                "vms_without_tools": sum(1 for v in vms if v.tools_ok is False),
            }

        return await self._run(work)

    async def list_vms(self) -> list[VMRef]:
        return await self._run(self._vms)

    async def get_vm(self, source_id: str) -> VMRef:
        unavailable = (
            f"{self.provider.id}: VM {source_id!r} found but its configuration is unavailable"
        )

        def work(content: Any, vim: Any) -> VMRef | None:
            vm, answered = self._lookup_by_uuid(content, source_id)
            if vm is not None:
                if getattr(vm, "config", None) is None:
                    # vCenter has the VM but cannot read its configuration (its files are
                    # unreachable, a datastore outage): it is there, not gone (SDD §10, RV-06)
                    raise ProviderError(unavailable)
                fields, portgroups = self._context(content, vim)
                return map_vm(vm, vim, portgroups, fields)
            # moId-addressed or index-less setups: the walk over every VM decides
            fields, portgroups = self._context(content, vim)
            unreadable = 0
            for candidate in self._objects(content, vim, "VirtualMachine"):
                config = getattr(candidate, "config", None)
                if config is None:
                    if getattr(candidate, "_moId", None) == source_id:
                        raise ProviderError(unavailable)
                    unreadable += 1
                    continue
                if getattr(config, "template", False):
                    continue
                ref = map_vm(candidate, vim, portgroups, fields)
                if ref.source_id == source_id:
                    return ref
            if unreadable and not answered:
                # without the index's answer, a VM vCenter cannot read may be the one sought:
                # "not found" is no answer (SDD §10, review RV3-04)
                raise ProviderError(
                    f"{self.provider.id}: VM {source_id!r} is none of the VMs vCenter can read; "
                    f"{unreadable} VM(s) cannot be read and may be it"
                )
            return None

        found = await self._run(work)
        if found is not None:
            return found
        # vCenter answered (the walk read every VM, or the index said so): no such VM (SDD §10)
        raise VMNotFound(f"{self.provider.id}: VM {source_id!r} not found")

    async def power_on(self, source_id: str) -> None:
        """Power the source VM on again (rollback of VMware strategies)."""
        # the wait ends within the call's bound: past it the call reports a timeout while its
        # thread goes on (SDD §7.2, review RV27-02)
        deadline = time.monotonic() + PROVIDER_CALL_TIMEOUT_S - 5
        ended = threading.Event()
        seen = self._shutdowns_seen.get(source_id)
        # an earlier attempt saw this guest shut down: its Tools stopped is that shutdown's tail
        remembered = seen is not None and time.monotonic() - seen < SHUTDOWN_MEMORY_S

        def work(content: Any, vim: Any) -> None:
            direct = self._find_by_uuid(content, source_id)
            candidates = (
                [direct] if direct is not None else self._objects(content, vim, "VirtualMachine")
            )
            for vm in candidates:
                config = getattr(vm, "config", None)
                uuid = getattr(config, "instanceUuid", None) or getattr(vm, "_moId", None)
                if uuid != source_id:
                    continue
                # a guest still shutting down - the kit's ShutdownGuest, cut off - reads poweredOn
                # until it is down: wait for that, then power it on (SDD §7.2, review RV26-10).
                # Its Tools stop just before vSphere powers it off, so once a shutdown was seen
                # notRunning is its tail; never seen, notRunning with installed Tools may be that
                # tail too, or a guest still starting: looked at again for a while (RV27-01)
                shutting_down = remembered
                look_until = None
                while True:
                    if ended.is_set():  # timed out or cancelled: never act behind its back
                        raise ProviderError(f"{self.provider.id}: the power-on call ended")
                    if str(getattr(vm.runtime, "powerState", "")) != "poweredOn":
                        break
                    guest = getattr(vm, "guest", None)
                    state = str(getattr(guest, "guestState", ""))
                    shutting_down = shutting_down or state == "shuttingDown"
                    if shutting_down:
                        self._shutdowns_seen[source_id] = time.monotonic()
                        if state not in ("shuttingDown", "notRunning"):
                            self._shutdowns_seen.pop(source_id, None)  # it runs again
                            return
                    elif state != "notRunning" or not _tools_installed(guest):
                        return
                    else:
                        if look_until is None:
                            look_until = time.monotonic() + TOOLS_STOPPED_LOOK_S
                        if time.monotonic() > look_until:
                            return
                    if time.monotonic() > deadline:
                        raise ProviderError(
                            f"{self.provider.id}: VM {source_id!r} is still shutting down; "
                            "power it on once it is off"
                        )
                    time.sleep(2)
                if ended.is_set():  # the last read outlived the call: still nothing powered on
                    raise ProviderError(f"{self.provider.id}: the power-on call ended")
                task = vm.PowerOnVM_Task()
                while str(getattr(task.info, "state", "")) not in ("success", "error"):
                    if time.monotonic() > deadline:
                        raise ProviderError(f"{self.provider.id}: power-on timed out")
                    time.sleep(2)
                if str(task.info.state) == "error":
                    raise ProviderError(f"{self.provider.id}: power-on failed: {task.info.error}")
                self._shutdowns_seen.pop(source_id, None)  # powered on: the shutdown is over
                return
            raise ProviderError(f"{self.provider.id}: VM {source_id!r} not found")

        try:
            await self._run(work)
        finally:
            ended.set()

    async def powered_on_since(self, source_id: str, since: datetime) -> bool:
        """Whether vCenter recorded a power-on of the VM since ``since``: its events, as its
        power state cannot tell a VM that ran and was shut down again (SDD §7.2, review
        RV30-03)."""

        def work(content: Any, vim: Any) -> bool:
            direct = self._find_by_uuid(content, source_id)
            candidates = (
                [direct] if direct is not None else self._objects(content, vim, "VirtualMachine")
            )
            for vm in candidates:
                config = getattr(vm, "config", None)
                if (getattr(config, "instanceUuid", None) or getattr(vm, "_moId", None)) != (
                    source_id
                ):
                    continue
                spec = vim.event.EventFilterSpec(
                    entity=vim.event.EventFilterSpec.ByEntity(entity=vm, recursion="self"),
                    time=vim.event.EventFilterSpec.ByTime(beginTime=since),
                    eventTypeId=list(POWER_ON_EVENTS),
                )
                return bool(content.eventManager.QueryEvents(spec))
            raise ProviderError(f"{self.provider.id}: VM {source_id!r} not found")

        return bool(await self._run(work))

    async def disk_keys(self, source_id: str) -> list[int]:
        """The keys of the VM's disks in vCenter's device order - ``config.hardware.device``, as the
        migration kit reads them to choose the disk it converts first (SDD §7.2, §10, reviews
        RV32A-01, RV32A-02)."""

        def work(content: Any, vim: Any) -> list[int]:
            direct = self._find_by_uuid(content, source_id)
            candidates = (
                [direct] if direct is not None else self._objects(content, vim, "VirtualMachine")
            )
            for vm in candidates:
                config = getattr(vm, "config", None)
                if (getattr(config, "instanceUuid", None) or getattr(vm, "_moId", None)) != (
                    source_id
                ):
                    continue
                devices = getattr(getattr(config, "hardware", None), "device", None) or []
                disk_cls = vim.vm.device.VirtualDisk
                return [int(d.key) for d in devices if isinstance(d, disk_cls)]
            raise ProviderError(f"{self.provider.id}: VM {source_id!r} not found")

        return list(await self._run(work))

    async def inventory(self) -> SourceInventory:
        def work(content: Any, vim: Any) -> SourceInventory:
            networks: dict[str, int | None] = {
                str(n.name): None for n in self._objects(content, vim, "Network")
            }
            datacenters = [str(d.name) for d in self._objects(content, vim, "Datacenter")]
            return SourceInventory(networks=networks, projects=datacenters)

        return await self._run(work)

    async def routers(self) -> list[dict[str, Any]]:
        return []  # a VMware source has no pre-staging (SDD §10, §7.2)
