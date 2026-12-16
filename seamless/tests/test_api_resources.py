import asyncio
import inspect
import json
import secrets
import time
from pathlib import Path
from types import SimpleNamespace

import fastapi.routing
import httpx
import pytest
from fastapi.testclient import TestClient

from seamless_migrate.api.app import create_app
from seamless_migrate.domain.enums import (
    Phase,
    PlanStatus,
    ProviderKind,
    Role,
    Strategy,
    SyncPassKind,
)
from seamless_migrate.domain.models import (
    AppProbe,
    Approval,
    CephAccess,
    Estimate,
    Finding,
    ForceCutover,
    Migration,
    PhaseChange,
    Plan,
    ProjectCredential,
    Provider,
    SyncPass,
    utcnow,
)
from seamless_migrate.providers.fake import DEMO_DESTINATION_TENANTS, tenant_named
from seamless_migrate.security.secret_store import project_secret_name
from seamless_migrate.store import AsyncStore, Store
from tests.api_support import DESTINATION, SOURCE, Api, api_settings, write_tokens
from tests.factories import make_plan, make_vm
from tests.orch_support import build_harness, make_settings


@pytest.fixture
def api(tmp_path):
    settings, tokens = api_settings(tmp_path)
    store = Store(f"sqlite:///{tmp_path / 'api.db'}")
    store.create_schema()
    with TestClient(create_app(settings, store)) as client:
        api = Api(client, store, settings, tokens)
        assert api.post("/api/v1/providers", json=SOURCE).status_code == 201
        assert api.post("/api/v1/providers", json=DESTINATION).status_code == 201
        yield api
    store.dispose()


def wait_for(fn, timeout=10.0):
    deadline = time.monotonic() + timeout
    while True:
        value = fn()
        if value:
            return value
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)


def test_provider_crud(api):
    providers = api.get("/api/v1/providers").json()
    assert [p["id"] for p in providers] == ["src-osp", "dst-rhoso"]
    # status fields sent by the client are ignored
    sneaky = {
        **SOURCE,
        "id": "src-two",
        "status": "ok",
        "status_message": "fine",
        "capabilities": {"admin": True},
    }
    created = api.post("/api/v1/providers", json=sneaky)
    assert created.status_code == 201
    assert created.json()["status"] == "unknown" and created.json()["capabilities"] == {}
    assert api.get("/api/v1/providers/src-two").json()["name"] == SOURCE["name"]
    bad_id = api.post("/api/v1/providers", json={**SOURCE, "id": "Bad_ID"})
    assert bad_id.status_code == 422

    checked = api.post("/api/v1/providers/src-osp/check", Role.operator)
    assert checked.status_code == 200
    assert checked.json()["status"] == "ok" and checked.json()["capabilities"]["admin"] is True
    assert checked.json()["last_checked_at"].endswith("Z")
    inventory = api.get("/api/v1/providers/src-osp/inventory").json()
    assert len(inventory) == 24 and {"source_id", "disk_bytes", "used_bytes"} <= set(inventory[0])
    dst_inventory = api.get("/api/v1/providers/dst-rhoso/inventory").json()
    assert set(dst_inventory) == {
        "networks",
        "flavors",
        "volume_types",
        "quotas",
        "projects",
        "keypairs",  # SDD §11
        "subnets",  # SDD §11: where a NIC's addresses must lie
        "network_details",  # SDD §11: what a NIC's network name resolves to
        "roles",  # SDD §10: the token's role names, read live (review RV19-01)
        "gpu_flavors",  # SDD §22.3: the flavors that ask for a GPU, with declared profiles
        "gpu_capacity",  # SDD §22.3: the Placement pools of their vGPU requests
        "floating_ips",  # SDD §10: the project's floating IPs no port holds (plan task N2b)
        "dns",  # SDD §10: Neutron's DNS integration and Designate's zones (plan task N2b)
        "attached_floating_ips",  # SDD §10: the floating IPs a port holds (plan task N6a)
        "floating_ip_quota",  # SDD §10: how many more the project may allocate (plan task N6a)
    }
    assert dst_inventory["dns"] == {"extension": True, "zones": ["internal.example.org."]}

    # a provider used by a non-terminal plan cannot be deleted
    plan = api.post(
        "/api/v1/plans",
        Role.operator,
        json={
            "name": "P",
            "source_provider_id": "src-osp",
            "destination_provider_id": "dst-rhoso",
            "vm_ids": [],
        },
    ).json()
    assert (
        api.client.delete("/api/v1/providers/src-osp", headers=api.h(Role.admin)).status_code == 409
    )
    assert (
        api.client.delete("/api/v1/providers/src-two", headers=api.h(Role.admin)).status_code == 204
    )
    assert api.get("/api/v1/providers/src-two").status_code == 404
    kinds = api.kinds()
    assert kinds.count("provider.created") == 3 and "provider.deleted" in kinds
    assert "provider.checked" in kinds and "plan.created" in kinds
    assert plan["status"] == "draft"


def first_clean_vms(api, n=3):
    inventory = api.get("/api/v1/providers/src-osp/inventory").json()
    names = ["web-01", "web-02", "api-gw-01", "portal-01", "dns-01", "bastion-01"]
    return [vm["source_id"] for vm in inventory if vm["name"] in names][:n]


def test_plan_rejects_duplicate_vm_ids(api):
    """SDD §12: one VM, one migration — a repeated VM id would make two migrations cut it over."""
    vm_ids = first_clean_vms(api, n=2)
    body = {
        "name": "twice",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": [vm_ids[0], vm_ids[1], vm_ids[0]],
    }
    twice = api.post("/api/v1/plans", Role.operator, json=body)
    assert twice.status_code == 422, twice.text
    assert vm_ids[0] in twice.json()["error"]["message"]
    created = api.post("/api/v1/plans", Role.operator, json={**body, "vm_ids": vm_ids})
    assert created.status_code == 201, created.text
    patched = api.client.patch(
        f"/api/v1/plans/{created.json()['id']}",
        headers=api.h(Role.operator),
        json={"vm_ids": [vm_ids[1], vm_ids[1]]},
    )
    assert patched.status_code == 422, patched.text
    assert vm_ids[1] in patched.json()["error"]["message"]


def test_plan_takes_an_empty_vm_ids_and_refuses_a_missing_one(api):
    """SDD §12: vm_ids is required and must not repeat a VM; an empty list is a draft plan to fill
    later. The dashboard's mock follows the same contract."""
    body = {
        "name": "later",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
    }
    empty = api.post("/api/v1/plans", Role.operator, json={**body, "vm_ids": []})
    assert empty.status_code == 201, empty.text
    assert empty.json()["vm_ids"] == [] and empty.json()["status"] == "draft"
    missing = api.post("/api/v1/plans", Role.operator, json=body)
    assert missing.status_code == 422
    error = missing.json()["error"]
    assert error == {"code": "validation_error", "message": "vm_ids: Field required"}


