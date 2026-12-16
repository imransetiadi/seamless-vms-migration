import json
from pathlib import Path

import pytest

from seamless_migrate.domain.enums import ProviderKind, Severity, Strategy
from seamless_migrate.domain.models import (
    Estimate,
    Finding,
    GpuDevice,
    HandoverConfig,
    NicOverride,
    VMRef,
)
from seamless_migrate.executors.handover import KEEP_MICROVERSION
from seamless_migrate.planning.gpu import gpu_requests
from seamless_migrate.planning.selector import (
    HANDOVER_COMPUTE_FLOOR,
    RHOSO_MANAGE_REASON,
    eligibility,
    select_strategy,
    tie_set,
)
from tests.credential_support import tenant_project
from tests.factories import make_disk, make_plan, make_vm

OK_CAPS = {"admin": True, "conversion_host": True}


def est(strategy: Strategy, downtime: float, eligible: bool = True, slo: float = 300) -> Estimate:
    return Estimate(
        strategy=strategy,
        eligible=eligible,
        reasons=[] if eligible else ["nope"],
        precopy_s=0,
        passes=0,
        downtime_s=downtime,
        total_s=downtime,
        final_delta_bytes=0,
        meets_slo=downtime <= slo,
    )


def test_storage_handover_needs_the_sources_compute_2_85():
    """SDD §9.2, §21.4, §7.3: the handover updates the source server's delete_on_termination with
    compute 2.85, so a source whose maximum is below it makes storage_handover ineligible - an
    eligibility reason, never a finding, as a blocker would block the VM whatever its strategy.
    The destination never receives that call, so its maximum is not judged (review RV18-07: a
    2.79 source stayed eligible and failed at its cutover's step 0). A maximum the check could not
    read is not judged, and cold and warm keep their eligibility."""
    plan = make_plan(handover=HandoverConfig(enabled=True, backend_map={"ceph-ssd": "h@rbd#pool"}))
    vm = make_vm(disks=[make_disk(volume_type="ceph-ssd")])

    def reasons(source, destination="2.95"):
        src = {**OK_CAPS, "compute_microversion": source}
        dst = {**OK_CAPS, "compute_microversion": destination}
        return eligibility(vm, ProviderKind.openstack, plan, src, dst, [])

    train = reasons("2.79")
    assert train[Strategy.storage_handover] == [
        "the source's compute API 2.79 is below 2.85 (the handover's delete_on_termination "
        "update of the source server)"
    ]
    assert train[Strategy.cold] == [] and train[Strategy.warm] == []
    for compute in ("2.85", "2.96", "", None, "not a version"):
        assert reasons(compute)[Strategy.storage_handover] == [], compute
    # the destination never receives the update: its maximum is not judged
    assert reasons("2.96", destination="2.79")[Strategy.storage_handover] == []
    # the floor is the microversion the handover's step 0 sends (SDD §7.3)
    assert HANDOVER_COMPUTE_FLOOR == KEEP_MICROVERSION


def test_ineligible_strategies_marked():
    vm = make_vm(power_state="error")
    result = eligibility(vm, ProviderKind.openstack, make_plan(), OK_CAPS, OK_CAPS, [])
    assert set(result) == {Strategy.cold, Strategy.warm, Strategy.storage_handover}
    assert any("error" in r for r in result[Strategy.cold])
    assert any("error" in r for r in result[Strategy.warm])
    assert any("not enabled" in r for r in result[Strategy.storage_handover])

    no_conv = eligibility(
        make_vm(), ProviderKind.openstack, make_plan(), {"admin": True}, OK_CAPS, []
    )
    assert any("conversion host" in r for r in no_conv[Strategy.cold])
    assert any("conversion host" in r for r in no_conv[Strategy.warm])

    vmw = eligibility(make_vm(cbt_enabled=True), ProviderKind.vmware, make_plan(), {}, {}, [])
    assert set(vmw) == {Strategy.vmware_cold, Strategy.vmware_warm}
    assert vmw[Strategy.vmware_cold] == [] and vmw[Strategy.vmware_warm] == []
    assert eligibility(make_vm(power_state="error"), ProviderKind.vmware, make_plan(), {}, {}, [])[
        Strategy.vmware_cold
    ]


def test_blocker_findings_make_all_ineligible():
    blocker = Finding(code="VM_VGPU", severity=Severity.blocker, message="vgpu")
    warning = Finding(code="NET_MTU_SHRINK", severity=Severity.warning, message="mtu")
    result = eligibility(
        make_vm(), ProviderKind.openstack, make_plan(), OK_CAPS, OK_CAPS, [blocker, warning]
    )
    assert all(any("VM_VGPU" in r for r in reasons) for reasons in result.values())


def test_multiattach_blocks_warm():
    vm = make_vm(disks=[make_disk(multiattach=True)])
    result = eligibility(vm, ProviderKind.openstack, make_plan(), OK_CAPS, OK_CAPS, [])
    assert result[Strategy.cold] == []
    assert any("multi-attach" in r for r in result[Strategy.warm])


def test_handover_requires_backend_map_and_admin():
    plan = make_plan(handover=HandoverConfig(enabled=True, backend_map={"ceph-ssd": "h@rbd#pool"}))
    vm = make_vm(disks=[make_disk(volume_type="ceph-ssd")])
    assert (
        eligibility(vm, ProviderKind.openstack, plan, OK_CAPS, OK_CAPS, [])[
            Strategy.storage_handover
        ]
        == []
    )

    unmapped = make_vm(disks=[make_disk(), make_disk(id="d2", volume_type="ceph-hdd")])
    reasons = eligibility(unmapped, ProviderKind.openstack, plan, OK_CAPS, OK_CAPS, [])[
        Strategy.storage_handover
    ]
    assert any("ceph-hdd" in r for r in reasons)

    no_admin = eligibility(vm, ProviderKind.openstack, plan, {"admin": False}, OK_CAPS, [])
    assert any("admin" in r for r in no_admin[Strategy.storage_handover])
    no_dst_admin = eligibility(vm, ProviderKind.openstack, plan, OK_CAPS, {}, [])
    assert any("admin" in r for r in no_dst_admin[Strategy.storage_handover])

    image_root = make_vm(disks=[make_disk(kind="image_root", volume_type=None)])
    assert eligibility(image_root, ProviderKind.openstack, plan, OK_CAPS, OK_CAPS, [])[
        Strategy.storage_handover
    ]
    multi = make_vm(disks=[make_disk(multiattach=True)])
    assert eligibility(multi, ProviderKind.openstack, plan, OK_CAPS, OK_CAPS, [])[
        Strategy.storage_handover
    ]
    disabled = make_plan(handover=HandoverConfig(enabled=False, backend_map={"ceph-ssd": "x"}))
    assert eligibility(vm, ProviderKind.openstack, disabled, OK_CAPS, OK_CAPS, [])[
        Strategy.storage_handover
    ]


def test_storage_handover_is_ineligible_into_rhoso():
    """SDD §9.2, §21.4 (lab finding #29): RHOSO 18.0's computes lock every attach by the volume's
    service_uuid, which Cinder's manage never sets, so a handover into it fails at the server's
    block device setup after the source was deleted. The rule follows the destination's kind: a
    community destination stays eligible, a kind not given is not judged, and cold and warm keep
    their eligibility."""
    plan = make_plan(handover=HandoverConfig(enabled=True, backend_map={"ceph-ssd": "h@rbd#pool"}))
    vm = make_vm(disks=[make_disk(volume_type="ceph-ssd")])
    name = "RHOSO prod"

    def reasons(kind):
        return eligibility(
            vm, ProviderKind.openstack, plan, OK_CAPS, OK_CAPS, [], name, destination_kind=kind
        )

    into_rhoso = reasons(ProviderKind.rhoso)
    assert into_rhoso[Strategy.storage_handover] == [RHOSO_MANAGE_REASON.format(destination=name)]
    assert into_rhoso[Strategy.cold] == [] and into_rhoso[Strategy.warm] == []
    assert reasons("rhoso")[Strategy.storage_handover] == into_rhoso[Strategy.storage_handover]
    for kind in (ProviderKind.openstack, "openstack", None):
        assert reasons(kind)[Strategy.storage_handover] == [], kind
    reason = into_rhoso[Strategy.storage_handover][0]
    assert name in reason and "service_uuid" in reason and "#29" in reason
    assert reason.endswith("migrate the VM cold or warm")


def test_a_vm_short_of_the_source_quota_keeps_storage_handover():
    """SDD §9.1, §9.3 (lab finding #34, 2026-12-14): a VM whose own copies do not fit the source
    project's free quota cannot complete a first pass, cold or warm - their reason, naming the
    shortfall -, while a storage handover makes no copies at the source and stays eligible. As a
    blocker finding the shortfall made every strategy ineligible, the handover of a three-volume
    VM in a project with one volume free too."""
    plan = make_plan(handover=HandoverConfig(enabled=True, backend_map={"ceph-ssd": "h@rbd#pool"}))
    vm = make_vm(disks=[make_disk(volume_type="ceph-ssd")])
    short = (
        "Project 'admin' of RHOSP 17.1 lacks the free quota for the copies of web-01: "
        "volumes 3 > 1 free"
    )

    def reasons(source_quota=None):
        return eligibility(
            vm, ProviderKind.openstack, plan, OK_CAPS, OK_CAPS, [], source_quota=source_quota
        )

    assert reasons(short)[Strategy.cold] == [short]
    assert reasons(short)[Strategy.warm] == [short]
    assert reasons(short)[Strategy.storage_handover] == []
    assert all(r == [] for r in reasons().values())