def test_plan_port_creation_mode_round_trips_and_refuses_other_modes(api):
    """SDD §4.2/§12: "nova" unless chosen; "neutron" is kept on create and on edit; any other
    value is a 422 naming the field."""
    body = {
        "name": "ports",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": [],
    }
    created = api.post("/api/v1/plans", Role.operator, json=body)
    assert created.status_code == 201, created.text
    assert created.json()["port_creation_mode"] == "nova"
    patched = api.client.patch(
        f"/api/v1/plans/{created.json()['id']}",
        headers=api.h(Role.operator),
        json={"port_creation_mode": "neutron"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["port_creation_mode"] == "neutron"
    bad = api.post("/api/v1/plans", Role.operator, json={**body, "port_creation_mode": "ovs"})
    assert bad.status_code == 422, bad.text
    assert "port_creation_mode" in bad.json()["error"]["message"]


def test_plan_nic_overrides_round_trip_and_refuse_bad_entries(api):
    """SDD §12: nic_overrides are stored with lower-case MACs; a bad entry is a 422 naming it."""
    body = {
        "name": "nics",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": [],
    }
    created = api.post("/api/v1/plans", Role.operator, json=body)
    assert created.status_code == 201, created.text
    assert created.json()["nic_overrides"] == {}
    patched = api.client.patch(
        f"/api/v1/plans/{created.json()['id']}",
        headers=api.h(Role.operator),
        json={"nic_overrides": {"vm-1": {"FA:16:3E:00:00:01": {"network": "rhoso-dmz"}}}},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["nic_overrides"] == {
        "vm-1": {"fa:16:3e:00:00:01": {"network": "rhoso-dmz", "fixed_ips": None}}
    }
    bad = api.post(
        "/api/v1/plans",
        Role.operator,
        json={**body, "nic_overrides": {"vm-1": {"fa:16:3e:00:00:01": {"fixed_ips": []}}}},
    )
    assert bad.status_code == 422, bad.text
    assert "nic_overrides[vm-1][fa:16:3e:00:00:01]" in bad.json()["error"]["message"]


def test_plan_acknowledged_findings_round_trip_refuse_other_codes_and_are_audited(api):
    """SDD §4.2, §12, §9.3 (plan task N2): acknowledged_findings is empty unless set; a plan
    acknowledges SRC_VM_AUTOSCALED alone - any other code is a 422 naming the entry, on create
    and on edit -; and an acknowledgement is an operator's plan edit, which plan.updated records
    with the field's name and the actor."""
    body = {
        "name": "acks",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": [],
    }
    created = api.post("/api/v1/plans", Role.operator, json=body)
    assert created.status_code == 201, created.text
    assert created.json()["acknowledged_findings"] == {}
    plan_id = created.json()["id"]
    patched = api.client.patch(
        f"/api/v1/plans/{plan_id}",
        headers=api.h(Role.operator),
        json={"acknowledged_findings": {"vm-1": ["SRC_VM_AUTOSCALED"]}},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["acknowledged_findings"] == {"vm-1": ["SRC_VM_AUTOSCALED"]}
    audited = [
        e
        for e in api.get("/api/v1/events").json()
        if e["kind"] == "plan.updated" and e["plan_id"] == plan_id
    ]
    assert [(e["actor"], e["data"]) for e in audited] == [
        ("operator-user", {"fields": ["acknowledged_findings"]})
    ]
    for code in ("SRC_VM_HEAT_STACK", "MAP_NETWORK_MISSING"):
        bad = {"acknowledged_findings": {"vm-1": [code]}}
        refused = api.post("/api/v1/plans", Role.operator, json={**body, **bad})
        assert refused.status_code == 422, refused.text
        assert (
            f"acknowledged_findings[vm-1]: {code} cannot be acknowledged"
            in (refused.json()["error"]["message"])
        )
        edit = api.client.patch(f"/api/v1/plans/{plan_id}", headers=api.h(Role.operator), json=bad)
        assert edit.status_code == 422, edit.text
    assert api.get(f"/api/v1/plans/{plan_id}").json()["acknowledged_findings"] == {
        "vm-1": ["SRC_VM_AUTOSCALED"]
    }


def test_plan_rejects_out_of_range_tcp_port(api):
    """SDD §12: verification settings that would roll back a good cutover or never open the gate
    are a 422 on create and on edit."""
    vm_ids = first_clean_vms(api, n=1)
    base = {
        "name": "bad settings",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    bad = [
        ({"verification": {"tcp_ports": [22, 70000]}}, "70000"),
        ({"verification": {"windows_tcp_ports": [0]}}, "windows_tcp_ports"),
        ({"verification": {"timeout_s": -1}}, "timeout_s"),
    ]
    for extra, needle in bad:
        refused = api.post("/api/v1/plans", Role.operator, json={**base, **extra})
        assert refused.status_code == 422, (extra, refused.text)
        assert needle in refused.json()["error"]["message"]
    window = {"start": "2026-10-10T22:00:00Z", "end": "2026-10-10T20:00:00Z"}
    backwards = api.post("/api/v1/plans", Role.approver, json={**base, "cutover_window": window})
    assert backwards.status_code == 422 and "cutover_window" in backwards.json()["error"]["message"]
    created = api.post("/api/v1/plans", Role.operator, json=base)
    assert created.status_code == 201, created.text
    patched = api.client.patch(
        f"/api/v1/plans/{created.json()['id']}",
        headers=api.h(Role.operator),
        json={"verification": {"tcp_ports": [65536]}},
    )
    assert patched.status_code == 422 and "65536" in patched.json()["error"]["message"]


def test_plan_takes_application_probes_and_refuses_bad_ones(api):
    """SDD §7.5, §12 (ADV-18): application probes for every VM and per VM, checked like ports."""
    vm_ids = first_clean_vms(api, n=1)
    base = {
        "name": "probes",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    bad = [
        ({"verification": {"app_probes": [{"kind": "tcp", "port": 70000}]}}, "70000"),
        ({"verification": {"app_probes": [{"kind": "http", "port": 80, "path": "x"}]}}, "path"),
        (
            {
                "probe_overrides": {
                    vm_ids[0]: [{"kind": "https", "port": 443, "expect_status": 700}]
                }
            },
            "expect_status",
        ),
        ({"verification": {"app_probes": [{"kind": "ftp", "port": 21}]}}, "kind"),
    ]
    for extra, needle in bad:
        refused = api.post("/api/v1/plans", Role.operator, json={**base, **extra})
        assert refused.status_code == 422, (extra, refused.text)
        assert needle in refused.json()["error"]["message"]
    probes = {
        "verification": {"app_probes": [{"kind": "http", "port": 80}]},
        "probe_overrides": {vm_ids[0]: [{"kind": "tcp", "port": 5432}]},
    }
    created = api.post("/api/v1/plans", Role.operator, json={**base, **probes})
    assert created.status_code == 201, created.text
    plan = created.json()
    assert plan["verification"]["app_probes"] == [
        {"kind": "http", "port": 80, "path": "/", "expect_status": None}
    ]
    assert plan["probe_overrides"] == {
        vm_ids[0]: [{"kind": "tcp", "port": 5432, "path": "/", "expect_status": None}]
    }
    patched = api.client.patch(
        f"/api/v1/plans/{plan['id']}",
        headers=api.h(Role.operator),
        json={"probe_overrides": {vm_ids[0]: []}},
    )
    assert patched.status_code == 200 and patched.json()["probe_overrides"] == {vm_ids[0]: []}


def test_a_migration_reports_its_verification_and_suggested_probes(api):
    """SDD §4.2 (ADV-18): Migration.verification (null before one) and suggested_probes."""
    vm_ids = first_clean_vms(api, n=1)
    created = api.post(
        "/api/v1/plans",
        Role.operator,
        json={
            "name": "suggest",
            "source_provider_id": "src-osp",
            "destination_provider_id": "dst-rhoso",
            "vm_ids": vm_ids,
        },
    )
    assert created.status_code == 201, created.text
    assert (
        api.post(f"/api/v1/plans/{created.json()['id']}/validate", Role.operator).status_code == 200
    )
    [m] = api.get(f"/api/v1/migrations?plan_id={created.json()['id']}", Role.viewer).json()
    assert m["verification"] is None
    assert isinstance(m["suggested_probes"], list)


def test_plans_carry_their_derived_status_and_finalize_reminder(api):
    """SDD §4.2, §8.1 (ADV-19): every plan route returns derived_status; the reminder is ≥ 1 h."""
    vm_ids = first_clean_vms(api, n=1)
    base = {
        "name": "status",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    refused = api.post("/api/v1/plans", Role.operator, json={**base, "finalize_warning_h": 0})
    assert refused.status_code == 422 and "finalize_warning_h" in refused.json()["error"]["message"]
    created = api.post("/api/v1/plans", Role.operator, json=base)
    assert created.status_code == 201, created.text
    plan = created.json()
    assert (plan["derived_status"], plan["finalize_warning_h"]) == ("draft", 72)
    assert api.get(f"/api/v1/plans/{plan['id']}", Role.viewer).json()["derived_status"] == "draft"
    listed = {p["id"]: p for p in api.get("/api/v1/plans", Role.viewer).json()}
    assert listed[plan["id"]]["derived_status"] == "draft"
    assert api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator).status_code == 200
    assert (
        api.get(f"/api/v1/plans/{plan['id']}", Role.viewer).json()["derived_status"] == "validated"
    )
    # the stored lifecycle says validated; its migration completed: the plan reads completed
    [m] = [x for x in api.store.list("migration", Migration) if x.plan_id == plan["id"]]
    api.store.put("migration", m.model_copy(update={"phase": Phase.completed}))
    got = api.get(f"/api/v1/plans/{plan['id']}", Role.viewer).json()
    assert (got["status"], got["derived_status"]) == ("validated", "completed")
    # derived_status is the API's: a client cannot set it
    patched = api.client.patch(
        f"/api/v1/plans/{plan['id']}",
        headers=api.h(Role.operator),
        json={"derived_status": "finalized"},
    )
    assert patched.status_code == 422


def test_the_migration_list_is_validated_once_and_sent_as_before(api, monkeypatch):
    """SDD §12: GET /migrations sends what the store validated, without FastAPI dumping it,
    validating it again and serializing it (185 ms CPU for 1,000 migrations)."""
    vm_ids = first_clean_vms(api, n=2)
    created = api.post(
        "/api/v1/plans",
        Role.operator,
        json={
            "name": "list",
            "source_provider_id": "src-osp",
            "destination_provider_id": "dst-rhoso",
            "vm_ids": vm_ids,
        },
    )
    plan_id = created.json()["id"]
    assert api.post(f"/api/v1/plans/{plan_id}/validate", Role.operator).status_code == 200
    expected = [m.model_dump(mode="json") for m in api.store.list("migration", Migration)]
    expected_plan = [m for m in expected if m["plan_id"] == plan_id]

    validated_again = []
    real_serialize = fastapi.routing.serialize_response

    async def counting_serialize(*args, **kwargs):
        validated_again.append(kwargs.get("field"))
        return await real_serialize(*args, **kwargs)

    monkeypatch.setattr(fastapi.routing, "serialize_response", counting_serialize)
    listed = api.get(f"/api/v1/migrations?plan_id={plan_id}", Role.viewer)
    everything = api.get("/api/v1/migrations", Role.viewer)
    assert listed.headers["content-type"] == "application/json"
    assert (listed.json(), everything.json()) == (expected_plan, expected)
    assert validated_again == []


def test_plan_routes_derive_the_status_without_loading_migrations(api, monkeypatch):
    """SDD §8.1, §11: GET /plans and /plans/{id} count the phases from the migrations the API
    keeps between reads, never a list of every migration."""
    vm_ids = first_clean_vms(api, n=1)
    created = api.post(
        "/api/v1/plans",
        Role.operator,
        json={
            "name": "phases",
            "source_provider_id": "src-osp",
            "destination_provider_id": "dst-rhoso",
            "vm_ids": vm_ids,
        },
    )
    plan_id = created.json()["id"]
    assert api.post(f"/api/v1/plans/{plan_id}/validate", Role.operator).status_code == 200
    [m] = [x for x in api.store.list("migration", Migration) if x.plan_id == plan_id]
    api.store.put("migration", m.model_copy(update={"phase": Phase.completed}))

    # what the plan routes list (the orchestrator's tick, in the same app, lists migrations too)
    listed_kinds: list[str] = []
    real_list = AsyncStore.list

    async def counting_list(self, kind, *args, **kwargs):
        if any(f.filename.endswith("routes_plans.py") for f in inspect.stack(0)):
            listed_kinds.append(kind)
        return await real_list(self, kind, *args, **kwargs)

    monkeypatch.setattr(AsyncStore, "list", counting_list)
    one = api.get(f"/api/v1/plans/{plan_id}", Role.viewer).json()
    many = {p["id"]: p for p in api.get("/api/v1/plans", Role.viewer).json()}
    assert one["derived_status"] == many[plan_id]["derived_status"] == "completed"
    assert "migration" not in listed_kinds


def test_plans_carry_their_migration_counts_by_phase(api):
    """SDD §4, §8.1, §11 (PF-02): every plan route returns how many of the plan's migrations are
    in each phase, from the query that derives its status: {} before the first validation; a
    client cannot set it."""
    vm_ids = first_clean_vms(api, n=3)
    spec = {"source_provider_id": "src-osp", "destination_provider_id": "dst-rhoso"}
    created = api.post(
        "/api/v1/plans", Role.operator, json={**spec, "name": "counts", "vm_ids": vm_ids[:2]}
    )
    plan = created.json()
    assert plan["migration_counts"] == {}
    # a plan never validated has no migration: its own counts, never another plan's
    other = api.post(
        "/api/v1/plans", Role.operator, json={**spec, "name": "draft", "vm_ids": vm_ids[2:]}
    ).json()
    assert api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator).status_code == 200
    first, second = [x for x in api.store.list("migration", Migration) if x.plan_id == plan["id"]]
    api.store.put("migration", first.model_copy(update={"phase": Phase.completed}))
    api.store.put("migration", second.model_copy(update={"phase": Phase.finalized}))
    one = api.get(f"/api/v1/plans/{plan['id']}", Role.viewer).json()
    many = {p["id"]: p for p in api.get("/api/v1/plans", Role.viewer).json()}
    assert one["migration_counts"] == many[plan["id"]]["migration_counts"]
    assert one["migration_counts"] == {"completed": 1, "finalized": 1}
    assert many[other["id"]]["migration_counts"] == {}
    # the API's: a client cannot set it
    patched = api.client.patch(
        f"/api/v1/plans/{plan['id']}",
        headers=api.h(Role.operator),
        json={"migration_counts": {"completed": 9}},
    )
    assert patched.status_code == 422


def test_a_repeated_plan_list_counts_the_kept_migrations_and_loads_none(api, monkeypatch):
    """SDD §8.1, §11 (QASuite PERF-CP-01): the plan routes count each plan's migrations by phase
    from the migrations the API keeps between reads, as GET /stats reads them - never an
    aggregate over the stored migrations per read (on PostgreSQL at 1,000 migrations it cost
    ≈ 54 ms of database time per GET /plans) - so a repeated read loads no migration, and a
    write shows at the next read."""

    async def idle() -> None:
        return None

    # no tick and no source watch: the store changes only where this test writes it
    orchestrator = api.client.app.state.services.orchestrator
    monkeypatch.setattr(orchestrator, "tick", idle)
    monkeypatch.setattr(orchestrator, "_watch_sources_once", idle)
    vm_ids = first_clean_vms(api, n=3)
    spec = {"source_provider_id": "src-osp", "destination_provider_id": "dst-rhoso"}
    plan = api.post(
        "/api/v1/plans", Role.operator, json={**spec, "name": "kept", "vm_ids": vm_ids[:2]}
    ).json()
    draft = api.post(
        "/api/v1/plans", Role.operator, json={**spec, "name": "draft", "vm_ids": vm_ids[2:]}
    ).json()
    assert api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator).status_code == 200
    first, second = [m for m in api.store.list("migration", Migration) if m.plan_id == plan["id"]]
    api.store.put("migration", first.model_copy(update={"phase": Phase.completed}))
    store_get_many, store_phases = api.store.get_many, api.store.plan_phases
    loaded: list[str] = []
    aggregated: list[list[str]] = []

    def get_many(kind, ids, model_cls):
        if kind == "migration":
            loaded.extend(ids)
        return store_get_many(kind, ids, model_cls)

    def plan_phases(plan_ids):
        aggregated.append(list(plan_ids))
        return store_phases(plan_ids)

    monkeypatch.setattr(api.store, "get_many", get_many)
    monkeypatch.setattr(api.store, "plan_phases", plan_phases)

    def read() -> dict:
        many = {p["id"]: p for p in api.get("/api/v1/plans", Role.viewer).json()}
        one = api.get(f"/api/v1/plans/{plan['id']}", Role.viewer).json()
        assert one["migration_counts"] == many[plan["id"]]["migration_counts"]
        assert one["derived_status"] == many[plan["id"]]["derived_status"]
        # the store's own count is the oracle; a draft has no migration
        assert one["migration_counts"] == store_phases([plan["id"]])[plan["id"]]
        assert many[draft["id"]]["migration_counts"] == {}
        return one

    read()
    assert aggregated == []
    loaded.clear()
    read()  # nothing changed: no migration loaded again
    assert (loaded, aggregated) == ([], [])
    api.store.put("migration", second.model_copy(update={"phase": Phase.completed}))
    got = read()
    assert got["migration_counts"] == {"completed": 2}
    assert got["derived_status"] == "completed"
    assert (loaded, aggregated) == ([second.id], [])


def test_plan_finalize_route_needs_an_approver_and_the_scope_named(api):
    """SDD §8.1, §12: POST /plans/{id}/finalize — 403 below approver, 400 for a wrong name,
    404 for an unknown wave, 409 when nothing in scope is completed."""
    vm_ids = first_clean_vms(api, n=1)
    created = api.post(
        "/api/v1/plans",
        Role.operator,
        json={
            "name": "to finalize",
            "source_provider_id": "src-osp",
            "destination_provider_id": "dst-rhoso",
            "vm_ids": vm_ids,
        },
    )
    plan_id = created.json()["id"]
    url = f"/api/v1/plans/{plan_id}/finalize"
    assert api.post(url, Role.operator, json={"confirm": "to finalize"}).status_code == 403
    assert api.post(url, Role.approver, json={"confirm": "wrong"}).status_code == 400
    assert (
        api.post(url, Role.approver, json={"confirm": "Pilot", "wave_id": "wave-9"}).status_code
        == 404
    )
    # any id that is no wave of the plan is an unknown wave, however long; only the API's
    # general free-text bound (2000) is a validation error (SDD §12)
    long_id = {"confirm": "Pilot", "wave_id": "w" * 200}
    assert api.post(url, Role.approver, json=long_id).status_code == 404
    huge_id = {"confirm": "Pilot", "wave_id": "w" * 2001}
    assert api.post(url, Role.approver, json=huge_id).status_code == 422
    nothing = api.post(url, Role.approver, json={"confirm": "to finalize"})
    assert (
        nothing.status_code == 409
        and "no completed migration" in nothing.json()["error"]["message"]
    )


def test_the_demo_power_route_sets_a_fake_source_vms_power_and_exists_only_in_demo_mode(
    api, tmp_path
):
    """SDD §8.1, §12: POST /demo/vms/{source_id}/power — operator, demo mode only."""
    [vm] = api.get("/api/v1/providers/src-osp/inventory", Role.viewer).json()[:1]
    url = f"/api/v1/demo/vms/{vm['source_id']}/power"
    assert api.post(url, Role.viewer, json={"state": "on"}).status_code == 403
    off = api.post(url, Role.operator, json={"state": "off"})
    assert off.status_code == 200 and off.json()["power_state"] == "stopped"
    inventory = {
        v["source_id"]: v
        for v in api.get("/api/v1/providers/src-osp/inventory", Role.viewer).json()
    }
    assert inventory[vm["source_id"]]["power_state"] == "stopped"
    assert api.post(url, Role.operator, json={"state": "on"}).json()["power_state"] == "running"
    assert api.post(url, Role.operator, json={"state": "sideways"}).status_code == 422
    assert (
        api.post("/api/v1/demo/vms/os-nope/power", Role.operator, json={"state": "on"}).status_code
        == 404
    )

    settings, tokens = api_settings(tmp_path / "real", demo=False)
    store = Store(f"sqlite:///{tmp_path / 'real.db'}")
    store.create_schema()
    with TestClient(create_app(settings, store)) as client:
        real = Api(client, store, settings, tokens)
        refused = real.post(url, Role.operator, json={"state": "on"})
        assert refused.status_code == 404
        assert refused.json()["error"]["message"] == "no such route outside demo mode"
    store.dispose()


def test_patch_plan_conflicts_while_a_migration_is_in_flight(api):
    """SDD §12: a pre-copied migration waiting for its cutover (here after pause and re-validation)
    would cut over to a changed destination or mappings — PATCH and auto-waves answer 409, naming
    the VM; once nothing is in flight the plan can be edited again."""
    vm_ids = first_clean_vms(api, n=2)
    body = {
        "name": "in flight",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    assert api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator).status_code == 200
    migrations = api.store.list("migration", Migration, plan_id=plan["id"])
    waiting = migrations[0]
    waiting.phase = Phase.awaiting_cutover
    api.store.put("migration", waiting)
    patch = {"description": "move to another cloud"}
    refused = api.client.patch(
        f"/api/v1/plans/{plan['id']}", headers=api.h(Role.operator), json=patch
    )
    assert refused.status_code == 409, refused.text
    assert waiting.vm.name in refused.json()["error"]["message"]
    waves = api.post(
        f"/api/v1/plans/{plan['id']}/waves/auto", Role.operator, json={"max_wave_size": 5}
    )
    assert waves.status_code == 409 and waiting.vm.name in waves.json()["error"]["message"]
    # a failed migration whose source runs stays editable: fix the cause, then retry
    waiting.phase = Phase.failed
    api.store.put("migration", waiting)
    allowed = api.client.patch(
        f"/api/v1/plans/{plan['id']}", headers=api.h(Role.operator), json=patch
    )
    assert allowed.status_code == 200, allowed.text


def test_a_provider_is_created_and_patched_with_its_declared_release(api):
    """SDD §4.2, §12: POST /providers and PATCH /providers/{id} take the series a community
    destination's operator declares; a malformed one, or one on a vmware provider, is 422 and
    stores nothing."""
    community = {
        **DESTINATION,
        "id": "dst-hibiscus",
        "name": "Community 2026.2",
        "kind": "openstack",
        "distribution": "kolla",
        "release": "2026.2",
    }
    created = api.post("/api/v1/providers", json=community)
    assert created.status_code == 201, created.text
    assert created.json()["release"] == "2026.2"

    def patch(body):
        return api.client.patch(
            "/api/v1/providers/dst-hibiscus", headers=api.h(Role.admin), json=body
        )

    patched = patch({"release": "2026.1"})
    assert patched.status_code == 200, patched.text
    assert api.get("/api/v1/providers/dst-hibiscus").json()["release"] == "2026.1"
    assert patch({"release": "Hibiscus"}).status_code == 422
    assert api.get("/api/v1/providers/dst-hibiscus").json()["release"] == "2026.1"
    cleared = patch({"release": None})
    assert cleared.status_code == 200 and cleared.json()["release"] is None
    assert api.get("/api/v1/providers").json()[0]["release"] is None  # every provider shows it

    vmware = {
        "id": "vc-01",
        "name": "vCenter",
        "kind": "vmware",
        "role": "source",
        "endpoint": "https://vcenter.example",
        "release": "2026.2",
    }
    refused = api.post("/api/v1/providers", json=vmware)
    assert refused.status_code == 422 and "release" in refused.text
    assert api.get("/api/v1/providers/vc-01").status_code == 404


def test_a_provider_declares_its_policy_profile(api):
    """SDD §4.2, §12: POST /providers and PATCH /providers/{id} take the declared policy profile;
    another value, or one on a vmware provider, is 422 and stores nothing."""
    community = {
        **DESTINATION,
        "id": "dst-flamingo",
        "kind": "openstack",
        "distribution": "openstack_community",
        "policy_profile": "legacy",
    }
    created = api.post("/api/v1/providers", json=community)
    assert created.status_code == 201, created.text
    assert created.json()["policy_profile"] == "legacy"

    def patch(body):
        return api.client.patch(
            "/api/v1/providers/dst-flamingo", headers=api.h(Role.admin), json=body
        )

    assert patch({"policy_profile": "secure_rbac"}).status_code == 200
    assert patch({"policy_profile": "unknown"}).status_code == 422  # reported, never declared
    assert api.get("/api/v1/providers/dst-flamingo").json()["policy_profile"] == "secure_rbac"
    assert patch({"policy_profile": None}).json()["policy_profile"] is None
    vmware = {
        "id": "vc-02",
        "name": "vCenter",
        "kind": "vmware",
        "role": "source",
        "endpoint": "https://vcenter.example",
        "policy_profile": "legacy",
    }
    assert api.post("/api/v1/providers", json=vmware).status_code == 422


def test_a_provider_is_created_and_patched_with_gpu_profiles(api):
    """SDD §4.2, §12, §22.3 (plan task G1): POST /providers and PATCH /providers/{id} take the vGPU
    profiles an operator declares for an OpenStack or RHOSO provider's GPU flavors; a profile out of
    bounds, or any on a vmware provider, is 422 and stores nothing; {} clears them."""
    gpu = {**DESTINATION, "id": "dst-gpu", "name": "RHOSO 18.0 (GPU)"}
    created = api.post("/api/v1/providers", json={**gpu, "gpu_profiles": {"g1.a100-4c": "A100-4C"}})
    assert created.status_code == 201, created.text
    assert created.json()["gpu_profiles"] == {"g1.a100-4c": "A100-4C"}

    def patch(body):
        return api.client.patch("/api/v1/providers/dst-gpu", headers=api.h(Role.admin), json=body)

    both = {"g1.a100-4c": "A100-4C", "g1.a100-3-20c": "A100-3-20C"}
    patched = patch({"gpu_profiles": both})
    assert patched.status_code == 200, patched.text
    assert api.get("/api/v1/providers/dst-gpu").json()["gpu_profiles"] == both
    too_long = patch({"gpu_profiles": {"g1.a100-4c": "p" * 65}})
    assert too_long.status_code == 422 and "gpu_profiles" in too_long.text
    assert api.get("/api/v1/providers/dst-gpu").json()["gpu_profiles"] == both
    assert patch({"gpu_profiles": {}}).json()["gpu_profiles"] == {}
    # every provider shows them, the source's none
    assert {p["id"]: p["gpu_profiles"] for p in api.get("/api/v1/providers").json()}[
        "src-osp"
    ] == {}

    vmware = {
        "id": "vc-01",
        "name": "vCenter",
        "kind": "vmware",
        "role": "source",
        "endpoint": "https://vcenter.example",
        "gpu_profiles": {"g1.a100-4c": "A100-4C"},
    }
    refused = api.post("/api/v1/providers", json=vmware)
    assert refused.status_code == 422 and "gpu_profiles" in refused.text
    assert api.get("/api/v1/providers/vc-01").status_code == 404


def test_a_provider_declares_that_its_cloud_announces_tenant_networks(api):
    """SDD §4.2, §12, §23.6 (plan task N2b): POST /providers and PATCH /providers/{id} take
    announces_tenant_networks for an OpenStack or RHOSO provider - false unless declared -; a
    vmware provider is refused it (422) and keeps none."""
    bgp = {**DESTINATION, "id": "dst-bgp", "name": "RHOSO 18.0 (BGP)"}
    created = api.post("/api/v1/providers", json={**bgp, "announces_tenant_networks": True})
    assert created.status_code == 201, created.text
    assert created.json()["announces_tenant_networks"] is True

    def patch(provider_id, body):
        return api.client.patch(
            f"/api/v1/providers/{provider_id}", headers=api.h(Role.admin), json=body
        )

    patched = patch("dst-bgp", {"announces_tenant_networks": False})
    assert patched.status_code == 200, patched.text
    assert api.get("/api/v1/providers/dst-bgp").json()["announces_tenant_networks"] is False
    assert {p["id"]: p["announces_tenant_networks"] for p in api.get("/api/v1/providers").json()}[
        "src-osp"
    ] is False

    vmware = {
        "id": "vc-03",
        "name": "vCenter",
        "kind": "vmware",
        "role": "source",
        "endpoint": "https://vcenter.example",
    }
    refused = api.post("/api/v1/providers", json={**vmware, "announces_tenant_networks": True})
    assert refused.status_code == 422 and "announces_tenant_networks" in refused.text
    assert api.post("/api/v1/providers", json=vmware).status_code == 201
    refused = patch("vc-03", {"announces_tenant_networks": True})
    assert refused.status_code == 422 and "announces_tenant_networks" in refused.text
    assert api.get("/api/v1/providers/vc-03").json()["announces_tenant_networks"] is False


#: what the API answers for a value that is no Keystone project's id (SDD §4.2, §12)
PROJECT_ID_RULE = "a Keystone project's id, 1-64 letters, digits, '-' or '_'"


def _keystone_project(cloud, name):
    """A made-up tenant project ``name`` and an application credential of it, `member` and
    `reader`, as the in-process cloud's Keystone holds it (plan task TC4): its project's, its own
    and its user's ids and its secret generated in the test."""
    tenant = SimpleNamespace(
        name=name,
        project_id=secrets.token_hex(16),
        credential_id=secrets.token_hex(16),
        secret=secrets.token_urlsafe(32),
        user_id=secrets.token_hex(16),
    )
    cloud.app_credentials[tenant.credential_id] = {
        "secret": tenant.secret,
        "user_id": tenant.user_id,
        "project": {
            "id": tenant.project_id,
            "name": name,
            "domain": {"id": "default", "name": "D"},
        },
        "roles": ["member", "reader"],
    }
    return tenant


def test_the_inventory_of_a_project_is_read_with_its_credential(tmp_path, monkeypatch):
    """SDD §10, §12, §27.4 (plan task TC4): GET /providers/{id}/inventory?project= reads with that
    project's credential - the application credential an admin wrote for it, signed in with through
    Seamless's own connect() over the in-process keystoneauth session of tests/cloud_support.py, on
    a connection of its own closed after the read -: a source's VMs of that project, each with its
    project's id, and a destination's view of that project. Without the query the provider's own
    credential reads, and so it does for the project its last check names as its own - unless the
    provider holds a credential for that project too, which then reads it. Nothing of a credential
    reaches an answer."""
    import functools

    from seamless_migrate.providers import registry
    from seamless_migrate.providers.openstack import OpenStackProvider
    from tests.cloud_support import AUTH_URL, InProcessCloud

    cloud = InProcessCloud(tmp_path / "cloud")
    closed: list[str] = []

    def connecting(provider, settings, project_id=None):
        conn = cloud.connect(provider, settings, project_id)
        if project_id is not None:
            conn.close = lambda: closed.append(project_id)
        return conn

    monkeypatch.setattr(
        registry, "OpenStackProvider", functools.partial(OpenStackProvider, connect_fn=connecting)
    )
    settings, tokens = api_settings(
        tmp_path,
        demo=False,
        clouds_yaml=cloud.settings.clouds_yaml,
        secrets_dir=cloud.settings.secrets_dir,
    )
    store = Store(f"sqlite:///{tmp_path / 'api.db'}")
    store.create_schema()
    with TestClient(create_app(settings, store)) as client:
        api = Api(client, store, settings, tokens)
        reach = {"cloud": "dst", "endpoint": AUTH_URL, "conversion_host": None}
        for provider in (SOURCE, DESTINATION):
            assert api.post("/api/v1/providers", json={**provider, **reach}).status_code == 201
        tenant_a = _keystone_project(cloud, "tenant-a")
        tenant_b = _keystone_project(cloud, "tenant-b")
        for provider_id, tenant in (("src-osp", tenant_a), ("dst-rhoso", tenant_b)):
            written = api.client.put(
                f"/api/v1/providers/{provider_id}/projects/{tenant.project_id}/credentials",
                headers=api.h(Role.admin),
                json={
                    "application_credential_id": tenant.credential_id,
                    "application_credential_secret": tenant.secret,
                },
            )
            assert written.status_code == 200, written.text
        own = cloud.project["id"]
        cloud.servers = [
            {"id": "srv-own", "name": "web-01"},
            {"id": "srv-a", "name": "ledger-01", "project_id": tenant_a.project_id},
        ]

        read = api.get(f"/api/v1/providers/src-osp/inventory?project={tenant_a.project_id}")
        assert read.status_code == 200, read.text
        assert [(vm["name"], vm["project"], vm["project_id"]) for vm in read.json()] == [
            ("ledger-01", "tenant-a", tenant_a.project_id)
        ]
        assert (cloud.sign_ins, closed) == ([tenant_a.credential_id], [tenant_a.project_id])
        # the provider's own credential without the query...
        mine = api.get("/api/v1/providers/src-osp/inventory")
        assert [(vm["name"], vm["project_id"]) for vm in mine.json()] == [("web-01", own)]
        assert cloud.sign_ins[1:] == ["svc"]
        # ...and for its own project, once its check named it (the check signs in with the
        # provider's project credentials too, §10)
        checked = api.post("/api/v1/providers/src-osp/check", Role.operator)
        assert checked.json()["capabilities"]["project"]["id"] == own, checked.text
        signed, shut = len(cloud.sign_ins), len(closed)
        again = api.get(f"/api/v1/providers/src-osp/inventory?project={own}")
        assert again.status_code == 200 and again.json() == mine.json(), again.text
        assert set(cloud.sign_ins[signed:]) <= {"svc"} and len(closed) == shut
        # a destination's view of its project, read with that project's credential
        view = api.get(f"/api/v1/providers/dst-rhoso/inventory?project={tenant_b.project_id}")
        assert view.status_code == 200, view.text
        assert (view.json()["projects"], view.json()["roles"]) == (
            ["tenant-b"],
            ["member", "reader"],
        )
        assert (cloud.sign_ins[-1], closed[-1]) == (tenant_b.credential_id, tenant_b.project_id)
        # a credential the provider holds for its own project is that project's credential
        finance = _keystone_project(cloud, "finance")
        cloud.app_credentials[finance.credential_id]["project"] = cloud.project
        written = api.client.put(
            f"/api/v1/providers/src-osp/projects/{own}/credentials",
            headers=api.h(Role.admin),
            json={
                "application_credential_id": finance.credential_id,
                "application_credential_secret": finance.secret,
            },
        )
        assert written.status_code == 200, written.text
        held = api.get(f"/api/v1/providers/src-osp/inventory?project={own}")
        assert held.status_code == 200 and held.json() == mine.json(), held.text
        assert (cloud.sign_ins[-1], closed[-1]) == (finance.credential_id, own)
        answers = read.text + view.text + held.text
        tenants = (tenant_a, tenant_b, finance)
        leaked = [t.name for t in tenants if t.secret in answers or t.credential_id in answers]
        assert leaked == []
    store.dispose()


def test_the_inventory_of_a_project_without_a_credential_answers_404(api, monkeypatch):
    """SDD §12, §27.4 (plan task TC4): GET /providers/{id}/inventory?project= answers 404 for a
    project that is neither the provider's own - as its last check names it - nor one it holds a
    credential for, and reads nothing: another provider's credential for it does not count, nor a
    project before a check named it as the provider's own, nor any project of a vCenter. A value
    that is no project id is a 422 that never quotes it. The demo's fakes sign in with a credential
    of a project their cloud holds and read its view, and refuse one of a project it does not hold
    as Keystone refuses it: a provider error (SDD §10 "The demo's tenant projects", plan task
    TC9)."""
    tenant_a, tenant_b = secrets.token_hex(16), secrets.token_hex(16)
    held = ProjectCredential(secret=project_secret_name("dst-rhoso", tenant_a), updated_at=utcnow())
    destination = api.store.get("provider", "dst-rhoso", Provider)
    api.store.put(
        "provider", destination.model_copy(update={"project_credentials": {tenant_a: held}})
    )
    vcenter = {
        "id": "vc-dc2",
        "name": "vCenter DC2",
        "kind": "vmware",
        "role": "source",
        "endpoint": "https://vcenter.dc2.example/sdk",
    }
    assert api.post("/api/v1/providers", json=vcenter).status_code == 201
    assert api.post("/api/v1/providers/vc-dc2/check", Role.operator).json()["status"] == "ok"
    providers = api.client.app.state.services.orchestrator.providers
    built: list[str] = []
    get, for_project = providers.get, providers.for_project
    monkeypatch.setattr(providers, "get", lambda p: built.append(p.id) or get(p))
    monkeypatch.setattr(
        providers, "for_project", lambda p, project: built.append(p.id) or for_project(p, project)
    )

    def inventory(provider_id, project):
        return api.get(f"/api/v1/providers/{provider_id}/inventory?project={project}")

    for provider_id, project in (
        ("src-osp", tenant_a),  # dst-rhoso's credential, not src-osp's
        ("dst-rhoso", tenant_b),
        ("src-osp", "project-finance"),  # its own, but no check named it yet
        ("vc-dc2", tenant_a),
    ):
        res = inventory(provider_id, project)
        assert res.status_code == 404, res.text
        assert res.json()["error"]["message"] == (
            f"provider {provider_id} holds no credential for project {project}, nor is it the "
            "project of its own credential, as its last check names it"
        )
    for malformed in ("", "tenant%20a", "a" * 65):
        res = inventory("src-osp", malformed)
        assert res.status_code == 422, res.text
        assert res.json()["error"]["message"] == f"project: {PROJECT_ID_RULE}"
    assert built == []
    # once a check named it, the provider's own project reads with its own credential
    assert api.post("/api/v1/providers/src-osp/check", Role.operator).status_code == 200
    built.clear()
    own = inventory("src-osp", "project-finance")
    assert own.status_code == 200 and len(own.json()) == 24, own.text
    assert built == ["src-osp"]
    # a credential of a project the demo's cloud does not hold: Keystone refuses it
    held = inventory("dst-rhoso", tenant_a)
    assert held.status_code == 502, held.text
    assert held.json()["error"]["message"] == "dst-rhoso: the sign-in failed: HTTP 401"
    # one of its tenant projects: that project's view, read with its credential
    payments = tenant_named(DEMO_DESTINATION_TENANTS, "payments").id
    destination = api.store.get("provider", "dst-rhoso", Provider)
    entry = ProjectCredential(
        secret=project_secret_name("dst-rhoso", payments), updated_at=utcnow()
    )
    credentials = {**destination.project_credentials, payments: entry}
    api.store.put("provider", destination.model_copy(update={"project_credentials": credentials}))
    tenant = inventory("dst-rhoso", payments)
    assert tenant.status_code == 200, tenant.text
    assert (tenant.json()["projects"], tenant.json()["roles"]) == (
        ["payments"],
        ["member", "reader"],
    )


NAME_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "provider_name_cases.json").read_text()
)["cases"]


@pytest.mark.parametrize("case", NAME_CASES, ids=[c["note"].split(".")[0] for c in NAME_CASES])
def test_a_providers_name_is_never_blank(api, case):
    """SDD §4.2 (reviews RV20-11, RV21-07): every text that names the destination provider reads
    its name, so POST /providers and PATCH /providers/{id} refuse one that is missing, not a
    string, empty or whitespace-only (422) and store nothing - the cases the dashboard's mock
    answers too (provider_name_cases.json)."""
    if case["route"] == "POST":
        body = {k: v for k, v in DESTINATION.items() if k != "name"}
        answer = api.post("/api/v1/providers", json={**body, "id": "dst-case", **case["body"]})
        path = "/api/v1/providers/dst-case"
    else:
        path = "/api/v1/providers/dst-rhoso"
        answer = api.client.patch(path, headers=api.h(Role.admin), json=case["body"])
    assert answer.status_code == case["status"], answer.text
    stored = api.client.get(path, headers=api.h(Role.viewer))
    if case["message"] is None:
        assert stored.json()["name"] == case["body"]["name"]
        return
    assert answer.json()["error"]["message"] == case["message"]
    if case["route"] == "POST":
        assert stored.status_code == 404
    else:
        assert stored.json()["name"] == DESTINATION["name"]


def test_a_plans_providers_cannot_change_while_one_of_its_migrations_is_failed(api):
    """SDD §12: a failed migration whose source runs keeps its plan editable — to fix the cause
    before a retry — but not its providers: its rollback acts on the clouds its attempt used (the
    cold one matches the destination server by name), so a changed provider is refused until it
    is rolled back or cancelled."""
    vm_ids = first_clean_vms(api, n=2)
    body = {
        "name": "switch clouds",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    assert api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator).status_code == 200
    for kept, copy in (("dst-rhoso", "dst-rhoso-2"), ("src-osp", "src-osp-2")):
        other = api.store.get("provider", kept, Provider).model_copy(update={"id": copy})
        api.store.put("provider", other, expected_version=0)
    failed = api.store.list("migration", Migration, plan_id=plan["id"])[0]
    failed.phase = Phase.failed  # its pre-copy failed; the source VM kept running
    api.store.put("migration", failed)
    url = f"/api/v1/plans/{plan['id']}"

    def edit(change: dict):
        return api.client.patch(url, headers=api.h(Role.operator), json=change)

    refused = edit({"destination_provider_id": "dst-rhoso-2"})
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["message"] == (
        f"roll back or cancel the failed migration ({failed.vm.name}) before changing the plan's "
        "providers: its rollback acts on the clouds its attempt used"
    )
    assert edit({"source_provider_id": "src-osp-2"}).status_code == 409  # either side
    assert edit({"description": "fix the network mapping"}).status_code == 200  # for the retry
    assert edit({"destination_provider_id": "dst-rhoso"}).status_code == 200  # not a change
    failed = api.store.get("migration", failed.id, Migration)
    failed.phase = Phase.rolled_back
    api.store.put("migration", failed)
    moved = edit({"destination_provider_id": "dst-rhoso-2"})
    assert moved.status_code == 200, moved.text


def test_a_plan_names_its_source_and_destination_projects(api):
    """SDD §4.2, §12, §27.4 (plan task TC4): a plan names the Keystone project it moves on each side
    by id - none unless it names one, so a plan as 0.4.0 stored it keeps its providers' own
    credentials -; POST and PATCH take them from an operator, each a project id as a provider's
    project credentials key one, else 422 naming the field and nothing written; PATCH clears one
    with null, and its event names the fields the body set."""
    tenant_a, tenant_b = secrets.token_hex(16), secrets.token_hex(16)
    body = {
        "name": "a tenant pair",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": [],
    }
    plain = api.post("/api/v1/plans", Role.operator, json=body)
    assert plain.status_code == 201, plain.text
    assert (plain.json()["source_project"], plain.json()["destination_project"]) == (None, None)
    named = {"source_project": tenant_a, "destination_project": tenant_b}
    created = api.post("/api/v1/plans", Role.operator, json={**body, **named})
    assert created.status_code == 201, created.text
    url = f"/api/v1/plans/{created.json()['id']}"
    stored = api.get(url).json()
    assert (stored["source_project"], stored["destination_project"]) == (tenant_a, tenant_b)
    assert api.store.get("plan", stored["id"], Plan).source_project == tenant_a

    def edit(change: dict):
        return api.client.patch(url, headers=api.h(Role.operator), json=change)

    swapped = edit({"source_project": tenant_b, "destination_project": None})
    assert swapped.status_code == 200, swapped.text
    assert (swapped.json()["source_project"], swapped.json()["destination_project"]) == (
        tenant_b,
        None,
    )
    [updated] = [e for e in api.store.events() if e.kind == "plan.updated"]
    assert updated.data == {"fields": ["destination_project", "source_project"]}

    # no project id: refused naming the field, on POST and on PATCH; nothing written
    before = len(api.store.events(since_seq=0, limit=100000))
    for field, value in (
        ("source_project", "tenant a"),
        ("destination_project", ""),
        ("source_project", "a" * 65),
        ("destination_project", "tenant.a"),
    ):
        for res in (
            api.post("/api/v1/plans", Role.operator, json={**body, "name": "bad", field: value}),
            edit({field: value}),
        ):
            assert res.status_code == 422, res.text
            assert res.json()["error"]["message"] == f"{field}: {PROJECT_ID_RULE}"
    assert len(api.store.events(since_seq=0, limit=100000)) == before
    assert [p["name"] for p in api.get("/api/v1/plans").json()] == ["a tenant pair"] * 2
    kept = api.get(url).json()
    assert (kept["source_project"], kept["destination_project"]) == (tenant_b, None)


def test_a_vmware_plan_names_no_project(api):
    """SDD §4.2, §27.9 (plan task TC4): vCenter has no Keystone projects, and the migration kit acts
    with the destination provider's own credential, so a plan whose source is a VMware one names no
    project on either side - 422 naming the fields, on POST and on PATCH, whether the edit names a
    project or moves a plan naming one to a vCenter source, nothing written -; a VMware plan naming
    none is created and edited as before."""
    vcenter = {
        "id": "vc-dc2",
        "name": "vCenter DC2",
        "kind": "vmware",
        "role": "source",
        "endpoint": "https://vcenter.dc2.example/sdk",
    }
    assert api.post("/api/v1/providers", Role.admin, json=vcenter).status_code == 201
    tenant = secrets.token_hex(16)
    body = {
        "name": "vmware",
        "source_provider_id": "vc-dc2",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": [],
    }
    why = (
        "a VMware plan names no project: vCenter has no Keystone projects, and the migration kit "
        "acts with its providers' own credentials"
    )
    for named in (
        {"source_project": tenant},
        {"destination_project": tenant},
        {"destination_project": tenant, "source_project": tenant},
    ):
        refused = api.post("/api/v1/plans", Role.operator, json={**body, **named})
        assert refused.status_code == 422, refused.text
        fields = ", ".join(f for f in ("source_project", "destination_project") if f in named)
        assert refused.json()["error"]["message"] == f"{fields}: {why}"
    assert api.get("/api/v1/plans").json() == []
    created = api.post("/api/v1/plans", Role.operator, json=body)
    assert created.status_code == 201, created.text
    url = f"/api/v1/plans/{created.json()['id']}"
    refused = api.client.patch(
        url, headers=api.h(Role.operator), json={"destination_project": tenant}
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["message"] == f"destination_project: {why}"
    assert api.get(url).json()["destination_project"] is None
    renamed = api.client.patch(url, headers=api.h(Role.operator), json={"description": "dc2"})
    assert renamed.status_code == 200, renamed.text
    # an OpenStack plan naming a project cannot move its source to a vCenter
    osp = api.post(
        "/api/v1/plans",
        Role.operator,
        json={**body, "name": "osp", "source_provider_id": "src-osp", "source_project": tenant},
    )
    assert osp.status_code == 201, osp.text
    moved = api.client.patch(
        f"/api/v1/plans/{osp.json()['id']}",
        headers=api.h(Role.operator),
        json={"source_provider_id": "vc-dc2"},
    )
    assert moved.status_code == 422, moved.text
    assert moved.json()["error"]["message"] == f"source_project: {why}"
    assert api.get(f"/api/v1/plans/{osp.json()['id']}").json()["source_provider_id"] == "src-osp"


def test_a_plans_projects_cannot_change_while_one_of_its_migrations_is_failed(api):
    """SDD §12, §27.4 (plan task TC4): as its providers, a plan's projects do not change while one
    of its migrations is failed - its rollback acts with its attempt's credentials - nor while one
    is in flight, as no edit does; any other edit stays open, to fix the cause before a retry, and
    a project resent as stored is no change. With a provider changed too, the 409 names the
    providers. Once the migration is rolled back, the projects change."""
    tenant_a, tenant_b = secrets.token_hex(16), secrets.token_hex(16)
    body = {
        "name": "switch projects",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": first_clean_vms(api, n=2),
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    assert api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator).status_code == 200
    other = api.store.get("provider", "dst-rhoso", Provider).model_copy(update={"id": "dst-two"})
    api.store.put("provider", other, expected_version=0)
    failed = api.store.list("migration", Migration, plan_id=plan["id"])[0]
    failed.phase = Phase.failed  # its pre-copy failed; the source VM kept running
    api.store.put("migration", failed)
    url = f"/api/v1/plans/{plan['id']}"

    def edit(change: dict):
        return api.client.patch(url, headers=api.h(Role.operator), json=change)

    refusal = (
        f"roll back or cancel the failed migration ({failed.vm.name}) before changing the plan's "
        "projects: its rollback acts with its attempt's credentials"
    )
    refused = edit({"source_project": tenant_a})
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["message"] == refusal
    refused = edit({"destination_project": tenant_b})  # either side
    assert refused.status_code == 409 and refused.json()["error"]["message"] == refusal
    both = edit({"destination_provider_id": "dst-two", "destination_project": tenant_b})
    assert both.status_code == 409 and "plan's providers" in both.json()["error"]["message"]
    assert edit({"description": "fix the network mapping"}).status_code == 200  # for the retry
    assert edit({"source_project": None}).status_code == 200  # as stored: no change
    failed = api.store.get("migration", failed.id, Migration)
    failed.phase = Phase.rolled_back
    api.store.put("migration", failed)
    named = edit({"source_project": tenant_a, "destination_project": tenant_b})
    assert named.status_code == 200, named.text
    # failed again: a change is refused, a clear too; the same projects resent are none
    failed.phase = Phase.failed
    api.store.put("migration", failed)
    assert edit({"source_project": None}).json()["error"]["message"] == refusal
    assert edit({"destination_project": tenant_a}).status_code == 409
    resent = edit({"source_project": tenant_a, "destination_project": tenant_b, "name": "again"})
    assert resent.status_code == 200, resent.text
    # in flight: no edit at all
    failed.phase = Phase.syncing
    api.store.put("migration", failed)
    in_flight = edit({"source_project": tenant_b})
    assert in_flight.status_code == 409, in_flight.text
    assert in_flight.json()["error"]["message"].endswith("before editing the plan")
    stored = api.get(url).json()
    assert (stored["source_project"], stored["destination_project"]) == (tenant_a, tenant_b)


def test_a_plan_its_rollbacks_completed_takes_an_edit_before_a_retry(api):
    """SDD §5.1, §12 (lab finding #24 of 2026-12-14): a completed plan none of whose migrations is
    completed or finalized, with one rolled back, is edited to fix the cause of the rollback, and
    is draft then; a completed or finalized migration, none rolled back, or one in flight keeps it
    as it is, and so does any other status the edits refuse."""
    vm_ids = first_clean_vms(api, n=3)
    body = {
        "name": "rolled back",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    assert api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator).status_code == 200
    first, second, third = api.store.list("migration", Migration, plan_id=plan["id"])
    url = f"/api/v1/plans/{plan['id']}"

    def given(status: PlanStatus, *phases: Phase):
        for m, phase in zip((first, second, third), phases, strict=True):
            m.phase = phase
            api.store.put("migration", m)
        stored = api.store.get("plan", plan["id"], Plan)
        stored.status = status
        api.store.put("plan", stored)

    def edit():
        return api.client.patch(url, headers=api.h(Role.operator), json={"description": "fixed"})

    # the automatic rollbacks completed the plan; a cancelled migration counts for nothing
    given(PlanStatus.completed, Phase.rolled_back, Phase.cancelled, Phase.rolled_back)
    edited = edit()
    assert edited.status_code == 200, edited.text
    assert (edited.json()["status"], edited.json()["derived_status"]) == ("draft", "draft")
    assert edited.json()["description"] == "fixed"
    refusal = "a completed plan cannot be edited"
    for phase in (Phase.completed, Phase.finalized):
        given(PlanStatus.completed, Phase.rolled_back, Phase.cancelled, phase)
        refused = edit()
        assert refused.status_code == 409, (phase, refused.text)
        assert refused.json()["error"]["message"] == refusal
    given(PlanStatus.completed, Phase.cancelled, Phase.cancelled, Phase.cancelled)
    assert edit().json()["error"]["message"] == refusal  # nothing rolled back
    # a migration in flight: no edit, as in a draft or validated plan
    given(PlanStatus.completed, Phase.rolled_back, Phase.cancelled, Phase.rolling_back)
    in_flight = edit()
    assert in_flight.status_code == 409, in_flight.text
    assert third.vm.name in in_flight.json()["error"]["message"]
    for status in (PlanStatus.running, PlanStatus.paused, PlanStatus.failed):
        given(status, Phase.rolled_back, Phase.cancelled, Phase.rolled_back)
        refused = edit()
        assert refused.status_code == 409, (status, refused.text)
        assert refused.json()["error"]["message"] == f"a {status} plan cannot be edited"
    assert api.store.get("plan", plan["id"], Plan).status == PlanStatus.failed


def test_a_plans_clouds_stay_while_a_rolled_back_migration_keeps_copied_data(api):
    """SDD §12, §27.4 (lab finding #24 of 2026-12-14): a warm rollback keeps the destination
    volumes for a retry, and a cancel's cleanup removes them - both on the plan's clouds, with the
    plan's credentials - so the plan's providers and projects do not change while a rolled-back
    migration keeps copied data, in a validated plan as in a completed one its rollbacks
    completed; one that keeps nothing lets them change."""
    vm_ids = first_clean_vms(api, n=2)
    body = {
        "name": "kept copies",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    assert api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator).status_code == 200
    other = api.store.get("provider", "dst-rhoso", Provider).model_copy(update={"id": "dst-two"})
    api.store.put("provider", other, expected_version=0)
    warm, cold = api.store.list("migration", Migration, plan_id=plan["id"])
    now = utcnow()
    passes = [SyncPass(number=1, kind=SyncPassKind.full, started_at=now, ended_at=now)]
    warm.strategy, warm.phase, warm.sync_passes = Strategy.warm, Phase.rolled_back, passes
    cold.strategy, cold.phase = Strategy.cold, Phase.rolled_back  # nothing copied kept
    for m in (warm, cold):
        api.store.put("migration", m)
    url = f"/api/v1/plans/{plan['id']}"

    def edit(change: dict):
        return api.client.patch(url, headers=api.h(Role.operator), json=change)

    def because(changing: str, where: str) -> str:
        return (
            f"cancel the rolled-back migration keeping copied data ({warm.vm.name}) before "
            f"changing the plan's {changing}: a retry uses that data again and a cancel's cleanup "
            f"removes it, both {where}"
        )

    for status in (PlanStatus.validated, PlanStatus.completed):
        stored = api.store.get("plan", plan["id"], Plan)
        stored.status = status
        api.store.put("plan", stored)
        refused = edit({"destination_provider_id": "dst-two"})
        assert refused.status_code == 409, (status, refused.text)
        assert refused.json()["error"]["message"] == because("providers", "on the plan's clouds")
        refused = edit({"destination_project": secrets.token_hex(16)})
        assert refused.status_code == 409, (status, refused.text)
        assert refused.json()["error"]["message"] == because(
            "projects", "with the plan's credentials"
        )
        assert edit({"description": "fix the cause"}).status_code == 200  # for the retry
    warm.phase = Phase.cancelled  # its cleanup removed the copies
    api.store.put("migration", warm)
    stored = api.store.get("plan", plan["id"], Plan)
    stored.status = PlanStatus.completed
    api.store.put("plan", stored)
    moved = edit({"destination_provider_id": "dst-two"})
    assert moved.status_code == 200, moved.text
    assert moved.json()["status"] == "draft"


async def test_a_retry_after_an_edit_of_a_plan_its_rollback_completed_runs_with_the_edit(
    tmp_path,
):
    """SDD §5.1, §12 (lab finding #24 of 2026-12-14): a verification that fails on a plan setting
    rolls the VM back and completes the plan; PATCH takes the fix and leaves the plan draft, the
    retry reopens nothing, and the plan validated and started again runs the new attempt with the
    edited settings, which verify it."""
    store = Store(f"sqlite:///{tmp_path / 'edit.db'}")
    store.create_schema()
    tokens = write_tokens(tmp_path / "tokens.yaml")
    settings = make_settings(tmp_path, tokens_file=tmp_path / "tokens.yaml", dashboard_dir=None)
    h = build_harness(
        tmp_path, store, [make_vm(source_id="vm-1", name="web-01")], settings=settings
    )
    wrong = {"timeout_s": 0, "console_success_patterns": ["never boots"]}
    plan = make_plan(
        default_strategy="cold", require_approval=False, auto_cutover=True, verification=wrong
    )
    store.put("plan", plan, expected_version=0)
    await h.orch.validate_plan(plan.id, "alice")
    await h.orch.start_plan(plan.id, "alice")
    await h.orch.start()
    mid = (await h.migrations(plan.id))[0].id
    failed = await h.wait_phase(mid, Phase.rolled_back)
    assert "console" in failed.error
    await h.wait_plan(plan.id, PlanStatus.completed)
    app = create_app(settings, orchestrator=h.orch)
    operator = {"Authorization": f"Bearer {tokens[Role.operator]}"}
    url = f"/api/v1/plans/{plan.id}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        fixed = {"verification": {**wrong, "console_success_patterns": ["login:"]}}
        edited = await c.patch(url, headers=operator, json=fixed)
        assert edited.status_code == 200, edited.text
        assert edited.json()["status"] == "draft"
        retried = await c.post(f"/api/v1/migrations/{mid}/retry", headers=operator)
        assert retried.status_code == 200, retried.text
        assert retried.json()["phase"] == "ready"
        # a draft plan is no completed one: the retry reopens nothing, and no start skips the
        # validation of the edit
        assert (await c.get(url, headers=operator)).json()["status"] == "draft"
        assert (await c.post(f"{url}/start", headers=operator)).status_code == 409
        validated = await c.post(f"{url}/validate", headers=operator)
        assert validated.status_code == 200, validated.text
        started = await c.post(f"{url}/start", headers=operator)
        assert started.status_code == 200, started.text
        assert started.json()["status"] == "running"
    m = await h.wait_phase(mid, Phase.completed)
    await h.wait_plan(plan.id, PlanStatus.completed)
    await h.orch.stop()
    store.dispose()
    assert m.attempts == 1 and m.error is None
    console = next(check for check in m.verification.checks if check["name"] == "console")
    assert console["ok"], console


def test_the_in_flight_refusal_says_what_releases_each_vm(api):
    """SDD §12: a completed migration is finished and cannot be cancelled, nor can a failed one
    whose cutover stopped the source — the 409 of an edit or re-wave names each VM with what
    releases it."""
    vm_ids = first_clean_vms(api, n=2)
    body = {
        "name": "finished",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    assert api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator).status_code == 200
    done, stopped = api.store.list("migration", Migration, plan_id=plan["id"])
    done.phase = Phase.completed
    stopped.phase = Phase.failed
    stopped.downtime_started_at = utcnow()
    for m in (done, stopped):
        api.store.put("migration", m)
    clauses = (
        f"roll back or retry the failed migration whose source VM is stopped ({stopped.vm.name}); "
        f"finalize or roll back the completed migration ({done.vm.name})"
    )
    refused = api.client.patch(
        f"/api/v1/plans/{plan['id']}", headers=api.h(Role.operator), json={"description": "x"}
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["message"] == f"{clauses} before editing the plan"
    waves = api.post(
        f"/api/v1/plans/{plan['id']}/waves/auto", Role.operator, json={"max_wave_size": 5}
    )
    assert waves.status_code == 409
    assert waves.json()["error"]["message"] == f"{clauses} before re-planning the waves"


def test_plan_create_validate_start_flow(api):
    vm_ids = first_clean_vms(api)
    body = {
        "name": "Finance web tier",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
        "default_strategy": "warm",
        "require_approval": False,
        "auto_cutover": True,
        "verification": {"timeout_s": 5},
    }
    # require_approval / auto_cutover / cutover_window are approver-only (SDD §12)
    refused = api.post("/api/v1/plans", Role.operator, json=body)
    assert refused.status_code == 403, refused.text
    assert "require_approval" in refused.json()["error"]["message"]
    assert api.kinds().count("auth.denied") >= 1
    created = api.post("/api/v1/plans", Role.approver, json=body)
    assert created.status_code == 201
    plan = created.json()
    assert plan["id"].startswith("plan-") and plan["status"] == "draft"
    # an operator may create a plan that keeps the policy defaults
    plain = api.post(
        "/api/v1/plans",
        Role.operator,
        json={k: v for k, v in body.items() if k not in ("require_approval", "auto_cutover")},
    )
    assert plain.status_code == 201 and plain.json()["require_approval"] is True
    # unknown estimator_overrides fields are a 400 (SDD §9.1)
    bogus = api.post(
        "/api/v1/plans",
        Role.operator,
        json={
            "name": "bad overrides",
            "source_provider_id": "src-osp",
            "destination_provider_id": "dst-rhoso",
            "vm_ids": vm_ids,
            "estimator_overrides": {"scan_bps": 1e9, "nope": 1},
        },
    )
    assert bogus.status_code == 400 and "nope" in bogus.json()["error"]["message"]
    zero = api.post(
        "/api/v1/plans",
        Role.operator,
        json={
            "name": "zero scan",
            "source_provider_id": "src-osp",
            "destination_provider_id": "dst-rhoso",
            "vm_ids": vm_ids,
            "estimator_overrides": {"scan_bps": 0},
        },
    )
    assert zero.status_code == 400 and "scan_bps" in zero.json()["error"]["message"]
    # an operator may spell out the policy defaults: only non-default values need an approver
    defaults = api.post(
        "/api/v1/plans",
        Role.operator,
        json={
            "name": "defaults spelled out",
            "source_provider_id": "src-osp",
            "destination_provider_id": "dst-rhoso",
            "vm_ids": vm_ids,
            "require_approval": True,
            "auto_cutover": False,
            "cutover_window": None,
        },
    )
    assert defaults.status_code == 201, defaults.text

    patched = api.client.patch(
        f"/api/v1/plans/{plan['id']}",
        headers=api.h(Role.operator),
        json={"description": "pilot", "downtime_slo_s": 600},
    )
    assert patched.status_code == 200 and patched.json()["downtime_slo_s"] == 600
    # an operator may re-send a policy field at its current value (as the defaults on POST),
    # but not change it
    current = api.get(f"/api/v1/plans/{plan['id']}").json()["auto_cutover"]
    policy = api.client.patch(
        f"/api/v1/plans/{plan['id']}", headers=api.h(Role.operator), json={"auto_cutover": current}
    )
    assert policy.status_code == 200, policy.text
    policy = api.client.patch(
        f"/api/v1/plans/{plan['id']}",
        headers=api.h(Role.operator),
        json={"auto_cutover": not current},
    )
    assert policy.status_code == 403
    policy = api.client.patch(
        f"/api/v1/plans/{plan['id']}",
        headers=api.h(Role.approver),
        json={"cutover_window": None, "estimator_overrides": {"parallel_disks": 2}},
    )
    assert policy.status_code == 200 and policy.json()["estimator_overrides"] == {
        "parallel_disks": 2
    }
    overrides = api.client.patch(
        f"/api/v1/plans/{plan['id']}",
        headers=api.h(Role.operator),
        json={"estimator_overrides": {"Boot_S": 1}},
    )
    assert overrides.status_code == 400 and "Boot_S" in overrides.json()["error"]["message"]
    unknown_field = api.client.patch(
        f"/api/v1/plans/{plan['id']}", headers=api.h(Role.operator), json={"status": "running"}
    )
    assert unknown_field.status_code == 422

    waves = api.post(
        f"/api/v1/plans/{plan['id']}/waves/auto", Role.operator, json={"max_wave_size": 2}
    )
    assert waves.status_code == 200 and waves.json()["waves"][0]["name"] == "Pilot"

    report = api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator)
    assert report.status_code == 200
    assert report.json()["ok"] is True and len(report.json()["migrations"]) == 3
    assert api.get(f"/api/v1/plans/{plan['id']}").json()["status"] == "validated"
    # PATCH is refused once the plan runs
    started = api.post(f"/api/v1/plans/{plan['id']}/start", Role.operator)
    assert started.status_code == 200 and started.json()["status"] == "running"
    refused = api.client.patch(
        f"/api/v1/plans/{plan['id']}", headers=api.h(Role.operator), json={"description": "late"}
    )
    assert refused.status_code == 409

    def all_completed():
        migs = api.get(f"/api/v1/migrations?plan_id={plan['id']}").json()
        return migs if migs and all(m["phase"] == "completed" for m in migs) else None

    migs = wait_for(all_completed, timeout=20)
    assert all(m["actual_downtime_s"] is not None for m in migs)
    wait_for(lambda: api.get(f"/api/v1/plans/{plan['id']}").json()["status"] == "completed")
    phase_filter = api.get(f"/api/v1/migrations?plan_id={plan['id']}&phase=completed").json()
    assert len(phase_filter) == 3
    page = api.get(f"/api/v1/migrations?plan_id={plan['id']}&limit=2&offset=1").json()
    assert [m["id"] for m in page] == [m["id"] for m in migs[1:3]]
    assert api.get(f"/api/v1/migrations?plan_id={plan['id']}&offset=3").json() == []
    assert api.get("/api/v1/migrations?limit=0").status_code == 422
    assert api.get("/api/v1/migrations?phase=failed").json() == []
    stats = api.get(f"/api/v1/stats?plan_id={plan['id']}").json()
    assert stats["total"] == 3 and stats["completed"] == 3 and stats["avg_downtime_s"] is not None
    assert stats["slo_compliance_pct"] == 100.0


def seed_migrations(store: Store) -> dict[str, Migration]:
    plan = Plan(
        id="plan-0000feed",
        name="Seeded",
        source_provider_id="src-osp",
        destination_provider_id="dst-rhoso",
        vm_ids=["vm-a"],
        status="validated",
    )
    store.put("plan", plan)
    estimates = [
        Estimate(
            strategy=s,
            eligible=s != Strategy.storage_handover,
            precopy_s=0,
            passes=0,
            downtime_s=100,
            total_s=100,
            final_delta_bytes=0,
            meets_slo=True,
        )
        for s in (Strategy.cold, Strategy.warm, Strategy.storage_handover)
    ]
    now = utcnow()
    one_pass = [
        SyncPass(
            number=1,
            kind=SyncPassKind.full,
            started_at=now,
            ended_at=now,
            bytes_scanned=10,
            bytes_changed=10,
            bytes_transferred=10,
            duration_s=100.0,
        )
    ]
    out = {}
    specs = {
        "ready": dict(phase=Phase.ready, strategy=Strategy.cold),
        "awaiting": dict(
            phase=Phase.awaiting_cutover, strategy=Strategy.warm, sync_passes=one_pass
        ),
        "completed": dict(
            phase=Phase.completed,
            strategy=Strategy.cold,
            downtime_started_at=now,
            downtime_ended_at=now,
            actual_downtime_s=0.0,
            destination_server_id="sim-x",
        ),
        "failed": dict(phase=Phase.failed, strategy=Strategy.cold, error="boom"),
    }
    for i, (key, spec) in enumerate(specs.items()):
        m = Migration(
            id=f"mig-00000000{i:02d}",
            plan_id=plan.id,
            estimates=estimates,
            vm=make_vm(source_id=f"vm-{key}", name=f"vm-{key}"),
            **spec,
        )
        store.put("migration", m)
        out[key] = m
    return out


SUMMARY_FIELDS = {
    "id",
    "plan_id",
    "wave_id",
    "vm",
    "strategy",
    "phase",
    "phase_since",
    "preflight_ran",
    "eligible_strategies",
    "progress_pct",
    "estimate",
    "actual_downtime_s",
    "downtime_started_at",
    "downtime_ended_at",
    "approvals",
    "cutover_requested",
    "cutover_requested_by",
    "force_cutover",
    "force_window",
    "advisor_hold",
    "review_required",
    "review_reason",
    "error",
    "source_running_at",
    "findings",
    "suggested_probes",
    "cutover_refusals",
    "gpu_wait",
    "created_at",
    "updated_at",
}


def test_a_summary_list_holds_the_fields_the_overview_reads(api, monkeypatch):
    """SDD §4, §12 GET /migrations?view=summary (perf audit PF-02): each migration as a
    MigrationSummary - its list fields as the full list has them, phase_since the last
    PhaseChange's time (created_at without one) - in the same order, filtered and paged alike."""
    from datetime import timedelta

    from seamless_migrate.domain.models import GpuWait

    async def no_watch() -> None:
        return None

    # the demo source watch runs every tick here: the demo cloud has no "vm-completed", so it would
    # clear that migration's source_running_at (VMNotFound, SDD §8.1) between the two reads compared
    monkeypatch.setattr(api.client.app.state.services.orchestrator, "_watch_sources_once", no_watch)
    migs = seed_migrations(api.store)
    awaiting = migs["awaiting"]
    at = utcnow()
    awaiting.phase_history = [
        PhaseChange(
            from_phase=None,
            to_phase=Phase.pending,
            at=at - timedelta(hours=3),
            reason="created by validation",
            actor="alice",
        ),
        PhaseChange(
            from_phase=Phase.syncing,
            to_phase=Phase.awaiting_cutover,
            at=at,
            reason="converged",
            actor="system",
        ),
    ]
    awaiting.approvals = [Approval(actor="rina", at=at, comment="checked")]
    awaiting.cutover_requested, awaiting.cutover_requested_by = True, "bayu"
    # every field told apart from the others, so a summary field copied from a wrong one shows
    awaiting.vm = awaiting.vm.model_copy(update={"name": "db-awaiting", "project": "finance"})
    awaiting.phase_history.insert(
        1,
        PhaseChange(
            from_phase=Phase.validating,
            to_phase=Phase.ready,
            at=at - timedelta(hours=2),
            reason="pre-flight passed",
            actor="alice",
        ),
    )
    awaiting.actual_downtime_s = 33.0
    awaiting.estimate = awaiting.estimates[1]
    awaiting.suggested_probes = [AppProbe(kind="tcp", port=5432)]
    awaiting.wave_id, awaiting.progress_pct = "wave-0000beef", 42.5
    awaiting.advisor_hold = "rec-000000000077"
    awaiting.force_cutover = ForceCutover(
        actor="dewi", at=at, reason="the window closes", delta_bytes=7, estimated_downtime_s=60.0
    )
    awaiting.findings = [Finding(code="SRC_VM_MULTIATTACH", severity="warning", message="x")]
    awaiting.cutover_refusals = ["the NIC of db-awaiting on 'app': port p holds its MAC"]
    # its cutover waits for GPU capacity (SDD §5.4 rule 5, §22.7)
    awaiting.gpu_wait = GpuWait(
        since=at, checked_at=at, pool="VGPU", needed=2, free=1, reason="VGPU has 1 unit free"
    )
    awaiting.updated_at = at + timedelta(minutes=5)
    api.store.put("migration", awaiting)
    completed = migs["completed"]
    completed.downtime_ended_at = completed.downtime_started_at + timedelta(minutes=9)
    completed.source_running_at = at + timedelta(minutes=1)
    api.store.put("migration", completed)
    ready, failed = migs["ready"], migs["failed"]
    ready.force_window = True

    def change(src, dst, reason):
        return PhaseChange(from_phase=src, to_phase=dst, at=at, reason=reason, actor="alice")

    # a history that never reached an assessment, and one that reached it as blocked only
    ready.phase_history = [change(None, Phase.pending, "created by validation")]
    api.store.put("migration", ready)
    failed.review_required, failed.review_reason = True, "a database VM without a probe"
    failed.phase_history = [
        change(None, Phase.pending, "created by validation"),
        change(Phase.pending, Phase.validating, "pre-flight validation"),
        change(Phase.validating, Phase.blocked, "blocked by VM_VGPU"),
    ]
    api.store.put("migration", failed)

    full = api.get("/api/v1/migrations").json()
    listed = api.get("/api/v1/migrations", params={"view": "summary"})
    assert listed.status_code == 200, listed.text
    rows = listed.json()
    assert [r["id"] for r in rows] == [m["id"] for m in full]
    for row, m in zip(rows, full, strict=True):
        assert set(row) == SUMMARY_FIELDS, row["id"]
        assert row["vm"] == {
            "source_id": m["vm"]["source_id"],
            "name": m["vm"]["name"],
            "project": m["vm"]["project"],
        }
        derived = {"vm", "phase_since", "preflight_ran", "eligible_strategies"}
        for field in SUMMARY_FIELDS - derived:
            assert row[field] == m[field], (row["id"], field)
        since = m["phase_history"][-1]["at"] if m["phase_history"] else m["created_at"]
        assert row["phase_since"] == since, row["id"]
        assessed = any(c["to_phase"] in ("ready", "blocked") for c in m["phase_history"])
        assert row["preflight_ran"] is assessed, row["id"]
        eligible = [e["strategy"] for e in m["estimates"] if e["eligible"]]
        assert row["eligible_strategies"] == eligible, row["id"]
    by_id = {r["id"]: r for r in rows}
    assert by_id[awaiting.id]["approvals"][0]["actor"] == "rina"
    assert by_id[awaiting.id]["phase_since"] != by_id[awaiting.id]["created_at"]
    assert by_id[awaiting.id]["preflight_ran"] is True
    assert by_id[migs["ready"].id]["preflight_ran"] is False
    assert by_id[migs["failed"].id]["preflight_ran"] is True
    assert by_id[migs["completed"].id]["preflight_ran"] is False  # seeded without a history
    assert by_id[awaiting.id]["eligible_strategies"] == ["cold", "warm"]
    # under half the bytes even for these small seeded migrations (a real one is mostly history,
    # VM details, notes, estimates and passes)
    assert len(listed.content) * 2 < len(api.get("/api/v1/migrations").content)
    # the full list stays the default; filters and pages apply to summaries too
    assert api.get("/api/v1/migrations", params={"view": "full"}).json() == full
    plan_id = awaiting.plan_id
    assert [
        r["id"]
        for r in api.get(
            "/api/v1/migrations",
            params={"view": "summary", "plan_id": plan_id, "phase": "awaiting_cutover"},
        ).json()
    ] == [awaiting.id]
    paged = api.get("/api/v1/migrations", params={"view": "summary", "limit": 2, "offset": 1})
    assert [r["id"] for r in paged.json()] == [m["id"] for m in full[1:3]]
    assert api.get("/api/v1/migrations", params={"view": "everything"}).status_code == 422


def test_a_repeated_migration_list_serializes_only_the_migrations_that_changed(api, monkeypatch):
    """SDD §11, §12 GET /migrations (QASuite PERF-CP-01): the list is read from the documents
    kept between reads, as GET /stats reads them, and each migration's JSON is kept beside the
    document it was made from - a repeated read loads and serializes no migration, a read after
    a write the changed one alone; filters, pages and both views answer as a fresh read does."""
    from pydantic import TypeAdapter

    from seamless_migrate.api import routes_migrations
    from seamless_migrate.domain.models import MigrationSummary

    async def idle() -> None:
        return None

    # no tick and no source watch: the store changes only where this test writes it
    orchestrator = api.client.app.state.services.orchestrator
    monkeypatch.setattr(orchestrator, "tick", idle)
    monkeypatch.setattr(orchestrator, "_watch_sources_once", idle)
    migs = seed_migrations(api.store)
    store_list, store_get_many = api.store.list, api.store.get_many
    loaded: list[str] = []
    listed: list[str] = []
    rendered: list[tuple[str, str]] = []

    def get_many(kind, ids, model_cls):
        if kind == "migration":
            loaded.extend(ids)
        return store_get_many(kind, ids, model_cls)

    def list_(kind, model_cls, **kwargs):
        if kind == "migration":
            listed.append(kind)
        return store_list(kind, model_cls, **kwargs)

    monkeypatch.setattr(api.store, "get_many", get_many)
    monkeypatch.setattr(api.store, "list", list_)
    for view in ("full", "summary"):
        render = getattr(routes_migrations, f"_{view}_json")

        def counted(m, view=view, render=render):
            rendered.append((view, m.id))
            return render(m)

        monkeypatch.setattr(routes_migrations, f"_{view}_json", counted)

    def fresh(view, plan_id=None, phase=None, offset=0, limit=None):
        rows = [
            m
            for m in store_list("migration", Migration)
            if (plan_id is None or m.plan_id == plan_id) and (phase is None or m.phase == phase)
        ]
        rows = rows[offset:] if limit is None else rows[offset : offset + limit]
        if view == "summary":
            return TypeAdapter(list[MigrationSummary]).dump_json(
                [MigrationSummary.of(m) for m in rows]
            )
        return TypeAdapter(list[Migration]).dump_json(rows)

    page = {"plan_id": migs["awaiting"].plan_id, "limit": 2, "offset": 1}
    reads = [  # the query, then the view and filters a fresh read applies
        ({}, "full", {}),
        ({"view": "summary"}, "summary", {}),
        (page, "full", page),
        ({"phase": "failed", "view": "summary"}, "summary", {"phase": Phase.failed}),
        ({"plan_id": "plan-nope"}, "full", {"plan_id": "plan-nope"}),
    ]

    def read_all():
        for params, view, filters in reads:
            got = api.get("/api/v1/migrations", params=params)
            assert got.status_code == 200, got.text
            assert got.content == fresh(view, **filters), params

    read_all()  # the first reads load and render each migration once
    assert listed == []
    assert sorted(loaded) == sorted(m.id for m in store_list("migration", Migration))
    loaded.clear(), rendered.clear()
    read_all()
    assert (loaded, listed, rendered) == ([], [], [])
    awaiting = migs["awaiting"]
    awaiting.progress_pct = 87.5
    api.store.put("migration", awaiting)
    read_all()
    assert loaded == [awaiting.id] and listed == []
    assert sorted(set(rendered)) == [("full", awaiting.id), ("summary", awaiting.id)]
    assert len(rendered) == 2


def test_migration_actions_transitions(api):
    migs = seed_migrations(api.store)
    base = "/api/v1/migrations"
    ready, awaiting = migs["ready"].id, migs["awaiting"].id

    res = api.client.put(
        f"{base}/{ready}/strategy", headers=api.h(Role.operator), json={"strategy": "warm"}
    )
    assert res.status_code == 200 and res.json()["strategy"] == "warm"
    res = api.client.put(
        f"{base}/{ready}/strategy",
        headers=api.h(Role.operator),
        json={"strategy": "storage_handover"},
    )
    assert res.status_code == 400
    res = api.post(f"{base}/{ready}/approve", Role.approver, json={"comment": "CHG-1"})
    assert res.status_code == 200 and res.json()["approvals"][-1]["actor"] == "approver-user"
    res = api.post(f"{base}/{ready}/cutover", Role.approver, json={"force_window": True})
    assert res.status_code == 200 and res.json()["cutover_requested"] is True
    res = api.post(f"{base}/{ready}/sync", Role.operator)
    assert res.status_code == 409  # only awaiting_cutover
    res = api.post(f"{base}/{ready}/cancel", Role.operator, json={"reason": "descoped"})
    assert res.status_code == 200 and res.json()["phase"] == "cancelled"

    res = api.post(f"{base}/{awaiting}/sync", Role.operator)
    assert res.status_code == 200 and res.json()["phase"] == "syncing"
    wait_for(lambda: api.get(f"{base}/{awaiting}").json()["phase"] == "awaiting_cutover")
    assert len(api.get(f"{base}/{awaiting}").json()["sync_passes"]) == 2

    failed = migs["failed"].id
    res = api.post(f"{base}/{failed}/retry", Role.operator)
    assert res.status_code == 200 and res.json()["phase"] == "ready"
    assert res.json()["attempts"] == 1 and res.json()["error"] is None

    completed = migs["completed"].id
    # undoing a cutover needs what the cutover needed (SDD §12): an approver
    res = api.post(f"{base}/{completed}/rollback", Role.operator, json={"reason": "app broken"})
    assert res.status_code == 403
    res = api.post(f"{base}/{completed}/rollback", Role.approver, json={"reason": "app broken"})
    assert res.status_code == 200 and res.json()["phase"] == "rolling_back"
    wait_for(lambda: api.get(f"{base}/{completed}").json()["phase"] == "rolled_back")
    res = api.post(f"{base}/{completed}/rollback", Role.operator, json={"reason": "again"})
    assert res.status_code == 409 and res.json()["error"]["code"] == "conflict"
    res = api.post(f"{base}/{completed}/rollback", Role.operator, json={})
    assert res.status_code == 422  # reason is required

    kinds = api.kinds()
    for kind in ("migration.action", "migration.approved", "migration.phase"):
        assert kind in kinds
    actions = [e for e in api.store.events(since_seq=0) if e.kind == "migration.action"]
    assert {e.data["action"] for e in actions} >= {
        "strategy",
        "cutover",
        "cancel",
        "sync",
        "retry",
        "rollback",
    }
    assert all(e.actor.endswith("-user") for e in actions)


def test_plan_refuses_non_finite_estimator_inputs(api):
    """SDD §9.1: the JSON parser accepts the NaN and Infinity literals; plans must not."""
    vm_ids = first_clean_vms(api)

    def create(extra: str):
        body = (
            '{"name": "non-finite", "source_provider_id": "src-osp", '
            f'"destination_provider_id": "dst-rhoso", "vm_ids": {json.dumps(vm_ids)}, {extra}}}'
        )
        headers = {**api.h(Role.operator), "Content-Type": "application/json"}
        return api.client.post("/api/v1/plans", headers=headers, content=body)

    for literal in ("NaN", "Infinity"):
        res = create(f'"estimator_overrides": {{"scan_bps": {literal}}}')
        assert res.status_code == 400, res.text
        assert "scan_bps" in res.json()["error"]["message"]
        res = create(f'"link_bps": {literal}')
        assert res.status_code == 422, res.text
        assert "link_bps" in res.json()["error"]["message"]
    created = create('"link_bps": 1e9')
    assert created.status_code == 201, created.text
    # PATCH merges into the stored plan: the same check applies
    patched = api.client.patch(
        f"/api/v1/plans/{created.json()['id']}",
        headers={**api.h(Role.operator), "Content-Type": "application/json"},
        content='{"link_bps": Infinity}',
    )
    assert patched.status_code == 422 and "link_bps" in patched.json()["error"]["message"]


@pytest.mark.parametrize(
    ("change", "status", "message"),
    [
        ({"name": "x" * 201}, 422, "name: at most 200 characters (got 201)"),
        ({"vm_ids": ["vm-1", "vm-1"]}, 422, "vm_ids lists a VM more than once: vm-1"),
        (
            {"cutover_window": {"start": "2026-10-11T02:00:00Z", "end": "2026-10-11T01:00:00Z"}},
            422,
            "cutover_window: end must be after start",
        ),
        (
            {"estimator_overrides": {"nope": 1.0}},
            400,
            "invalid estimator_overrides: nope: unknown field",
        ),
    ],
    ids=["name", "vm_ids", "settings", "estimator_overrides"],
)
def test_plan_checks_answer_like_plan_apply(api, change, status, message):
    """SDD §12/§15: POST /plans and `seamless plan apply` run one set of checks with one wording
    (test_plan_apply_refuses_what_the_api_refuses holds the CLI to the same messages)."""
    body = {
        "name": "checked",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": ["vm-1"],
        "require_approval": True,
    }
    refused = api.post("/api/v1/plans", Role.approver, json={**body, **change})
    assert refused.status_code == status, refused.text
    assert refused.json()["error"]["message"] == message


def test_plan_texts_are_bounded_at_the_api_boundary(api):
    """SDD §12: a plan name holds 200 characters, a description 2000; stored plans still load."""
    vm_ids = first_clean_vms(api)
    body = {
        "name": "x" * 200,
        "description": "d" * 2000,
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    created = api.post("/api/v1/plans", Role.operator, json=body)
    assert created.status_code == 201, created.text
    for field, value in (("name", "x" * 201), ("description", "d" * 2001)):
        res = api.post("/api/v1/plans", Role.operator, json={**body, field: value})
        assert res.status_code == 422, res.text
        assert field in res.json()["error"]["message"]
        url = f"/api/v1/plans/{created.json()['id']}"
        patched = api.client.patch(url, headers=api.h(Role.operator), json={field: value})
        assert patched.status_code == 422, patched.text
    # a plan stored before the check keeps loading
    stored = api.store.get("plan", created.json()["id"], Plan)
    stored.name = "n" * 5000
    api.store.put("plan", stored)
    assert api.get(f"/api/v1/plans/{stored.id}").json()["name"] == "n" * 5000


def test_action_texts_hold_at_most_2000_characters(api):
    """SDD §12: comment, reason and confirm are bounded; 2000 characters still pass."""
    migs = seed_migrations(api.store)
    too_long = "x" * 2001
    for action, role, body in (
        ("approve", Role.approver, {"comment": too_long}),
        ("cutover", Role.approver, {"comment": too_long}),
        ("rollback", Role.operator, {"reason": too_long}),
        ("cancel", Role.operator, {"reason": too_long}),
        ("finalize", Role.approver, {"confirm": too_long}),
    ):
        res = api.post(f"/api/v1/migrations/{migs['awaiting'].id}/{action}", role, json=body)
        assert res.status_code == 422, (action, res.text)
        assert res.json()["error"]["code"] == "validation_error"
    approve = f"/api/v1/migrations/{migs['awaiting'].id}/approve"
    ok = api.post(approve, Role.approver, json={"comment": "x" * 2000})
    assert ok.status_code == 200, ok.text


def test_finalize_confirm_mismatch_400(api):
    migs = seed_migrations(api.store)
    mid = migs["completed"].id
    res = api.post(
        f"/api/v1/migrations/{mid}/finalize", Role.approver, json={"confirm": "VM-COMPLETED"}
    )
    assert res.status_code == 400 and res.json()["error"]["code"] == "bad_request"
    res = api.post(
        f"/api/v1/migrations/{mid}/finalize", Role.operator, json={"confirm": "vm-completed"}
    )
    assert res.status_code == 403
    res = api.post(
        f"/api/v1/migrations/{mid}/finalize",
        Role.approver,
        json={"confirm": "vm-completed", "delete_source": True},
    )
    assert res.status_code == 200 and res.json()["phase"] == "finalized"


def test_finalize_is_refused_while_the_source_vm_runs_again(api, monkeypatch):
    """SDD §8.1, §12 (the owner's choice, 2026-10-13): 409 while the source watch sees the source
    VM running again; once it saw it stopped (source_running_at cleared), it finalizes."""

    async def no_watch() -> None:
        return None

    # the flag is set and cleared here by hand: the demo source watch, which runs every tick, would
    # clear it on its own - the demo cloud has no "vm-completed" (VMNotFound, SDD §8.1)
    monkeypatch.setattr(api.client.app.state.services.orchestrator, "_watch_sources_once", no_watch)
    migs = seed_migrations(api.store)
    completed = migs["completed"]
    completed.source_running_at = completed.downtime_started_at
    api.store.put("migration", completed)
    url = f"/api/v1/migrations/{completed.id}/finalize"
    refused = api.post(url, Role.approver, json={"confirm": "vm-completed", "delete_source": True})
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["message"] == (
        "the source VM runs again: stop it, or roll it back, before finalizing"
    )
    completed.source_running_at = None
    api.store.put("migration", completed)
    done = api.post(url, Role.approver, json={"confirm": "vm-completed"})
    assert done.status_code == 200 and done.json()["phase"] == "finalized"


def test_events_since(api):
    seed_migrations(api.store)
    events = api.get("/api/v1/events").json()
    assert events and all(
        {"seq", "ts", "kind", "actor", "message", "data"} <= set(e) for e in events
    )
    last = events[-1]["seq"]
    assert api.get(f"/api/v1/events?since={last}").json() == []
    api.post("/api/v1/migrations/mig-0000000000/approve", Role.approver, json={})
    newer = api.get(f"/api/v1/events?since={last}").json()
    assert [e["kind"] for e in newer] == ["migration.approved"]
    filtered = api.get("/api/v1/events?migration_id=mig-0000000000").json()
    assert all(e["migration_id"] == "mig-0000000000" for e in filtered)
    assert len(api.get("/api/v1/events?limit=1").json()) == 1
    assert api.get("/api/v1/events?limit=1001").status_code == 422


def test_events_tail_returns_the_newest_limit_events_ascending(api):
    """SDD §12: ``GET /events?tail=true`` is the latest history in one request."""
    seed_migrations(api.store)
    api.post("/api/v1/migrations/mig-0000000000/approve", Role.approver, json={})
    every = api.get("/api/v1/events?limit=1000").json()
    assert len(every) > 2

    tail = api.get("/api/v1/events?tail=true&limit=2").json()
    assert [e["seq"] for e in tail] == [e["seq"] for e in every[-2:]]
    assert tail[-1]["kind"] == "migration.approved"
    mine = api.get("/api/v1/events?tail=true&limit=1&migration_id=mig-0000000000").json()
    assert [e["kind"] for e in mine] == ["migration.approved"]
    assert api.get(f"/api/v1/events?tail=true&since={every[-1]['seq']}").json() == []
    # without tail the first page is unchanged: the oldest events after since
    assert api.get("/api/v1/events?limit=2").json() == every[:2]


def test_events_before_reads_the_page_before_the_oldest_shown(api):
    """SDD §12, §16: Load older events asks for the newest page below the oldest event shown."""
    seed_migrations(api.store)
    api.post("/api/v1/migrations/mig-0000000000/approve", Role.approver, json={})
    every = api.get("/api/v1/events?limit=1000").json()
    assert len(every) >= 3
    newest = api.get("/api/v1/events?tail=true&limit=1").json()
    older = api.get(f"/api/v1/events?tail=true&limit=1&before={newest[0]['seq']}").json()
    assert [e["seq"] for e in newest + older] == [every[-1]["seq"], every[-2]["seq"]]
    assert api.get("/api/v1/events?tail=true&before=0").status_code == 422


def test_auto_waves_takes_a_wave_size_from_1_to_1000(api):
    """SDD §12: max_wave_size is 1-1000; outside it the API answers 422 validation_error, the
    shape the dashboard mock copies."""
    body = {
        "name": "Wave sizes",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": first_clean_vms(api),
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    url = f"/api/v1/plans/{plan['id']}/waves/auto"
    for size, bound in ((0, "greater than or equal to 1"), (1001, "less than or equal to 1000")):
        refused = api.post(url, Role.operator, json={"max_wave_size": size})
        assert refused.status_code == 422, refused.text
        error = refused.json()["error"]
        assert error["code"] == "validation_error"
        assert error["message"] == f"max_wave_size: Input should be {bound}"
    planned = api.post(url, Role.operator, json={"max_wave_size": 1000})
    assert planned.status_code == 200, planned.text


def test_provider_failures_while_planning_answer_502_redacted(api, monkeypatch):
    """SDD §12: a provider failure answers 502 provider_error with the redacted message — also
    while validating (inventory) or planning waves (get_vm), never a 400 carrying the SDK's raw
    text, which may hold endpoint URLs or credentials."""
    from seamless_migrate.providers.base import ProviderError

    body = {
        "name": "Provider down",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": first_clean_vms(api),
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    secret = "auth failed OS_PASSWORD=hunter2 at https://k:5000"

    class Broken:
        async def check(self):
            return {}

        async def inventory(self):
            raise ProviderError(f"src-osp: {secret}")

        async def get_vm(self, vm_id):
            raise ProviderError(f"src-osp: {secret}")

    monkeypatch.setattr(api.client.app.state.services.providers, "get", lambda p: Broken())
    calls = (
        (f"/api/v1/plans/{plan['id']}/validate", None),
        (f"/api/v1/plans/{plan['id']}/waves/auto", {"max_wave_size": 5}),
    )
    for path, payload in calls:
        res = api.post(path, Role.operator, json=payload)
        assert res.status_code == 502, (path, res.text)
        assert res.json()["error"]["code"] == "provider_error"
        assert "hunter2" not in res.text and "auth failed" in res.text


def test_a_failed_plan_keeps_its_providers_from_deletion(api):
    """SDD §12/§8: a failed plan (pre-staging failed) can be started again, so its providers
    cannot be deleted under it; a completed plan releases them."""
    from seamless_migrate.domain.enums import PlanStatus
    from seamless_migrate.domain.models import Plan

    body = {
        "name": "Pre-staging failed",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": [],
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    stored = api.store.get("plan", plan["id"], Plan)
    stored.status = PlanStatus.failed
    api.store.put("plan", stored)
    delete = lambda: api.client.delete(  # noqa: E731
        "/api/v1/providers/src-osp", headers=api.h(Role.admin)
    )
    refused = delete()
    assert refused.status_code == 409, refused.text
    assert plan["id"] in refused.json()["error"]["message"]
    stored = api.store.get("plan", plan["id"], Plan)
    stored.status = PlanStatus.completed
    api.store.put("plan", stored)
    assert delete().status_code == 204


async def test_a_retry_in_a_completed_plan_whose_provider_was_deleted_answers_409(tmp_path):
    """SDD §5.1/§12: DELETE /providers/{id} is allowed once a plan has completed; a retry would
    reopen the plan without that provider, so it answers 409 and changes nothing."""
    store = Store(f"sqlite:///{tmp_path / 'retry.db'}")
    store.create_schema()
    tokens = write_tokens(tmp_path / "tokens.yaml")
    settings = make_settings(tmp_path, tokens_file=tmp_path / "tokens.yaml", dashboard_dir=None)
    vms = [make_vm(source_id="vm-1", name="web-01")]
    h = build_harness(tmp_path, store, vms, settings=settings)
    plan = make_plan(vm_ids=["vm-1"], default_strategy="cold")
    store.put("plan", plan, expected_version=0)
    await h.orch.validate_plan(plan.id, "alice")
    m = (await h.migrations(plan.id))[0]
    m.phase = Phase.rolled_back  # its cutover failed and was rolled back, so the plan completed
    store.put("migration", m)
    done = store.get("plan", plan.id, Plan)
    done.status = PlanStatus.completed
    store.put("plan", done)
    app = create_app(settings, orchestrator=h.orch)
    admin = {"Authorization": f"Bearer {tokens[Role.admin]}"}
    operator = {"Authorization": f"Bearer {tokens[Role.operator]}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        deleted = await c.delete("/api/v1/providers/dst-rhoso", headers=admin)
        assert deleted.status_code == 204, deleted.text
        refused = await c.post(f"/api/v1/migrations/{m.id}/retry", headers=operator)
        assert refused.status_code == 409, refused.text
        assert "provider 'dst-rhoso' no longer exists" in refused.json()["error"]["message"]
        migration = (await c.get(f"/api/v1/migrations/{m.id}", headers=operator)).json()
        assert migration["phase"] == "rolled_back"
        stored = (await c.get(f"/api/v1/plans/{plan.id}", headers=operator)).json()
        assert stored["status"] == "completed"
    await h.orch.stop()
    store.dispose()


def test_a_completed_plan_keeps_its_providers_while_a_migration_holds_its_vm(api):
    """SDD §12/§8.1: a completed migration can be rolled back until it is finalized, and its
    rollback needs both providers - so can a rollback in progress or one that failed; a rolled-back
    migration lets its VM go (a retry refuses when a provider is gone)."""
    vm_ids = first_clean_vms(api, n=2)
    body = {
        "name": "awaiting finalize",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    assert api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator).status_code == 200
    first, second = api.store.list("migration", Migration, plan_id=plan["id"])
    # the migrations leave ready before the plan is completed: the running orchestrator's tick
    # reopens a completed plan that holds a ready migration (SDD §5.1, §8), and on a busy runner
    # it ran in between and left the plan running (PR #281 CI)
    first.phase, second.phase = Phase.completed, Phase.finalized
    for m in (first, second):
        api.store.put("migration", m)
    done = api.store.get("plan", plan["id"], Plan)
    done.status = PlanStatus.completed
    api.store.put("plan", done)
    delete = lambda: api.client.delete(  # noqa: E731
        "/api/v1/providers/dst-rhoso", headers=api.h(Role.admin)
    )
    for phase in (Phase.completed, Phase.rolling_back, Phase.failed):
        first.phase = phase
        api.store.put("migration", first)
        refused = delete()
        assert refused.status_code == 409, (phase, refused.text)
        assert refused.json()["error"]["message"] == (
            f'provider is used by plan(s) that still need it: {plan["id"]} ("awaiting finalize", '
            "1 VM not finalized); a plan needs its providers until it completes and its VMs are "
            "finalized"
        )
    second.phase = Phase.completed
    api.store.put("migration", second)
    assert '("awaiting finalize", 2 VMs not finalized)' in delete().json()["error"]["message"]
    first.phase, second.phase = Phase.rolled_back, Phase.cancelled
    for m in (first, second):
        api.store.put("migration", m)
    assert delete().status_code == 204


def test_a_cancelled_migrations_pending_cleanup_keeps_its_providers(api):
    """SDD §12/§5.1 (review RR-08): a migration cancelled with a data path keeps checkpoint
    "cleanup" until its cleanup records an outcome, and the cleanup needs both providers to remove
    what the data path left - in a cancelled plan (the rest never started) as in a completed one."""
    vm_ids = first_clean_vms(api, n=2)
    body = {
        "name": "cancelled mid-copy",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    assert api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator).status_code == 200
    first, second = api.store.list("migration", Migration, plan_id=plan["id"])
    first.phase, first.checkpoint = Phase.cancelled, "cleanup"
    second.phase = Phase.cancelled
    for m in (first, second):
        api.store.put("migration", m)
    stored = api.store.get("plan", plan["id"], Plan)
    stored.status = PlanStatus.cancelled
    api.store.put("plan", stored)
    delete = lambda provider: api.client.delete(  # noqa: E731
        f"/api/v1/providers/{provider}", headers=api.h(Role.admin)
    )
    for provider in ("dst-rhoso", "src-osp"):
        refused = delete(provider)
        assert refused.status_code == 409, (provider, refused.text)
        assert refused.json()["error"]["message"] == (
            f'provider is used by plan(s) that still need it: {plan["id"]} ("cancelled mid-copy", '
            "1 cancelled VM still being cleaned up); a plan needs its providers until it completes "
            "and its VMs are finalized"
        )
    # in a completed plan, beside a VM not finalized
    stored.status = PlanStatus.completed
    api.store.put("plan", stored)
    second.phase = Phase.completed
    api.store.put("migration", second)
    assert (
        '("cancelled mid-copy", 1 VM not finalized, 1 cancelled VM still being cleaned up)'
        in delete("dst-rhoso").json()["error"]["message"]
    )
    second.phase = Phase.finalized
    api.store.put("migration", second)
    # its cleanup recorded an outcome: removed - or failed, and left to rollback_workloads.yml
    first.checkpoint = "cleaned"
    api.store.put("migration", first)
    assert delete("dst-rhoso").status_code == 204
    first.checkpoint = "cleanup_failed"
    api.store.put("migration", first)
    assert delete("src-osp").status_code == 204


def test_a_rolled_back_migration_keeping_its_copied_data_keeps_its_providers(api):
    """SDD §12/§5.1 (review RV-04): a warm rollback deletes only the destination server and keeps
    the destination volumes and warm state for a retry; a cancel of the rolled-back migration
    removes them, and that cleanup needs both providers - so one that recorded passes keeps them
    until it is cancelled and cleaned up, while one that recorded none lets them go."""
    vm_ids = first_clean_vms(api, n=3)
    body = {
        "name": "rolled back mid-plan",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    assert api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator).status_code == 200
    warm, other, third = api.store.list("migration", Migration, plan_id=plan["id"])
    now = utcnow()
    passes = [SyncPass(number=1, kind=SyncPassKind.full, started_at=now, ended_at=now)]
    warm.strategy, warm.phase, warm.sync_passes = Strategy.warm, Phase.rolled_back, passes
    other.phase = Phase.rolled_back  # nothing copied kept: its VM and the providers are free
    third.phase = Phase.finalized
    for m in (warm, other, third):
        api.store.put("migration", m)
    done = api.store.get("plan", plan["id"], Plan)
    done.status = PlanStatus.completed
    api.store.put("plan", done)
    delete = lambda provider: api.client.delete(  # noqa: E731
        f"/api/v1/providers/{provider}", headers=api.h(Role.admin)
    )
    for provider in ("dst-rhoso", "src-osp"):
        refused = delete(provider)
        assert refused.status_code == 409, (provider, refused.text)
        assert refused.json()["error"]["message"] == (
            f'provider is used by plan(s) that still need it: {plan["id"]} ("rolled back mid-plan"'
            ", 1 rolled-back VM keeping its copied data); a plan needs its providers until it "
            "completes and its VMs are finalized"
        )
    other.strategy, other.sync_passes = Strategy.warm, passes
    api.store.put("migration", other)
    assert (
        '("rolled back mid-plan", 2 rolled-back VMs keeping their copied data)'
        in delete("dst-rhoso").json()["error"]["message"]
    )
    # beside a VM not finalized and a cancelled one still being cleaned up
    other.phase, other.sync_passes = Phase.failed, []
    third.phase, third.checkpoint = Phase.cancelled, "cleanup"
    for m in (other, third):
        api.store.put("migration", m)
    assert (
        '("rolled back mid-plan", 1 VM not finalized, 1 rolled-back VM keeping its copied data, '
        "1 cancelled VM still being cleaned up)" in delete("dst-rhoso").json()["error"]["message"]
    )
    other.phase = Phase.rolled_back
    third.phase, third.checkpoint = Phase.finalized, None
    for m in (other, third):
        api.store.put("migration", m)
    # the cancel removes what the rollback kept (SDD §5.1); once its cleanup recorded that, the
    # providers go
    res = api.post(f"/api/v1/migrations/{warm.id}/cancel", Role.operator, json={"reason": "kept"})
    assert res.status_code == 200 and res.json()["phase"] == "cancelled", res.text
    wait_for(lambda: api.get(f"/api/v1/migrations/{warm.id}").json()["checkpoint"] == "cleaned")
    assert delete("dst-rhoso").status_code == 204


def _rolled_back_in_a_completed_plan(api, name, strategy, sync_passes=()):
    vm_ids = first_clean_vms(api, n=1)
    body = {
        "name": name,
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    assert api.post(f"/api/v1/plans/{plan['id']}/validate", Role.operator).status_code == 200
    (m,) = api.store.list("migration", Migration, plan_id=plan["id"])
    m.strategy, m.phase, m.sync_passes = strategy, Phase.rolled_back, list(sync_passes)
    api.store.put("migration", m)
    done = api.store.get("plan", plan["id"], Plan)
    done.status = PlanStatus.completed
    api.store.put("plan", done)
    return plan, m


def _record(api, plan, m, **record):
    """The workload's record (SDD §6.3), as the collection keeps it in the migration's run dir."""
    from seamless_migrate.executors.ansible import run_dir

    path = run_dir(api.settings, plan["id"], m.id) / "osm" / "workload_warm"
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{m.vm.source_id}.json").write_text(json.dumps({
        "server_id": m.vm.source_id, "dest_volumes": {}, "passes": [], "pending_snapshot": None,
        "destination_server_id": None, **record,
    }))  # fmt: skip


def test_a_rolled_back_migration_whose_record_keeps_volumes_keeps_its_providers(api):
    """SDD §12, §5.1 (review RV3-05): a warm first pass that failed after creating its destination
    volumes recorded no pass; rolled back, the migration keeps them all the same - its record says
    so - and its providers stay until a cancel cleans them up."""
    plan, m = _rolled_back_in_a_completed_plan(api, "first pass failed", Strategy.warm)
    delete = lambda: api.client.delete(  # noqa: E731
        "/api/v1/providers/dst-rhoso", headers=api.h(Role.admin)
    )
    _record(api, plan, m, dest_volumes={"/dev/vda": {"dest_id": "dvol-1", "size": 20}})
    refused = delete()
    assert refused.status_code == 409, refused.text
    assert "1 rolled-back VM keeping its copied data" in refused.json()["error"]["message"]
    _record(api, plan, m, pending_snapshot={"transfer_uuid": "uuid-1"})  # source temporaries
    assert delete().status_code == 409
    _record(api, plan, m)  # emptied: nothing kept
    assert delete().status_code == 204


def test_a_rolled_back_cold_migration_frees_its_providers(api):
    """SDD §12, §5.1 (review RV3-07): a cold cutover lists a full pass, but the cold rollback
    deleted what the cold import recorded - without a record holding anything, the rolled-back cold
    migration keeps no copied data, and its providers can go."""
    now = utcnow()
    passes = [SyncPass(number=1, kind=SyncPassKind.full, started_at=now, ended_at=now)]
    plan, m = _rolled_back_in_a_completed_plan(api, "cold, rolled back", Strategy.cold, passes)
    res = api.client.delete("/api/v1/providers/dst-rhoso", headers=api.h(Role.admin))
    assert res.status_code == 204, res.text


def test_a_plan_that_has_not_completed_names_its_status_in_the_refusal(api):
    body = {
        "name": "still a draft",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": [],
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    refused = api.client.delete("/api/v1/providers/src-osp", headers=api.h(Role.admin))
    assert refused.status_code == 409
    assert refused.json()["error"]["message"] == (
        f'provider is used by plan(s) that still need it: {plan["id"]} ("still a draft", draft); '
        "a plan needs its providers until it completes and its VMs are finalized"
    )
    ids = [plan["id"]] + [
        api.post("/api/v1/plans", Role.operator, json={**body, "name": f"draft {i}"}).json()["id"]
        for i in range(10)
    ]
    message = api.client.delete("/api/v1/providers/src-osp", headers=api.h(Role.admin)).json()[
        "error"
    ]["message"]
    # at most ten plans, then how many more
    assert ids[9] in message and ids[10] not in message and '("draft 9"' not in message
    assert message.endswith(
        "draft) and 1 more; a plan needs its providers until it completes and its VMs are finalized"
    )


async def test_a_rollback_whose_provider_no_longer_exists_answers_409(tmp_path):
    """SDD §5.1: without its providers a rollback would fail, and a migration whose cutover stopped
    its source could then be neither rolled back, retried nor cancelled - so it is refused and the
    migration stays as it is (a provider deleted before the rule of SDD §12)."""
    store = Store(f"sqlite:///{tmp_path / 'rollback.db'}")
    store.create_schema()
    tokens = write_tokens(tmp_path / "tokens.yaml")
    settings = make_settings(tmp_path, tokens_file=tmp_path / "tokens.yaml", dashboard_dir=None)
    h = build_harness(
        tmp_path, store, [make_vm(source_id="vm-1", name="web-01")], settings=settings
    )
    plan = make_plan(vm_ids=["vm-1"], default_strategy="cold")
    store.put("plan", plan, expected_version=0)
    await h.orch.validate_plan(plan.id, "alice")
    m = (await h.migrations(plan.id))[0]
    m.phase = Phase.completed
    m.downtime_started_at = utcnow()
    m.downtime_ended_at = utcnow()
    store.put("migration", m)
    store.delete("provider", "dst-rhoso")
    app = create_app(settings, orchestrator=h.orch)
    operator = {"Authorization": f"Bearer {tokens[Role.operator]}"}
    approver = {"Authorization": f"Bearer {tokens[Role.approver]}"}  # a completed migration's
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        refused = await c.post(
            f"/api/v1/migrations/{m.id}/rollback", headers=approver, json={"reason": "app broken"}
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["error"]["message"] == (
            "web-01 cannot be rolled back: the plan's destination provider 'dst-rhoso' no longer "
            "exists"
        )
        migration = (await c.get(f"/api/v1/migrations/{m.id}", headers=operator)).json()
        assert migration["phase"] == "completed"
    await h.orch.stop()
    store.dispose()


async def _race_with_a_provider_deletion(tmp_path, act):
    """Run ``act`` (a request that checks the plan's providers) and DELETE /providers/src-osp while
    ``act`` holds between its source and its destination check (SDD §12: one lock)."""
    store = Store(f"sqlite:///{tmp_path / 'race.db'}")
    store.create_schema()
    tokens = write_tokens(tmp_path / "tokens.yaml")
    settings = make_settings(tmp_path, tokens_file=tmp_path / "tokens.yaml", dashboard_dir=None)
    h = build_harness(
        tmp_path, store, [make_vm(source_id="vm-1", name="web-01")], settings=settings
    )
    app = create_app(settings, orchestrator=h.orch)
    headers = {r: {"Authorization": f"Bearer {tokens[r]}"} for r in (Role.operator, Role.admin)}
    entered, release = asyncio.Event(), asyncio.Event()
    get = h.orch.db.get

    async def slow_get(kind, key, model):
        if kind == "provider" and key == "dst-rhoso" and not entered.is_set():
            entered.set()  # the source was checked; the destination check waits here
            await release.wait()
        return await get(kind, key, model)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        setup = await act(c, headers, store, h, arm=lambda: setattr(h.orch.db, "get", slow_get))
        acting = asyncio.create_task(setup())
        await asyncio.wait_for(entered.wait(), 5)
        deleting = asyncio.create_task(
            c.delete("/api/v1/providers/src-osp", headers=headers[Role.admin])
        )
        await asyncio.sleep(0.05)  # as far as the deletion gets meanwhile
        release.set()
        acted, deleted = await acting, await deleting
        providers = {
            p["id"] for p in (await c.get("/api/v1/providers", headers=headers[Role.admin])).json()
        }
    await h.orch.stop()
    store.dispose()
    return acted, deleted, providers


async def test_a_plan_created_while_its_provider_is_deleted_keeps_the_provider(tmp_path):
    async def act(c, headers, store, h, arm):
        body = {
            "name": "racing",
            "source_provider_id": "src-osp",
            "destination_provider_id": "dst-rhoso",
            "vm_ids": ["vm-1"],
        }
        arm()
        return lambda: c.post("/api/v1/plans", headers=headers[Role.operator], json=body)

    created, deleted, providers = await _race_with_a_provider_deletion(tmp_path, act)
    assert created.status_code == 201, created.text
    assert deleted.status_code == 409, deleted.text
    assert "src-osp" in providers


async def test_a_plan_edited_onto_a_provider_being_deleted_keeps_the_provider(tmp_path):
    async def act(c, headers, store, h, arm):
        plan = make_plan(
            vm_ids=["vm-1"], source_provider_id="src-other", destination_provider_id="dst-rhoso"
        )
        other = store.get("provider", "src-osp", Provider).model_copy(update={"id": "src-other"})
        store.put("provider", other, expected_version=0)
        store.put("plan", plan, expected_version=0)
        arm()
        return lambda: c.patch(
            f"/api/v1/plans/{plan.id}",
            headers=headers[Role.operator],
            json={"source_provider_id": "src-osp"},
        )

    edited, deleted, providers = await _race_with_a_provider_deletion(tmp_path, act)
    assert edited.status_code == 200, edited.text
    assert deleted.status_code == 409, deleted.text
    assert "src-osp" in providers


async def test_a_retry_that_reopens_a_plan_while_its_provider_is_deleted_keeps_the_provider(
    tmp_path,
):
    async def act(c, headers, store, h, arm):
        plan = make_plan(vm_ids=["vm-1"], default_strategy="cold")
        store.put("plan", plan, expected_version=0)
        await h.orch.validate_plan(plan.id, "alice")
        m = (await h.migrations(plan.id))[0]
        m.phase = Phase.rolled_back  # a rolled-back migration lets its VM go: deletable
        store.put("migration", m)
        done = store.get("plan", plan.id, Plan)
        done.status = PlanStatus.completed
        store.put("plan", done)
        arm()
        return lambda: c.post(f"/api/v1/migrations/{m.id}/retry", headers=headers[Role.operator])

    retried, deleted, providers = await _race_with_a_provider_deletion(tmp_path, act)
    assert retried.status_code == 200, retried.text
    assert deleted.status_code == 409, deleted.text
    assert "src-osp" in providers


async def test_an_edit_during_a_validation_leaves_the_plan_draft(tmp_path):
    """SDD §8: PATCH /plans/{id} runs under the plan's lock like the other status writers, so an
    edit that arrives while a validation runs waits for it and the plan ends draft - never
    'validated' with vm_ids no validation saw - and Start refuses it until it is validated again."""
    store = Store(f"sqlite:///{tmp_path / 'race.db'}")
    store.create_schema()
    tokens = write_tokens(tmp_path / "tokens.yaml")
    settings = make_settings(tmp_path, tokens_file=tmp_path / "tokens.yaml", dashboard_dir=None)
    vms = [make_vm(source_id="vm-1", name="web-01"), make_vm(source_id="vm-2", name="db-01")]
    h = build_harness(tmp_path, store, vms, settings=settings)
    entered, release = asyncio.Event(), asyncio.Event()
    inventory = h.source.inventory

    async def slow_inventory():
        # the validation holds here, inside the plan's lock
        entered.set()
        await release.wait()
        return await inventory()

    h.source.inventory = slow_inventory
    plan = make_plan(vm_ids=["vm-1", "vm-2"], default_strategy="warm")
    store.put("plan", plan, expected_version=0)
    app = create_app(settings, orchestrator=h.orch)
    headers = {"Authorization": f"Bearer {tokens[Role.operator]}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        validate = asyncio.create_task(c.post(f"/api/v1/plans/{plan.id}/validate", headers=headers))
        await asyncio.wait_for(entered.wait(), 5)
        edit = asyncio.create_task(
            c.patch(f"/api/v1/plans/{plan.id}", headers=headers, json={"vm_ids": ["vm-1"]})
        )
        await asyncio.sleep(0.05)  # as far as the edit gets while the validation runs
        release.set()
        assert (await validate).status_code == 200
        edited = await edit
        assert edited.status_code == 200
        assert (edited.json()["status"], edited.json()["vm_ids"]) == ("draft", ["vm-1"])
        stored = (await c.get(f"/api/v1/plans/{plan.id}", headers=headers)).json()
        assert (stored["status"], stored["vm_ids"]) == ("draft", ["vm-1"])
        assert (await c.post(f"/api/v1/plans/{plan.id}/start", headers=headers)).status_code == 409
    await h.orch.stop()
    store.dispose()


def test_the_cutover_requester_cannot_approve_it_over_the_api(api):
    """ADV-17 (SDD §5.4): the request is not an approval; the requester's approval is refused."""
    migs = seed_migrations(api.store)
    base = f"/api/v1/migrations/{migs['ready'].id}"
    requested = api.post(f"{base}/cutover", Role.approver, json={"comment": "Window agreed"})
    assert requested.status_code == 200, requested.text
    body = requested.json()
    assert (body["cutover_requested_by"], body["approvals"]) == ("approver-user", [])
    assert body["cutover_requested_at"] is not None
    refused = api.post(f"{base}/approve", Role.approver, json={"comment": "my own"})
    assert refused.status_code == 409
    assert refused.json()["error"]["message"] == (
        "You requested this cutover. Another approver must approve it."
    )
    approved = api.post(f"{base}/approve", Role.admin, json={"comment": "Checked the findings"})
    assert approved.status_code == 200 and approved.json()["approvals"][-1]["actor"] == "admin-user"


def test_only_an_approver_changes_the_distinct_approver_setting(api):
    """ADV-17: Distinct approver belongs to the approval policy, approver-only like it (SDD §12)."""
    body = {
        "name": "Four eyes off",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": first_clean_vms(api),
        "require_distinct_approver": False,
    }
    refused = api.post("/api/v1/plans", Role.operator, json=body)
    assert refused.status_code == 403, refused.text
    assert "require_distinct_approver" in refused.json()["error"]["message"]
    created = api.post("/api/v1/plans", Role.approver, json=body)
    assert created.status_code == 201 and created.json()["require_distinct_approver"] is False
    plain = api.post(
        "/api/v1/plans", Role.operator, json={**body, "require_distinct_approver": True}
    )
    assert plain.status_code == 201, "the default value needs no approver"


def test_a_force_cutover_needs_an_approver_a_reason_and_a_warm_pass_in_progress(api):
    """ADV-16 (SDD §5.4, §12): only precopy/syncing of a warm migration; 10-2000 characters."""
    migs = seed_migrations(api.store)
    ready = f"/api/v1/migrations/{migs['ready'].id}/force-cutover"
    body = {"reason": "The change window closes at 22:00"}
    assert api.post(ready, Role.operator, json=body).status_code == 403
    assert api.post(ready, Role.approver, json={"reason": "short"}).status_code == 422
    assert api.post(ready, Role.approver, json=body).status_code == 409  # not in a pass


def test_an_operator_may_resend_the_current_cutover_window_in_any_spelling(api):
    """SDD §12: a policy field at the plan's current value is no change - a window written
    as JavaScript's toISOString writes it (milliseconds, `Z`) is the same window; another one
    still needs the approver."""
    window = {"start": "2026-10-08T12:00:00+00:00", "end": "2026-10-08T14:00:00+00:00"}
    created = api.post(
        "/api/v1/plans",
        Role.approver,
        json={
            "name": "Windowed",
            "source_provider_id": "src-osp",
            "destination_provider_id": "dst-rhoso",
            "vm_ids": [],
            "cutover_window": window,
        },
    )
    assert created.status_code == 201, created.text
    url = f"/api/v1/plans/{created.json()['id']}"
    same = {"start": "2026-10-08T12:00:00.000Z", "end": "2026-10-08T14:00:00.000Z"}
    resent = api.client.patch(
        url, headers=api.h(Role.operator), json={"description": "d", "cutover_window": same}
    )
    assert resent.status_code == 200, resent.text
    moved = {"start": "2026-10-08T12:30:00.000Z", "end": "2026-10-08T14:00:00.000Z"}
    changed = api.client.patch(url, headers=api.h(Role.operator), json={"cutover_window": moved})
    assert changed.status_code == 403
    malformed = api.client.patch(url, headers=api.h(Role.operator), json={"cutover_window": 5})
    assert malformed.status_code in (403, 422)


def test_create_refuses_a_field_the_schema_does_not_have_like_patch(api):
    """SDD §12: a misspelt field on POST /plans or POST /providers is refused with 422 naming
    it, as PATCH refuses one - never dropped, which would store a plan without the guard it was
    meant to carry or a provider verifying TLS it was told not to."""
    plan = {
        "name": "typo",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": ["vm-1"],
        "requrie_approval": False,
    }
    refused = api.post("/api/v1/plans", Role.operator, json=plan)
    assert refused.status_code == 422, refused.text
    assert "requrie_approval" in refused.json()["error"]["message"]
    assert api.get("/api/v1/plans").json() == []
    refused = api.post("/api/v1/providers", json={**SOURCE, "id": "src-typo", "verify_tsl": False})
    assert refused.status_code == 422, refused.text
    assert "verify_tsl" in refused.json()["error"]["message"]
    assert api.get("/api/v1/providers/src-typo").status_code == 404


def test_a_plan_rewritten_under_every_retry_answers_409_after_backing_off(api, monkeypatch):
    """Audit B-14 (SDD §12): an action whose plan other writers rewrite between every read and
    write of its update is retried with a jittered, growing backoff and then answered 409
    (conflict) - not a RuntimeError's 500, and not with immediate retries."""
    from seamless_migrate import orchestrator
    from seamless_migrate.store import AsyncStore, ConflictError

    body = {
        "name": "busy",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": first_clean_vms(api, n=2),
    }
    plan = api.post("/api/v1/plans", Role.operator, json=body).json()
    db_put = AsyncStore.put
    attempts: list[int] = []

    async def rewritten_meanwhile(self, kind, model, expected_version=None):
        if kind == "plan" and expected_version:
            attempts.append(expected_version)
            raise ConflictError(f"plan {model.id!r} is at version 2, expected {expected_version}")
        return await db_put(self, kind, model, expected_version=expected_version)

    waits: list[float] = []
    backoff = orchestrator._update_backoff

    def recorded_but_not_waited(attempt: int) -> float:
        waits.append(backoff(attempt))
        return 0.0

    monkeypatch.setattr(AsyncStore, "put", rewritten_meanwhile)
    monkeypatch.setattr(orchestrator, "_update_backoff", recorded_but_not_waited)
    res = api.post(
        f"/api/v1/plans/{plan['id']}/waves/auto", Role.operator, json={"max_wave_size": 5}
    )
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "conflict"
    assert "changed too often" in res.json()["error"]["message"]
    assert len(attempts) == orchestrator.PLAN_UPDATE_ATTEMPTS >= 16
    assert len(waits) == orchestrator.PLAN_UPDATE_ATTEMPTS - 1
    assert all(0 < wait <= orchestrator.PLAN_UPDATE_BACKOFF_S for wait in waits)
    assert waits[0] <= 0.01 < 0.1 <= waits[-1], "5 ms doubling up to the cap, jittered"
    assert api.get(f"/api/v1/plans/{plan['id']}").json()["waves"] == []


async def test_a_provider_edit_and_a_plan_start_never_interleave(tmp_path):
    """SDD §12 (audit AP-07): PATCH /providers/{id} answers 409 while a running or paused plan uses
    the provider. A start of such a plan landing between the edit's check and its write would
    leave a running plan on a changed provider: the edit holds the providers lock across both, and
    the start takes it for its status write, so the start waits for the edit and goes on after."""
    store = Store(f"sqlite:///{tmp_path / 'edit.db'}")
    store.create_schema()
    tokens = write_tokens(tmp_path / "tokens.yaml")
    settings = make_settings(tmp_path, tokens_file=tmp_path / "tokens.yaml", dashboard_dir=None)
    h = build_harness(
        tmp_path, store, [make_vm(source_id="vm-1", name="web-01")], settings=settings
    )
    plan = make_plan(vm_ids=["vm-1"], default_strategy="cold")
    store.put("plan", plan, expected_version=0)
    await h.orch.validate_plan(plan.id, "alice")
    app = create_app(settings, orchestrator=h.orch)
    admin = {"Authorization": f"Bearer {tokens[Role.admin]}"}
    entered, release = asyncio.Event(), asyncio.Event()
    put = h.orch.db.put

    async def slow_put(kind, model, *args, **kw):
        if kind == "provider" and not entered.is_set():
            entered.set()  # the edit found no running plan; its write waits here
            await release.wait()
        return await put(kind, model, *args, **kw)

    h.orch.db.put = slow_put
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        editing = asyncio.create_task(
            c.patch(
                "/api/v1/providers/src-osp",
                headers=admin,
                json={"endpoint": "https://other-cloud.example/v3"},
            )
        )
        await asyncio.wait_for(entered.wait(), 5)
        starting = asyncio.create_task(h.orch.start_plan(plan.id, "bob"))
        await asyncio.sleep(0.05)  # as far as the start gets meanwhile
        status_meanwhile = store.get("plan", plan.id, Plan).status
        release.set()
        edited, _ = await editing, await starting
    await h.orch.stop()
    assert status_meanwhile == PlanStatus.validated, "the start landed inside the edit"
    assert edited.status_code == 200, edited.text  # the edit came first...
    assert store.get("plan", plan.id, Plan).status == PlanStatus.running  # ...then the start
    store.dispose()


def test_a_plan_turns_extent_tracking_on_and_off(api):
    """SDD §4.2, §28.9 (plan task CE7): extent_tracking is false unless chosen for a source without
    Ceph access (with it: test_create_plan_tracks_extents_by_default_when_source_has_ceph_access),
    round-trips on create and edit (at any time:
    test_extent_tracking_changes_at_any_time_and_keeps_the_status)."""
    body = {
        "name": "tracked",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": [],
    }
    created = api.post("/api/v1/plans", Role.operator, json=body)
    assert created.status_code == 201, created.text
    assert created.json()["extent_tracking"] is False
    plan_id = created.json()["id"]
    on = api.client.patch(
        f"/api/v1/plans/{plan_id}", headers=api.h(Role.operator), json={"extent_tracking": True}
    )
    assert on.status_code == 200 and on.json()["extent_tracking"] is True, on.text
    assert api.get(f"/api/v1/plans/{plan_id}").json()["extent_tracking"] is True
    off = api.client.patch(
        f"/api/v1/plans/{plan_id}", headers=api.h(Role.operator), json={"extent_tracking": False}
    )
    assert off.status_code == 200 and off.json()["extent_tracking"] is False
    tracked = api.post("/api/v1/plans", Role.operator, json={**body, "extent_tracking": True})
    assert tracked.status_code == 201 and tracked.json()["extent_tracking"] is True
    bad = api.post("/api/v1/plans", Role.operator, json={**body, "extent_tracking": "maybe"})
    assert bad.status_code == 422 and "extent_tracking" in bad.json()["error"]["message"]


def test_extent_tracking_is_refused_for_a_vmware_source(api):
    """SDD §28.9: the extents are a Ceph cluster's; a vCenter source has none - 422 on create and
    on edit, naming the field."""
    vcenter = {
        "id": "vc-dc2",
        "name": "vCenter DC2",
        "kind": "vmware",
        "role": "source",
        "endpoint": "https://vcenter.dc2.example/sdk",
    }
    assert api.post("/api/v1/providers", Role.admin, json=vcenter).status_code == 201
    body = {
        "name": "vmware",
        "source_provider_id": "vc-dc2",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": [],
    }
    bad = api.post("/api/v1/plans", Role.operator, json={**body, "extent_tracking": True})
    assert bad.status_code == 422, bad.text
    assert "extent_tracking" in bad.json()["error"]["message"]
    created = api.post("/api/v1/plans", Role.operator, json=body)
    assert created.status_code == 201, created.text
    patched = api.client.patch(
        f"/api/v1/plans/{created.json()['id']}",
        headers=api.h(Role.operator),
        json={"extent_tracking": True},
    )
    assert patched.status_code == 422 and "extent_tracking" in patched.json()["error"]["message"]
    assert api.get(f"/api/v1/plans/{created.json()['id']}").json()["extent_tracking"] is False


@pytest.mark.parametrize("status", [PlanStatus.running, PlanStatus.paused])
def test_extent_tracking_changes_at_any_time_and_keeps_the_status(api, status):
    """SDD §28.9, §12: a body that changes extent_tracking alone is taken while the plan runs or
    is paused with a migration in flight, and keeps the status; any other change still waits for
    draft/validated, and the event names the one field."""
    vm_ids = first_clean_vms(api, n=1)
    body = {
        "name": "switch",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    plan_id = api.post("/api/v1/plans", Role.operator, json=body).json()["id"]
    assert api.post(f"/api/v1/plans/{plan_id}/validate", Role.operator).status_code == 200
    [waiting] = api.store.list("migration", Migration, plan_id=plan_id)
    waiting.phase = Phase.syncing
    api.store.put("migration", waiting)
    plan = api.store.get("plan", plan_id, Plan)
    plan.status = status
    api.store.put("plan", plan)

    def patch(json):
        return api.client.patch(f"/api/v1/plans/{plan_id}", headers=api.h(Role.operator), json=json)

    on = patch({"extent_tracking": True, "name": "switch"})  # a field at its value is no change
    assert on.status_code == 200, on.text
    assert on.json()["extent_tracking"] is True and on.json()["status"] == status
    stored = api.store.get("plan", plan_id, Plan)
    assert stored.extent_tracking is True and stored.status == status
    [event] = [e for e in api.store.events() if e.kind == "plan.updated"]
    assert event.data == {"fields": ["extent_tracking"]}
    refused = patch({"extent_tracking": False, "description": "and something else"})
    assert refused.status_code == 409, refused.text
    assert api.store.get("plan", plan_id, Plan).extent_tracking is True
    off = patch({"extent_tracking": False})
    assert off.status_code == 200 and off.json()["status"] == status, off.text
    assert api.store.get("plan", plan_id, Plan).extent_tracking is False


#: a source cluster's Ceph access as its admin declares it (SDD §4.2, §28.4); synthetic
CEPH_ACCESS = {"fsid": "0b2a0b6c-5e8d-4c21-9f3e-1c0f3b1a2d3e", "monitors": ["mon1.ceph.example"]}


def give_ceph_access(api, provider_id="src-osp", *, key=True):
    """The provider with its Ceph access (SDD §28.4), its key written (`key_updated_at` set, as
    PUT …/ceph-key sets it) or not."""
    provider = api.store.get("provider", provider_id, Provider)
    ceph = CephAccess(**CEPH_ACCESS, key_updated_at=utcnow() if key else None)
    api.store.put("provider", provider.model_copy(update={"ceph": ceph}))


def plan_body(name, source="src-osp", **kw):
    return {
        "name": name,
        "source_provider_id": source,
        "destination_provider_id": "dst-rhoso",
        "vm_ids": [],
        **kw,
    }


def test_create_plan_tracks_extents_by_default_when_source_has_ceph_access(api):
    """SDD §28.9, §28.11 decision 8 (0.5.0: no longer a Technology Preview): a create that omits
    extent_tracking stores true when its OpenStack or RHOSO source declares Ceph access with its
    key written, as the provider is stored at the create; every response carries the bool."""
    give_ceph_access(api)
    created = api.post("/api/v1/plans", Role.operator, json=plan_body("tracked by default"))
    assert created.status_code == 201, created.text
    assert created.json()["extent_tracking"] is True
    plan_id = created.json()["id"]
    assert api.store.get("plan", plan_id, Plan).extent_tracking is True
    assert api.get(f"/api/v1/plans/{plan_id}").json()["extent_tracking"] is True
    assert [p["extent_tracking"] for p in api.get("/api/v1/plans").json()] == [True]
    rhoso = api.store.get("provider", "src-osp", Provider).model_copy(
        update={"id": "src-rhoso", "kind": ProviderKind.rhoso}
    )
    api.store.put("provider", rhoso, expected_version=0)
    from_rhoso = api.post("/api/v1/plans", Role.operator, json=plan_body("rhoso", "src-rhoso"))
    assert from_rhoso.status_code == 201, from_rhoso.text
    assert from_rhoso.json()["extent_tracking"] is True


def test_create_plan_does_not_track_extents_by_default_without_ceph_key(api):
    """SDD §28.9, §28.11 decision 8: without Ceph access, or with an access whose key is not
    written (`ceph.key_updated_at` null), an omitted extent_tracking stores false; an explicit
    true is stored as before (validation says CEPH_ACCESS_MISSING, §9.3)."""
    none = api.post("/api/v1/plans", Role.operator, json=plan_body("no access"))
    assert none.status_code == 201 and none.json()["extent_tracking"] is False, none.text
    give_ceph_access(api, key=False)
    keyless = api.post("/api/v1/plans", Role.operator, json=plan_body("no key"))
    assert keyless.status_code == 201 and keyless.json()["extent_tracking"] is False, keyless.text
    assert api.store.get("plan", keyless.json()["id"], Plan).extent_tracking is False
    chosen = api.post(
        "/api/v1/plans", Role.operator, json=plan_body("chosen", extent_tracking=True)
    )
    assert chosen.status_code == 201 and chosen.json()["extent_tracking"] is True, chosen.text


def test_create_plan_keeps_explicit_extent_tracking_false(api):
    """SDD §28.9: an explicit false is kept on a create whose source would track by default."""
    give_ceph_access(api)
    off = api.post("/api/v1/plans", Role.operator, json=plan_body("off", extent_tracking=False))
    assert off.status_code == 201, off.text
    assert off.json()["extent_tracking"] is False
    assert api.store.get("plan", off.json()["id"], Plan).extent_tracking is False


def test_create_plan_vmware_source_defaults_extent_tracking_false(api):
    """SDD §28.9: a VMware source has no Ceph cluster - an omitted extent_tracking stores false,
    an explicit true is still refused (422)."""
    vcenter = {
        "id": "vc-dc2",
        "name": "vCenter DC2",
        "kind": "vmware",
        "role": "source",
        "endpoint": "https://vcenter.dc2.example/sdk",
    }
    assert api.post("/api/v1/providers", Role.admin, json=vcenter).status_code == 201
    give_ceph_access(api)  # another source's access changes nothing for this one
    created = api.post("/api/v1/plans", Role.operator, json=plan_body("vmware", "vc-dc2"))
    assert created.status_code == 201, created.text
    assert created.json()["extent_tracking"] is False
    bad = api.post(
        "/api/v1/plans", Role.operator, json=plan_body("on", "vc-dc2", extent_tracking=True)
    )
    assert bad.status_code == 422 and "extent_tracking" in bad.json()["error"]["message"]


def test_patch_plan_without_extent_tracking_keeps_value(api):
    """SDD §12, §28.9: the default is a create's alone - an edit that omits extent_tracking keeps
    the plan's value, whatever the source's Ceph access says by then."""
    give_ceph_access(api)
    defaulted = api.post("/api/v1/plans", Role.operator, json=plan_body("defaulted")).json()
    chosen = api.post(
        "/api/v1/plans", Role.operator, json=plan_body("chosen", extent_tracking=False)
    ).json()
    assert (defaulted["extent_tracking"], chosen["extent_tracking"]) == (True, False)

    def edit(plan_id):
        return api.client.patch(
            f"/api/v1/plans/{plan_id}",
            headers=api.h(Role.operator),
            json={"description": "edited"},
        )

    kept_off = edit(chosen["id"])  # the access would track a new plan: this one stays off
    assert kept_off.status_code == 200 and kept_off.json()["extent_tracking"] is False
    give_ceph_access(api, key=False)  # no default for a new plan now: this one stays on
    kept_on = edit(defaulted["id"])
    assert kept_on.status_code == 200 and kept_on.json()["extent_tracking"] is True, kept_on.text
    assert api.store.get("plan", defaulted["id"], Plan).extent_tracking is True
    assert api.store.get("plan", chosen["id"], Plan).extent_tracking is False


def test_plan_create_schema_gives_extent_tracking_no_fixed_default(api):
    """SDD §12, §28.9: the API's document offers PlanCreate's extent_tracking as an optional bool
    without a fixed default - the source decides an omitted one at the create -; a plan as the
    routes return it carries a bool."""
    schemas = api.client.app.openapi()["components"]["schemas"]
    create = schemas["PlanCreate"]
    field = create["properties"]["extent_tracking"]
    assert field["type"] == "boolean" and "default" not in field, field
    assert "extent_tracking" not in create.get("required", [])
    assert "Ceph" in field["description"]
    assert schemas["PlanOut"]["properties"]["extent_tracking"]["type"] == "boolean"


def test_an_edit_that_moves_a_plan_to_other_clouds_drops_its_pre_staged_networks(api):
    """SDD §4.2, §7.2, §12 (lab finding #15): prestaged_networks is server-owned - a body that
    names it is refused - and names networks the plan's pre-staging created in its destination
    project: an edit keeps it, one that changes the plan's providers or projects drops it."""
    vm_ids = first_clean_vms(api, n=1)
    body = {
        "name": "retried",
        "source_provider_id": "src-osp",
        "destination_provider_id": "dst-rhoso",
        "vm_ids": vm_ids,
    }
    plan_id = api.post("/api/v1/plans", Role.operator, json=body).json()["id"]
    other = api.store.get("provider", "dst-rhoso", Provider).model_copy(update={"id": "dst-2"})
    api.store.put("provider", other, expected_version=0)
    stored = api.store.get("plan", plan_id, Plan)
    api.store.put("plan", stored.model_copy(update={"prestaged_networks": ["db-net"]}))
    url = f"/api/v1/plans/{plan_id}"

    def edit(change: dict):
        return api.client.patch(url, headers=api.h(Role.operator), json=change)

    refused = edit({"prestaged_networks": []})
    assert refused.status_code == 422, refused.text
    kept = edit(
        {"description": "fixed the router's gateway", "destination_provider_id": "dst-rhoso"}
    )
    assert kept.status_code == 200, kept.text
    assert kept.json()["prestaged_networks"] == ["db-net"]
    assert api.store.get("plan", plan_id, Plan).prestaged_networks == ["db-net"]
    moved = edit({"destination_provider_id": "dst-2"})
    assert moved.status_code == 200, moved.text
    assert api.store.get("plan", plan_id, Plan).prestaged_networks == []


async def test_a_completed_migrations_rollback_needs_an_approver(tmp_path):
    """SDD §12 (pentest 2026-11-28): a cutover needs an approver, and so does undoing one - the
    rollback of a completed migration deletes the destination server -; an operator's is refused
    (403, audited) and the migration stays completed. Before its cutover an operator rolls back."""
    store = Store(f"sqlite:///{tmp_path / 'rollback.db'}")
    store.create_schema()
    tokens = write_tokens(tmp_path / "tokens.yaml")
    settings = make_settings(tmp_path, tokens_file=tmp_path / "tokens.yaml", dashboard_dir=None)
    vms = [make_vm(source_id="vm-1", name="web-01"), make_vm(source_id="vm-2", name="web-02")]
    h = build_harness(tmp_path, store, vms, settings=settings)
    plan = make_plan(vm_ids=["vm-1", "vm-2"], default_strategy="cold")
    store.put("plan", plan, expected_version=0)
    await h.orch.validate_plan(plan.id, "alice")
    done, running = await h.migrations(plan.id)
    done.phase = Phase.completed
    done.downtime_started_at = utcnow()
    done.downtime_ended_at = utcnow()
    store.put("migration", done)
    running.phase = Phase.failed
    store.put("migration", running)
    app = create_app(settings, orchestrator=h.orch)
    operator = {"Authorization": f"Bearer {tokens[Role.operator]}"}
    approver = {"Authorization": f"Bearer {tokens[Role.approver]}"}
    body = {"reason": "app broken"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        refused = await c.post(
            f"/api/v1/migrations/{done.id}/rollback", headers=operator, json=body
        )
        assert refused.status_code == 403, refused.text
        assert refused.json()["error"]["message"] == (
            "rolling back a completed migration requires the approver role"
        )
        migration = (await c.get(f"/api/v1/migrations/{done.id}", headers=operator)).json()
        assert migration["phase"] == "completed"
        denied = [e for e in store.events(since_seq=0, limit=500) if e.kind == "auth.denied"]
        assert denied and denied[-1].data["required_role"] == "approver"
        allowed = await c.post(
            f"/api/v1/migrations/{running.id}/rollback", headers=operator, json=body
        )
        assert allowed.status_code == 200, allowed.text
        allowed = await c.post(
            f"/api/v1/migrations/{done.id}/rollback", headers=approver, json=body
        )
        assert allowed.status_code == 200, allowed.text
        missing = await c.post("/api/v1/migrations/nope/rollback", headers=operator, json=body)
        assert missing.status_code == 404
    await h.orch.stop()
    store.dispose()