def test_a_floating_ip_address_a_destination_port_holds_keeps_storage_handover():
    """SDD §9.2 (lab finding #48): under auto, a floating IP whose address a port of the
    destination project holds makes os-migrate's destination check refuse the cold and warm
    cutover before the source stops, every attempt - their reason, as preflight's
    floating_ip_refusal words it -, while a storage handover moves no floating IP (§23.1) and stays
    eligible: never a blocker."""
    plan = make_plan(handover=HandoverConfig(enabled=True, backend_map={"ceph-ssd": "h@rbd#pool"}))
    vm = make_vm(disks=[make_disk(volume_type="ceph-ssd")])
    refused = (
        "Floating IPs of web-01 whose address RHOSO 18.0 holds on a port in its project: "
        "10.204.0.108. os-migrate's auto attaches only a detached floating IP of an address, so "
        "its destination check refuses the cold and warm cutover before the source stops until "
        "each is detached or released"
    )

    def reasons(floating_ip_refusal=None):
        return eligibility(
            vm,
            ProviderKind.openstack,
            plan,
            OK_CAPS,
            OK_CAPS,
            [],
            floating_ip_refusal=floating_ip_refusal,
        )

    assert reasons(refused)[Strategy.cold] == [refused]
    assert reasons(refused)[Strategy.warm] == [refused]
    assert reasons(refused)[Strategy.storage_handover] == []
    assert all(r == [] for r in reasons().values())
    # a VMware VM has no floating IP: its strategies take no such reason
    vmware = eligibility(
        make_vm(cbt_enabled=True),
        ProviderKind.vmware,
        plan,
        OK_CAPS,
        OK_CAPS,
        [],
        floating_ip_refusal=refused,
    )
    assert all(r == [] for r in vmware.values())


def test_storage_handover_into_a_project_needs_admin_in_its_credential():
    """SDD §9.2, §27.5, §27.6 (owner decision 8, plan task TC6): a handover into a project manages
    the volumes and creates the server with that project's credential, so for a plan with a
    destination project storage_handover needs admin among the roles of the project's entry of
    the destination's check report - the provider's own admin neither stands in for it nor is
    needed -, and the reason names the provider and the project. Roles not read count as none; the
    source keeps its provider's own admin; a plan without a destination project is as before."""
    name = "OpenStack 2026.2 Hibiscus (DC3)"
    project = tenant_project()
    plan = make_plan(
        handover=HandoverConfig(enabled=True, backend_map={"ceph-ssd": "h@rbd#pool"}),
        destination_project=project,
    )
    vm = make_vm(disks=[make_disk(volume_type="ceph-ssd")])

    def reasons(own_admin, roles, plan=plan, entry=True, src=OK_CAPS):
        checked = {"status": "ok", "project_name": "tenant-c", "roles": roles}
        dst = {
            "admin": own_admin,
            "conversion_host": True,
            "projects": {project: checked} if entry else {},
        }
        return eligibility(vm, ProviderKind.openstack, plan, src, dst, [], name)

    lacking = (
        f"admin rights are required on {name} in the credential of project tenant-c ({project}), "
        "which manages the volumes and creates the server"
    )
    assert reasons(True, ["member", "reader"])[Strategy.storage_handover] == [lacking]
    assert reasons(True, None)[Strategy.storage_handover] == [lacking]
    assert reasons(False, ["admin", "member", "reader"])[Strategy.storage_handover] == []
    # a project the check holds no entry for is named by its id
    assert reasons(True, None, entry=False)[Strategy.storage_handover] == [
        f"admin rights are required on {name} in the credential of project {project}, which "
        "manages the volumes and creates the server"
    ]
    # the source half acts by id with the source provider's own admin, whatever the project
    assert reasons(False, ["admin"], src={"admin": False, "conversion_host": True})[
        Strategy.storage_handover
    ] == ["admin rights are required on the source cloud"]
    # cold and warm keep their eligibility
    judged = reasons(True, ["member"])
    assert judged[Strategy.cold] == [] and judged[Strategy.warm] == []
    # a plan without a destination project: the provider's own admin, as before
    plain = plan.model_copy(update={"destination_project": None})
    assert reasons(True, ["member"], plain)[Strategy.storage_handover] == []
    assert reasons(False, ["admin"], plain)[Strategy.storage_handover] == [
        f"admin rights are required on {name}"
    ]


def test_storage_handover_from_a_project_needs_admin_in_its_credential():
    """SDD §9.2, §7.3, §27.5 (lab finding #38): a handover's rollback restores the source with the
    plan's source credential - Cinder's manage adopts the volumes into its project, Nova creates
    the server there -, so for a plan with a source project storage_handover needs admin among the
    roles of the project's entry of the source's check report as well as the provider's own admin,
    whose credential still acts by id in the cutover; the reason names the project. Roles not read
    count as none; a plan without a source project is as before."""
    project = tenant_project()
    plan = make_plan(
        handover=HandoverConfig(enabled=True, backend_map={"ceph-ssd": "h@rbd#pool"}),
        source_project=project,
    )
    vm = make_vm(disks=[make_disk(volume_type="ceph-ssd")])

    def reasons(own_admin, roles, plan=plan, entry=True):
        checked = {"status": "ok", "project_name": "app-prod", "roles": roles}
        src = {
            "admin": own_admin,
            "conversion_host": True,
            "projects": {project: checked} if entry else {},
        }
        return eligibility(vm, ProviderKind.openstack, plan, src, OK_CAPS, [])

    lacking = (
        f"admin rights are required on the source cloud in the credential of project app-prod "
        f"({project}), which manages the volumes back and recreates the server on rollback"
    )
    assert reasons(True, ["member", "reader"])[Strategy.storage_handover] == [lacking]
    assert reasons(True, None)[Strategy.storage_handover] == [lacking]
    assert reasons(True, ["admin", "member"])[Strategy.storage_handover] == []
    assert reasons(True, None, entry=False)[Strategy.storage_handover] == [
        f"admin rights are required on the source cloud in the credential of project {project}, "
        "which manages the volumes back and recreates the server on rollback"
    ]
    # the cutover's source half still acts by id with the provider's own admin
    assert reasons(False, ["admin"])[Strategy.storage_handover] == [
        "admin rights are required on the source cloud"
    ]
    judged = reasons(True, ["member"])
    assert judged[Strategy.cold] == [] and judged[Strategy.warm] == []
    plain = plan.model_copy(update={"source_project": None})
    assert reasons(True, ["member"], plain)[Strategy.storage_handover] == []


def test_vmware_warm_requires_cbt():
    kind, plan = ProviderKind.vmware, make_plan()
    assert eligibility(make_vm(cbt_enabled=False), kind, plan, {}, {}, [])[Strategy.vmware_warm]
    assert eligibility(make_vm(cbt_enabled=None), kind, plan, {}, {}, [])[Strategy.vmware_warm]
    assert (
        eligibility(make_vm(cbt_enabled=True), kind, plan, {}, {}, [])[Strategy.vmware_warm] == []
    )
    independent = make_vm(cbt_enabled=True, disks=[make_disk(kind="vmdk", independent=True)])
    reasons = eligibility(independent, kind, plan, {}, {}, [])[Strategy.vmware_warm]
    assert any("independent" in r for r in reasons)


PASSTHROUGH = GpuDevice(kind="passthrough", vendor_id="10de", device_id="20b5")
VGPU_4C = GpuDevice(kind="vgpu", profile="grid_a100-4c")
#: the reasons a VMware passthrough VM's strategy is refused for (SDD §9.2, §22.6)
WARM_REASON = (
    "PCI passthrough device(s) {}: vSphere takes no snapshot of a VM with one - power it off, "
    "validate it again and migrate it cold"
)
COLD_REASON = (
    "PCI passthrough device(s) {} on a VM that is not powered off: power it off, validate it again "
    "and migrate it cold"
)


def test_a_vmware_passthrough_vm_is_ineligible_for_vmware_warm():
    """SDD §9.2, §22.6 (plan task G5): vSphere supports no snapshot of a VM with a PCI DirectPath
    I/O device, and the kit reads every copy from one - a passthrough VM is never a vmware_warm
    candidate, powered off or not; the reason says how to migrate it."""
    vm = make_vm(flavor=None, cbt_enabled=True, gpus=[PASSTHROUGH, GpuDevice(kind="passthrough")])
    kind, plan = ProviderKind.vmware, make_plan()
    for state in ("running", "stopped"):
        found = eligibility(vm.model_copy(update={"power_state": state}), kind, plan, {}, {}, [])
        assert found[Strategy.vmware_warm] == [
            WARM_REASON.format("10de:20b5, a device without ids")
        ], state
    # the reason names the passthrough devices alone, never a vGPU beside them; a VM recorded
    # before 0.3.0 by its flavor's alias, the device's label (PR #64 review)
    two = PASSTHROUGH.model_copy(update={"count": 2})
    mixed = make_vm(flavor=None, cbt_enabled=True, gpus=[VGPU_4C, two])
    assert eligibility(mixed, kind, plan, {}, {}, [])[Strategy.vmware_warm] == [
        WARM_REASON.format("10de:20b5 ×2")
    ]
    specs = {"pci_passthrough:alias": "PCI device 0"}
    recorded = make_vm(flavor=None, cbt_enabled=True, flavor_extra_specs=specs)
    assert eligibility(recorded, kind, plan, {}, {}, [])[Strategy.vmware_warm] == [
        WARM_REASON.format("PCI device 0")
    ]


def test_a_running_vmware_passthrough_vm_is_ineligible_for_vmware_cold():
    """SDD §9.2, §22.6 (plan task G5): the kit copies a running guest that is not Windows before it
    powers it off, and a snapshot of a running VM with a DirectPath I/O device is no copy -
    vmware_cold takes it only powered off."""
    kind, plan = ProviderKind.vmware, make_plan()
    for state in ("running", "paused", "unknown"):
        vm = make_vm(flavor=None, power_state=state, gpus=[PASSTHROUGH])
        assert eligibility(vm, kind, plan, {}, {}, [])[Strategy.vmware_cold] == [
            COLD_REASON.format("10de:20b5")
        ], state
    # a VM in error or in a task keeps its state's reason, and the device's follows it
    for state in ("error", "transitioning"):
        vm = make_vm(flavor=None, power_state=state, gpus=[PASSTHROUGH])
        assert eligibility(vm, kind, plan, {}, {}, [])[Strategy.vmware_cold] == [
            f"source VM is in {state} state",
            COLD_REASON.format("10de:20b5"),
        ], state


def test_a_powered_off_vmware_passthrough_vm_is_eligible_for_vmware_cold():
    """SDD §9.2, §22.6 (plan task G5): powered off, a passthrough VM's snapshot holds no device
    state, and vmware_cold takes it."""
    vm = make_vm(flavor=None, power_state="stopped", gpus=[PASSTHROUGH])
    assert eligibility(vm, ProviderKind.vmware, make_plan(), {}, {}, [])[Strategy.vmware_cold] == []


def test_a_vgpu_vm_keeps_every_strategys_rules():
    """SDD §9.2, §22.6 (plan task G5): a vGPU VM's disks move as any VM's do - vmware_cold and
    vmware_warm keep their rules for it, running or not -, and cold, warm and storage_handover keep
    theirs for every OpenStack GPU VM, a PCI alias's included."""
    kind, plan = ProviderKind.vmware, make_plan()
    for state in ("running", "stopped"):
        vgpu = make_vm(flavor=None, power_state=state, cbt_enabled=True, gpus=[VGPU_4C])
        found = eligibility(vgpu, kind, plan, {}, {}, [])
        assert found == {Strategy.vmware_cold: [], Strategy.vmware_warm: []}, state
        # and a VM recorded before 0.3.0, by its flavor's request (PR #64 review)
        specs = {"resources:VGPU": "1"}
        recorded = make_vm(
            flavor=None, power_state=state, cbt_enabled=True, flavor_extra_specs=specs
        )
        found = eligibility(recorded, kind, plan, {}, {}, [])
        assert found == {Strategy.vmware_cold: [], Strategy.vmware_warm: []}, state
    handover = make_plan(handover=HandoverConfig(enabled=True, backend_map={"ceph-ssd": "x"}))
    plain = eligibility(make_vm(), ProviderKind.openstack, handover, OK_CAPS, OK_CAPS, [])
    for specs in ({"resources:VGPU": "1"}, {"pci_passthrough:alias": "a100:1"}):
        gpu = make_vm(flavor_extra_specs=specs, gpus=gpu_requests(specs))
        assert eligibility(gpu, ProviderKind.openstack, handover, OK_CAPS, OK_CAPS, []) == plain, (
            specs
        )


def test_override_ignored_when_ineligible():
    vm = make_vm()
    estimates = [
        est(Strategy.cold, 1200),
        est(Strategy.warm, 400, eligible=False),
        est(Strategy.storage_handover, 280, eligible=False),
    ]
    plan = make_plan(strategy_overrides={vm.source_id: Strategy.warm})
    strategy, reason = select_strategy(vm, estimates, plan)
    assert strategy == Strategy.cold
    assert "override" in reason and "ignored" in reason

    ok_plan = make_plan(strategy_overrides={vm.source_id: Strategy.cold})
    estimates[1] = est(Strategy.warm, 400)
    assert select_strategy(vm, estimates, ok_plan)[0] == Strategy.cold

    default_plan = make_plan(default_strategy=Strategy.warm)
    assert select_strategy(vm, estimates, default_plan) == (
        Strategy.warm,
        "plan default strategy warm",
    )


def test_min_downtime_tie_prefers_simpler():
    vm, plan = make_vm(), make_plan()
    estimates = [est(Strategy.cold, 1000), est(Strategy.warm, 950)]
    assert tie_set(estimates) == [Strategy.cold, Strategy.warm]
    strategy, reason = select_strategy(vm, estimates, plan)
    assert strategy == Strategy.cold and "tie" in reason

    # relative rule: 9 % apart on a long cutover is still a tie
    wide = [est(Strategy.cold, 3000), est(Strategy.warm, 2750)]
    assert tie_set(wide) == [Strategy.cold, Strategy.warm]

    clear = [est(Strategy.cold, 2000), est(Strategy.warm, 400), est(Strategy.storage_handover, 280)]
    assert tie_set(clear) == [Strategy.storage_handover]
    assert select_strategy(vm, clear, plan)[0] == Strategy.storage_handover

    # ineligible estimates never take part
    assert tie_set([est(Strategy.cold, 100, eligible=False), est(Strategy.warm, 900)]) == [
        Strategy.warm
    ]


def test_simplest_meeting_slo():
    vm = make_vm()
    plan = make_plan(selection_policy="simplest_meeting_slo")
    estimates = [
        est(Strategy.cold, 1000),
        est(Strategy.warm, 250),
        est(Strategy.storage_handover, 290),
    ]
    assert select_strategy(vm, estimates, plan)[0] == Strategy.storage_handover
    none_meet = [est(Strategy.cold, 1000), est(Strategy.warm, 700)]
    strategy, reason = select_strategy(vm, none_meet, plan)
    assert strategy == Strategy.warm and "SLO" in reason


def test_no_eligible_strategy_falls_back_to_simplest():
    vm = make_vm()
    estimates = [est(Strategy.cold, 100, eligible=False), est(Strategy.warm, 50, eligible=False)]
    strategy, reason = select_strategy(vm, estimates, make_plan())
    assert strategy == Strategy.cold and "no eligible" in reason


@pytest.mark.parametrize("downtime", [float("inf"), float("nan")], ids=["infinity", "nan"])
def test_a_downtime_that_is_no_number_never_fails_the_selection(downtime):
    """SDD §9.2 (review RV51-22): an infinite downtime ties with none - inf - inf is NaN - so the
    tie set was empty and select_strategy raised IndexError, a 500 for the validation. The
    simplest eligible strategy is taken."""
    estimates = [est(Strategy.warm, downtime), est(Strategy.cold, downtime)]
    strategy, _ = select_strategy(make_vm(), estimates, make_plan())
    assert strategy == Strategy.cold


def _storage(*entries):
    return [
        {"pool": pool, "vendor": None, "protocol": None, "family": fam} for pool, fam in entries
    ]


SRC_NETAPP = {
    "admin": True,
    "storage_backends": _storage(
        ("overcloud@ontap_nfs#192.0.2.5:/cinder_vol", "netapp_nfs"),
        ("overcloud@ontap_nfs#192.0.2.5:/cinder_gold", "netapp_nfs"),
        ("overcloud@lvm#lvm", "other"),
    ),
}
DST_NETAPP = {
    "admin": True,
    "storage_backends": _storage(("hostgroup@ontap_nfs#10.20.0.5:/cinder_vol", "netapp_nfs")),
}


def _netapp_vm(pool):
    return make_vm(
        disks=[
            make_disk(id="v1", volume_type="netapp-nfs", device="/dev/vda", pool=pool),
        ]
    )


NETAPP_PLAN = make_plan(
    handover=HandoverConfig(enabled=True, backend_map={"netapp-nfs": "hostgroup@ontap_nfs"})
)


def test_handover_ineligible_on_unsupported_backend_family():
    vm = _netapp_vm("overcloud@lvm#lvm")
    reasons = eligibility(vm, ProviderKind.openstack, NETAPP_PLAN, SRC_NETAPP, DST_NETAPP)
    assert any(
        "unsupported storage family 'other'" in r for r in reasons[Strategy.storage_handover]
    )
    # cold and warm do not depend on the backend
    assert not any("storage family" in r for r in reasons[Strategy.cold])


def test_handover_ineligible_when_netapp_pool_has_no_destination():
    vm = _netapp_vm("overcloud@ontap_nfs#192.0.2.5:/cinder_gold")
    reasons = eligibility(vm, ProviderKind.openstack, NETAPP_PLAN, SRC_NETAPP, DST_NETAPP)
    [reason] = [r for r in reasons[Strategy.storage_handover] if "v1" in r]
    assert "no pool for the export /cinder_gold" in reason


def test_handover_eligible_on_netapp_nfs_with_matching_export():
    vm = _netapp_vm("overcloud@ontap_nfs#192.0.2.5:/cinder_vol")
    reasons = eligibility(vm, ProviderKind.openstack, NETAPP_PLAN, SRC_NETAPP, DST_NETAPP)
    assert reasons[Strategy.storage_handover] == []
    # a pool the source does not list (stale inventory, no admin at planning) is checked at cutover
    unknown = _netapp_vm("overcloud@elsewhere#x")
    reasons = eligibility(unknown, ProviderKind.openstack, NETAPP_PLAN, SRC_NETAPP, DST_NETAPP)
    assert reasons[Strategy.storage_handover] == []


def test_handover_ineligible_with_encrypted_disk():
    """Cinder refuses to unmanage encrypted volumes (SDD §9.2): handover is ruled out at planning,
    not discovered after the VM was stopped."""
    plan = make_plan(handover=HandoverConfig(enabled=True, backend_map={"ceph-ssd": "h@rbd#pool"}))
    vm = make_vm(disks=[make_disk(id="v1", volume_type="ceph-ssd", encrypted=True)])
    caps = {"admin": True}
    reasons = eligibility(vm, ProviderKind.openstack, plan, caps, caps)
    assert any("encrypted" in r for r in reasons[Strategy.storage_handover])
    assert not any("encrypted" in r for r in reasons[Strategy.cold])


def test_ports_without_exactly_one_fixed_ip_rule_out_the_strategies_that_cannot_keep_them():
    """SDD §9.2: os-migrate recreates each port through Nova with exactly one fixed IP and raises
    for any other count after the source is stopped; the handover keeps one address per port and
    would drop the rest. A dual-stack port is two addresses."""
    from seamless_migrate.domain.models import Nic

    plan = make_plan(handover=HandoverConfig(enabled=True, backend_map={"ceph-ssd": "h@rbd#pool"}))
    disks = [make_disk(id="v1", volume_type="ceph-ssd")]
    dual = make_vm(disks=disks, nics=[Nic(network="app-net", fixed_ips=["10.0.0.5", "fd00::5"])])
    reasons = eligibility(dual, ProviderKind.openstack, plan, OK_CAPS, OK_CAPS)
    for strategy in (Strategy.cold, Strategy.warm, Strategy.storage_handover):
        assert any("app-net (10.0.0.5, fd00::5)" in r for r in reasons[strategy]), (
            strategy,
            reasons[strategy],
        )

    no_ip = make_vm(disks=disks, nics=[Nic(network="l2-net", fixed_ips=[])])
    reasons = eligibility(no_ip, ProviderKind.openstack, plan, OK_CAPS, OK_CAPS)
    assert any("l2-net (no fixed IP)" in r for r in reasons[Strategy.cold])
    assert any("l2-net (no fixed IP)" in r for r in reasons[Strategy.warm])
    assert not any("l2-net" in r for r in reasons[Strategy.storage_handover])

    one = make_vm(disks=disks, nics=[Nic(network="app-net", fixed_ips=["10.0.0.5"])])
    reasons = eligibility(one, ProviderKind.openstack, plan, OK_CAPS, OK_CAPS)
    assert not any("app-net" in r for rs in reasons.values() for r in rs)

    # VMware NICs go through the migration kit, not os-migrate's ports
    vmw = make_vm(
        cbt_enabled=True, nics=[Nic(network="VM Network", fixed_ips=["10.0.0.5", "fd00::5"])]
    )
    assert all(r == [] for r in eligibility(vmw, ProviderKind.vmware, make_plan(), {}, {}).values())


def test_neutron_port_mode_keeps_every_strategy_for_any_number_of_fixed_ips():
    """SDD §9.2: recreated through Neutron, a port keeps every fixed IP, none included - by cold,
    warm (§6.6) and storage handover (§7.3 step 8) - so the port rules apply to "nova" mode only."""
    from seamless_migrate.domain.models import Nic

    plan = make_plan(
        port_creation_mode="neutron",
        handover=HandoverConfig(enabled=True, backend_map={"ceph-ssd": "h@rbd#pool"}),
    )
    disks = [make_disk(id="v1", volume_type="ceph-ssd")]
    dual = make_vm(disks=disks, nics=[Nic(network="app-net", fixed_ips=["10.0.0.5", "fd00::5"])])
    reasons = eligibility(dual, ProviderKind.openstack, plan, OK_CAPS, OK_CAPS)
    assert reasons[Strategy.cold] == [] and reasons[Strategy.warm] == []
    assert reasons[Strategy.storage_handover] == []
    no_ip = make_vm(disks=disks, nics=[Nic(network="l2-net", fixed_ips=[])])
    assert all(
        r == [] for r in eligibility(no_ip, ProviderKind.openstack, plan, OK_CAPS, OK_CAPS).values()
    )


def test_a_nic_override_decides_the_address_count_the_port_rules_see():
    """SDD §9.2: the port rules count the addresses a NIC gets - its override's, else its own: a
    dual-stack NIC given one address keeps cold, warm and handover in nova mode; a one-address NIC
    given two loses them."""
    from seamless_migrate.domain.models import Nic

    disks = [make_disk(id="v1", volume_type="ceph-ssd")]
    handover = HandoverConfig(enabled=True, backend_map={"ceph-ssd": "h@rbd#pool"})
    dual = make_vm(
        source_id="vm-1",
        disks=disks,
        nics=[Nic(network="app-net", mac="fa:16:3e:00:00:01", fixed_ips=["10.0.0.5", "fd00::5"])],
    )
    one = make_plan(
        handover=handover,
        nic_overrides={"vm-1": {"fa:16:3e:00:00:01": {"fixed_ips": ["10.0.0.5"]}}},
    )
    reasons = eligibility(dual, ProviderKind.openstack, one, OK_CAPS, OK_CAPS)
    assert all(r == [] for r in reasons.values()), reasons

    single = make_vm(source_id="vm-1", disks=disks)  # fa:16:3e:00:00:01, 10.0.0.5
    two = make_plan(
        handover=handover,
        nic_overrides={"vm-1": {"fa:16:3e:00:00:01": {"fixed_ips": ["10.0.0.5", "10.0.0.8"]}}},
    )
    reasons = eligibility(single, ProviderKind.openstack, two, OK_CAPS, OK_CAPS)
    for strategy in (Strategy.cold, Strategy.warm, Strategy.storage_handover):
        assert any("10.0.0.5, 10.0.0.8" in r for r in reasons[strategy]), (strategy, reasons)


def test_the_handover_reasons_name_the_destination_provider_one_way():
    """SDD §1 naming, §9.2 (review RV20-05): a reason about the destination cloud names its
    provider - the backend map's, a pool the destination does not list, its admin rights - so one
    storage_handover reasons list never mixes the provider's name with "the destination"."""
    name = "OpenStack 2026.2 Hibiscus (DC3)"
    vm = make_vm(
        disks=[
            make_disk(id="vol-1", volume_type="ceph-ssd", pool="overcloud@ceph#ssd"),
            make_disk(id="vol-2", volume_type="ceph-hdd", pool="overcloud@ceph#hdd"),
            make_disk(id="vol-3", volume_type="ceph-gold", pool="overcloud@ceph#gold"),
        ]
    )
    plan = make_plan(
        handover=HandoverConfig(
            enabled=True,
            backend_map={"ceph-ssd": "hostgroup@ceph#gold", "ceph-gold": "hostgroup@other#p"},
        )
    )
    src_caps = {
        "admin": True,
        "conversion_host": True,
        "storage_backends": [
            {"pool": pool, "family": "rbd"}
            for pool in ("overcloud@ceph#ssd", "overcloud@ceph#hdd", "overcloud@ceph#gold")
        ],
    }
    dst_caps = {
        "admin": False,
        "conversion_host": True,
        "storage_backends": [{"pool": "hostgroup@ceph#silver", "family": "rbd"}],
    }
    reasons = eligibility(vm, "openstack", plan, src_caps, dst_caps, (), name)[
        Strategy.storage_handover
    ]
    assert f"volume type(s) without a backend of {name} in handover.backend_map: ceph-hdd" in (
        reasons
    )
    assert (
        f"vol-1: {name} lists no pool hostgroup@ceph#gold (RBD pools of hostgroup@ceph: "
        "hostgroup@ceph#silver)"
    ) in reasons
    assert (
        f"vol-3: {name} lists no pools for hostgroup@other: the RBD pool cannot be checked"
    ) in reasons
    assert f"admin rights are required on {name}" in reasons
    assert [r for r in reasons if "the destination" in r] == [], reasons


ELIGIBILITY_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "eligibility_cases.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", ELIGIBILITY_CASES["cases"], ids=lambda case: case["why"])
def test_the_shared_eligibility_cases(case):
    """SDD §9.2, §16 (review RV20-08): the API's reasons per strategy, which the dashboard's mock
    words the same way (mockData.test.ts runs these cases too)."""
    plan = make_plan(
        handover=HandoverConfig(**case["plan"]["handover"]),
        port_creation_mode=case["plan"]["port_creation_mode"],
        nic_overrides={
            vm: {mac: NicOverride(**o) for mac, o in nics.items()}
            for vm, nics in case["plan"]["nic_overrides"].items()
        },
    )

    def caps(side):
        return {**side["capabilities"], "conversion_host": side["conversion_host"]}

    findings = [
        Finding(code=f["code"], severity=f["severity"], message="") for f in case["findings"]
    ]
    reasons = eligibility(
        VMRef.model_validate(case["vm"]),
        case["source_kind"],
        plan,
        caps(case["source"]),
        caps(case["destination"]),
        findings,
        case["destination"]["name"],
        holds_volumes=case.get("holds_volumes", False),
        # a VMware VM's destination is RHOSO 18.0's, an OpenStack VM's a community cloud unless
        # the case names its kind (lab finding #29)
        destination_kind=case.get("destination_kind")
        or ("rhoso" if case["source_kind"] == "vmware" else "openstack"),
    )
    assert {str(strategy): r for strategy, r in reasons.items()} == case["expected"]
