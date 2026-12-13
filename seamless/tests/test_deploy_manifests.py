"""The Kubernetes overlay replaces what is OpenShift-specific (SDD §17, Security.md C9).

``deploy/kubernetes`` is a kustomize overlay of ``deploy/openshift``. CI renders it and asserts the
result (``.github/workflows/ci.yml``, job manifests); this test reads the overlay's patches so the
control-plane suite catches a regression without kustomize.
"""

from pathlib import Path

import yaml

from seamless_migrate.config import find_repo_root

ROOT = find_repo_root()
OPENSHIFT_NETWORKS = {
    "10.128.0.0/14",
    "172.30.0.0/16",
}  # OpenShift's default pod and service networks
VANILLA_NETWORKS = {
    "10.244.0.0/16",
    "10.96.0.0/12",
}  # kubeadm/kind default pod and service networks


def _overlay() -> dict:
    return yaml.safe_load((ROOT / "deploy" / "kubernetes" / "kustomization.yaml").read_text())


def _ops(policy: str) -> list[dict]:
    """The JSON patch operations the overlay applies to the NetworkPolicy ``policy``."""
    ops: list[dict] = []
    for patch in _overlay()["patches"]:
        target = patch.get("target", {})
        if target.get("kind") == "NetworkPolicy" and target.get("name") == policy:
            ops += yaml.safe_load(patch["patch"])
    return ops


def _value(ops: list[dict], path: str):
    found = [op["value"] for op in ops if op["path"] == path and op["op"] in ("add", "replace")]
    assert found, f"no patch sets {path}"
    return found[-1]


def test_external_egress_excepts_the_cluster_networks_not_openshifts():
    """In-cluster pods stay unreachable on SSH/HTTPS/OpenStack ports (vanilla pod and service
    networks), and OpenShift's ranges — ordinary private addresses elsewhere — are not blocked."""
    excepted = set(
        _value(_ops("seamless-allow-egress-external"), "/spec/egress/0/to/0/ipBlock/except")
    )
    assert VANILLA_NETWORKS <= excepted
    assert "169.254.0.0/16" in excepted  # link-local, cloud metadata endpoints
    assert not excepted & OPENSHIFT_NETWORKS


def test_kube_api_egress_keeps_the_pod_and_service_networks_out():
    """6443 reaches the API server on node addresses, never a pod or a Service of the cluster."""
    excepted = set(
        _value(_ops("seamless-allow-egress-kube-api"), "/spec/egress/0/to/0/ipBlock/except")
    )
    assert VANILLA_NETWORKS <= excepted


def test_postgres_image_is_pinned_by_digest():
    images = {image["name"]: image for image in _overlay()["images"]}
    postgres = images["registry.redhat.io/rhel9/postgresql-16"]
    assert postgres["newName"] == "quay.io/sclorg/postgresql-16-c9s"
    assert postgres.get("digest", "").startswith("sha256:") and len(postgres["digest"]) == 71
    assert "newTag" not in postgres


def _deployment() -> dict:
    manifests = yaml.safe_load_all((ROOT / "deploy" / "openshift" / "deployment.yaml").read_text())
    return next(m for m in manifests if m and m["kind"] == "Deployment")


def test_postgres_gets_a_writable_home_under_its_read_only_root():
    """The SCL image's start script writes ``$HOME/passwd`` and its generated config under
    ``HOME=/var/lib/pgsql`` for every UID (OpenShift's arbitrary one and the overlay's 26): with
    ``readOnlyRootFilesystem`` that path must be an emptyDir, or the database exits 1 on start
    ("/var/lib/pgsql/passwd: Read-only file system"). The data PVC stays nested at
    ``/var/lib/pgsql/data`` (QASuite §14.5 reproduces both with the pinned image)."""
    docs = yaml.safe_load_all(
        (ROOT / "deploy" / "openshift" / "postgres-statefulset.yaml").read_text()
    )
    (sts,) = [d for d in docs if d and d.get("kind") == "StatefulSet"]
    pod = sts["spec"]["template"]["spec"]
    (container,) = [c for c in pod["containers"] if c["name"] == "postgres"]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    mounts = {m["mountPath"]: m["name"] for m in container["volumeMounts"]}
    empty = {v["name"] for v in pod["volumes"] if "emptyDir" in v}
    claims = {t["metadata"]["name"] for t in sts["spec"]["volumeClaimTemplates"]}
    assert mounts.get("/var/lib/pgsql") in empty
    assert mounts.get("/var/lib/pgsql/data") in claims
    for scratch in ("/var/run/postgresql", "/tmp"):
        assert mounts.get(scratch) in empty


def test_the_bundled_postgresql_drops_a_vanished_client_within_a_minute():
    """SDD §17, §25.4, §25.7 (plan task HA6): a control plane cut off from the database loses its
    session locks - a leader's VM-claim lock (§5.4) - within about a minute, not after the
    operating system's two hours: the StatefulSet's server starts with keepalives of 10 s idle,
    then 6 probes 5 s apart (40 s), and ends a transaction the application role left idle after
    10 s. They are the arguments of the image's own start script, which hands them to postgres as
    -c options, so they hold for whichever role the control plane connects as."""
    docs = yaml.safe_load_all(
        (ROOT / "deploy" / "openshift" / "postgres-statefulset.yaml").read_text()
    )
    (sts,) = [d for d in docs if d and d.get("kind") == "StatefulSet"]
    (container,) = [
        c for c in sts["spec"]["template"]["spec"]["containers"] if c["name"] == "postgres"
    ]
    assert "command" not in container  # the image's entrypoint runs its start script
    args = container.get("args", [])
    assert args[:1] == ["run-postgresql"], args
    assert len(args) % 2 == 1 and args[1::2] == ["-c"] * (len(args) // 2), args
    settings = dict(arg.split("=", 1) for arg in args[2::2])
    assert settings == {
        "tcp_keepalives_idle": "10",
        "tcp_keepalives_interval": "5",
        "tcp_keepalives_count": "6",
        "idle_in_transaction_session_timeout": "10s",
    }
    idle, interval, count = (
        int(settings[f"tcp_keepalives_{k}"]) for k in ("idle", "interval", "count")
    )
    assert idle + interval * count <= 60


def test_security_md_describes_the_api_token_the_deployment_mounts():
    """Security.md's secrets rules and hardening table say what deployment.yaml does with the
    control plane's Kubernetes API token: mounted for the dashboard's Secret store (R-15)."""
    mounted = _deployment()["spec"]["template"]["spec"]["automountServiceAccountToken"]
    text = (ROOT / "docs" / "Security.md").read_text(encoding="utf-8")
    [row] = [line for line in text.splitlines() if line.startswith("| Kubernetes API token |")]
    assert f"`automountServiceAccountToken: {str(mounted).lower()}`" in row, row
    if mounted:
        assert "service account has no Kubernetes API token" not in " ".join(text.split())


def _external_tcp_ports() -> set[int]:
    """The TCP ports seamless-allow-egress-external opens towards networks outside the cluster."""
    policies = yaml.safe_load_all(
        (ROOT / "deploy" / "openshift" / "networkpolicy.yaml").read_text(encoding="utf-8")
    )
    external = next(
        p for p in policies if p and p["metadata"]["name"] == "seamless-allow-egress-external"
    )
    return {
        port["port"]
        for rule in external["spec"]["egress"]
        for port in rule.get("ports", [])
        if port.get("protocol", "TCP") == "TCP"
    }


def test_external_egress_reaches_the_services_the_gpu_and_network_cut_over_call():
    """SDD §17 (0.4.0 release review): Placement (the GPU capacity read, §22.3), Heat and Octavia
    (the source's stack and pool reads, §10; the member helper, §8.5) and Designate (the DNS swap,
    §8.4) on their community and RHOSP 17.1 public ports, and an RFC 2136 server's TCP 53 (§8.4): a
    call the policy blocks times out, so a read reports unknown and a cut-over step fails."""
    community = {8778, 8004, 9876, 9001}
    rhosp_public = {13778, 13004, 13876, 13001}
    assert community | rhosp_public | {53} <= _external_tcp_ports()


def test_external_egress_reaches_the_smtp_submission_ports():
    """SDD §17, §24.3 (plan task NT6): the installation's relay on 587 (STARTTLS) or 465 (implicit
    TLS); a port the policy blocks times out, and every email channel's messages would fail."""
    assert {587, 465} <= _external_tcp_ports()


def test_external_egress_reaches_the_verification_ports_the_plan_form_proposes():
    """SDD §17, §7.5: a `tcp:<port>` check the policy blocks times out and fails the verification,
    so auto_rollback would roll back a migration that worked: the dashboard's defaults pass."""
    import re

    policies = yaml.safe_load_all(
        (ROOT / "deploy" / "openshift" / "networkpolicy.yaml").read_text(encoding="utf-8")
    )
    external = next(
        p for p in policies if p and p["metadata"]["name"] == "seamless-allow-egress-external"
    )
    allowed = {
        port["port"]
        for rule in external["spec"]["egress"]
        for port in rule.get("ports", [])
        if port.get("protocol", "TCP") == "TCP"
    }
    form = (ROOT / "dashboard" / "src" / "components" / "PlanCreateDialog.tsx").read_text(
        encoding="utf-8"
    )
    proposed = {
        int(port)
        for field in ("tcpPorts", "windowsTcpPorts")
        for port in re.findall(r"\d+", re.search(rf"{field}: '([^']*)'", form).group(1))
    }
    assert proposed == {22, 3389}
    assert proposed <= allowed, sorted(proposed - allowed)


def test_the_secret_recipe_keeps_the_database_password_off_command_lines():
    """Security.md §7.2: never a secret on a command line (`ps`, /proc and shell history keep
    them). The recipe feeds the database Secret through stdin from the printf builtin."""
    recipe = (ROOT / "deploy" / "openshift" / "secret-example.yaml").read_text(encoding="utf-8")
    lines = [line.lstrip("#").strip() for line in recipe.splitlines() if line.startswith("#")]
    assert not [line for line in lines if "from-literal" in line and "PGPW" in line]
    assert any("--from-env-file=/dev/stdin" in line for line in lines)
    assert any(line.startswith("printf") and "$PGPW" in line for line in lines)


def test_the_control_plane_pod_reaps_the_processes_ansible_leaves():
    """SDD §17: Ansible's ssh ControlPersist masters outlive their playbook and are re-parented
    to PID 1; with a shared process namespace that is the pod's pause process, which reaps them,
    as `init: true` does in Compose - `seamless serve` as PID 1 would leave them as zombies."""
    docs = yaml.safe_load_all((ROOT / "deploy" / "openshift" / "deployment.yaml").read_text())
    (deployment,) = [d for d in docs if d and d.get("kind") == "Deployment"]
    assert deployment["spec"]["template"]["spec"].get("shareProcessNamespace") is True
    compose = yaml.safe_load((ROOT / "deploy" / "compose" / "compose.yaml").read_text())
    assert compose["services"]["seamless"].get("init") is True


def test_the_route_tells_browsers_to_keep_to_https():
    """SDD §17, Security.md R-05: the OpenShift router adds no HSTS by default and the pod serves
    plain HTTP behind the edge Route, so the Route asks for it (at least a year)."""
    import re

    route = yaml.safe_load((ROOT / "deploy" / "openshift" / "route.yaml").read_text())
    hsts = route["metadata"]["annotations"].get("haproxy.router.openshift.io/hsts_header", "")
    age = re.search(r"max-age=(\d+)", hsts)
    assert age and int(age.group(1)) >= 31536000, hsts
    assert route["spec"]["tls"]["insecureEdgeTerminationPolicy"] == "Redirect"


# --- the HA component (SDD §17, §25.7, plan task HA6) ---

HA = ROOT / "deploy" / "openshift" / "ha"
#: the Kubernetes overlay's: the same component with that overlay's pod network
HA_KUBERNETES = ROOT / "deploy" / "kubernetes" / "ha"
#: an overlay's two commented lines, and the same lines as an installation enables the component
HA_COMMENTED = "# components:\n#   - ha\n"
HA_ENABLED = "components:\n  - ha\n"
OPENSHIFT_PODS = "10.128.0.0/14"  # OpenShift's default pod network
VANILLA_PODS = "10.244.0.0/16"  # the kubeadm/kind default the Kubernetes overlay assumes


def _component(path: Path) -> dict:
    component = yaml.safe_load((path / "kustomization.yaml").read_text())
    assert component["kind"] == "Component", path
    return component


def _component_patch(path: Path, kind: str, name: str):
    """The one patch the component at ``path`` applies to ``kind``/``name``: a strategic merge
    patch as its object, a JSON patch as its operations."""
    (patch,) = [
        p["patch"]
        for p in _component(path).get("patches", [])
        if p.get("target", {}).get("kind") == kind and p["target"].get("name") == name
    ]
    return yaml.safe_load(patch)


def _component_object(kind: str, name: str | None = None) -> dict:
    """The one object of ``kind`` - named ``name`` when given - among the HA component's
    resources."""
    (found,) = [
        doc
        for resource in _component(HA)["resources"]
        for doc in yaml.safe_load_all((HA / resource).read_text())
        if doc and doc["kind"] == kind and name in (None, doc["metadata"]["name"])
    ]
    return found


def _trusted_proxies(path: Path) -> str:
    """The FORWARDED_ALLOW_IPS the component at ``path`` gives the control plane."""
    patch = _component_patch(path, "Deployment", "seamless")
    (container,) = patch["spec"]["template"]["spec"]["containers"]
    (env,) = [e for e in container["env"] if e["name"] == "FORWARDED_ALLOW_IPS"]
    return env["value"]


def test_the_ha_component_runs_two_replicas_on_two_nodes():
    """SDD §17, §25.7: the base runs one replica, on any cluster. Each overlay includes the HA
    component by two commented components: lines - the Kubernetes overlay through
    deploy/kubernetes/ha, which includes deploy/openshift/ha -, and the component runs two
    replicas - its replicas field, the count seamless-ctl.sh reads (§17.2) - that a required
    anti-affinity on the host name keeps on two nodes: a drain's evicted replica waits for a node
    without the other, which leads meanwhile."""
    deployment = _deployment()
    assert deployment["spec"]["replicas"] == 1
    for overlay in ("openshift", "kubernetes"):
        text = (ROOT / "deploy" / overlay / "kustomization.yaml").read_text()
        assert "components" not in yaml.safe_load(text), overlay
        assert HA_COMMENTED in text, overlay
        assert yaml.safe_load(text.replace(HA_COMMENTED, HA_ENABLED))["components"] == ["ha"]
    assert _component(HA_KUBERNETES)["components"] == ["../../openshift/ha"]
    assert _component(HA)["replicas"] == [{"name": "seamless", "count": 2}]
    spec = _component_patch(HA, "Deployment", "seamless")["spec"]["template"]["spec"]
    anti = spec["affinity"]["podAntiAffinity"]
    assert list(anti) == ["requiredDuringSchedulingIgnoredDuringExecution"]
    (term,) = anti["requiredDuringSchedulingIgnoredDuringExecution"]
    assert term == {
        "labelSelector": deployment["spec"]["selector"],
        "topologyKey": "kubernetes.io/hostname",
    }


def test_the_ha_component_keeps_recreate_and_a_disruption_budget_of_one():
    """SDD §17, §25.7 (owner decision 6): Recreate, the base's and the component's, ends a
    rollout's old pods before it starts new ones, so one version runs at a time; the budget lets a
    drain evict one replica at a time, and a replica that is not ready never blocks it."""
    deployment = _deployment()
    assert deployment["spec"]["strategy"] == {"type": "Recreate"}
    patch = _component_patch(HA, "Deployment", "seamless")
    assert patch["spec"]["strategy"] == {"type": "Recreate"}
    budget = _component_object("PodDisruptionBudget")
    assert budget["apiVersion"] == "policy/v1"
    assert budget["metadata"]["name"] == "seamless"
    assert budget["spec"] == {
        "maxUnavailable": 1,
        "unhealthyPodEvictionPolicy": "AlwaysAllow",
        "selector": deployment["spec"]["selector"],
    }


def test_the_ha_component_asks_for_a_readwritemany_data_volume():
    """SDD §17, §25.7 (owner decision 5): the new leader reads the run directories the old one
    wrote, from another node - the component asks for the claim the Deployment mounts as
    ReadWriteMany, while the base keeps ReadWriteOnce, which every cluster serves."""
    (pvc,) = [d for d in yaml.safe_load_all((ROOT / "deploy/openshift/pvc.yaml").read_text()) if d]
    assert pvc["metadata"]["name"] == "seamless-data"
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]
    volumes = _deployment()["spec"]["template"]["spec"]["volumes"]
    claims = {
        v["persistentVolumeClaim"]["claimName"] for v in volumes if "persistentVolumeClaim" in v
    }
    assert claims == {"seamless-data"}
    ops = _component_patch(HA, "PersistentVolumeClaim", "seamless-data")
    assert ops == [{"op": "replace", "path": "/spec/accessModes", "value": ["ReadWriteMany"]}]


def test_the_replicas_reach_each_other_on_the_api_port_alone():
    """SDD §17, §25.6, §25.9: a follower relays to the leader's pod on its API port. The
    component's NetworkPolicy lets the control plane's pods reach each other there, in and out,
    and no policy lets them reach each other otherwise: the external egress keeps the pod network
    out. The leader takes the caller from the follower's X-Forwarded-For: FORWARDED_ALLOW_IPS is
    that pod network, OpenShift's and, through deploy/kubernetes/ha, the Kubernetes overlay's."""
    deployment = _deployment()
    pods = deployment["spec"]["selector"]
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    (http,) = [p for p in container["ports"] if p["name"] == "http"]
    config = yaml.safe_load((ROOT / "deploy" / "openshift" / "configmap.yaml").read_text())
    assert str(http["containerPort"]) == config["data"]["SEAMLESS_PORT"]
    api_port = [{"protocol": "TCP", "port": http["containerPort"]}]
    relay = _component_object("NetworkPolicy", "seamless-allow-relay")
    assert relay["spec"]["podSelector"] == pods
    assert sorted(relay["spec"]["policyTypes"]) == ["Egress", "Ingress"]
    assert relay["spec"]["ingress"] == [{"from": [{"podSelector": pods}], "ports": api_port}]
    assert relay["spec"]["egress"] == [{"to": [{"podSelector": pods}], "ports": api_port}]
    base = [
        p
        for p in yaml.safe_load_all((ROOT / "deploy/openshift/networkpolicy.yaml").read_text())
        if p
    ]
    between = [
        policy["metadata"]["name"]
        for policy in [*base, relay]
        if policy["spec"]["podSelector"] == pods
        for rule in policy["spec"].get("ingress", []) + policy["spec"].get("egress", [])
        for peer in rule.get("from", []) + rule.get("to", [])
        if peer.get("podSelector") == pods
    ]
    assert between == ["seamless-allow-relay", "seamless-allow-relay"]
    (external,) = [p for p in base if p["metadata"]["name"] == "seamless-allow-egress-external"]
    assert OPENSHIFT_PODS in external["spec"]["egress"][0]["to"][0]["ipBlock"]["except"]
    vanilla = _value(_ops("seamless-allow-egress-external"), "/spec/egress/0/to/0/ipBlock/except")
    assert VANILLA_PODS in vanilla
    assert _trusted_proxies(HA) == OPENSHIFT_PODS
    assert _trusted_proxies(HA_KUBERNETES) == VANILLA_PODS


#: the HA component's NetworkPolicy for the monitoring stack's scrape of each replica (SDD §17, §18)
SCRAPE = "seamless-allow-ingress-from-monitoring"
#: the namespace whose Prometheus scrapes it: OpenShift's monitoring of user-defined projects, and
#: the Kubernetes overlay's default, kube-prometheus's - never OpenShift's platform monitoring
USER_WORKLOAD_MONITORING = "openshift-user-workload-monitoring"
VANILLA_MONITORING = "monitoring"


def _from_namespace(name: str) -> list[dict]:
    """A NetworkPolicy peer list: the pods of the namespace named ``name``, by the name the API
    server gives every namespace as its label."""
    return [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": name}}}]


def test_the_monitoring_stack_scrapes_each_replica_on_the_api_port_alone():
    """SDD §17, §18, §25.7, §25.9 (the owner's decisions of 2026-10-30): a scrape through the Route
    reaches one replica at random, so seamless_leader would alternate. The HA component lets the
    cluster's monitoring stack reach each replica's API port, ingress alone and no other port, from
    one namespace named by the label the API server sets: OpenShift's user-workload monitoring -
    never the platform's openshift-monitoring - and, through deploy/kubernetes/ha's patch, the
    Kubernetes overlay's monitoring. Without the component nothing admits it: the policy is the
    component's alone, and no base policy names a monitoring namespace."""
    deployment = _deployment()
    pods = deployment["spec"]["selector"]
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    (http,) = [p for p in container["ports"] if p["name"] == "http"]
    api_port = [{"protocol": "TCP", "port": http["containerPort"]}]
    scrape = _component_object("NetworkPolicy", SCRAPE)
    assert scrape["spec"]["podSelector"] == pods
    assert scrape["spec"]["policyTypes"] == ["Ingress"] and "egress" not in scrape["spec"]
    (rule,) = scrape["spec"]["ingress"]
    assert rule == {"from": _from_namespace(USER_WORKLOAD_MONITORING), "ports": api_port}
    ops = _component_patch(HA_KUBERNETES, "NetworkPolicy", SCRAPE)
    assert [op["path"] for op in ops] == ["/spec/ingress/0/from"]
    assert _value(ops, "/spec/ingress/0/from") == _from_namespace(VANILLA_MONITORING)
    # the component's alone: the overlays list it only by their commented components: lines
    defined = sorted(
        str(path.relative_to(ROOT))
        for path in (ROOT / "deploy").rglob("*.yaml")
        for doc in yaml.safe_load_all(path.read_text())
        if doc and doc.get("kind") == "NetworkPolicy" and doc["metadata"]["name"] == SCRAPE
    )
    assert defined == ["deploy/openshift/ha/networkpolicy.yaml"]
    base = [
        p
        for p in yaml.safe_load_all((ROOT / "deploy/openshift/networkpolicy.yaml").read_text())
        if p
    ]
    admitted = {
        peer["namespaceSelector"]["matchLabels"].get("kubernetes.io/metadata.name")
        for policy in base
        for rule in policy["spec"].get("ingress", [])
        for peer in rule.get("from", [])
        if "namespaceSelector" in peer
    }
    monitoring = {USER_WORKLOAD_MONITORING, VANILLA_MONITORING, "openshift-monitoring"}
    assert not admitted & monitoring, admitted


def _compose_files(**make_vars: str) -> list[str]:
    """The Compose files `make seamless-up` passes for these Make variables (a dry run)."""
    import re
    import subprocess

    args = ["make", "-n", "--no-print-directory", "seamless-up"]
    args += [f"{name}={value}" for name, value in make_vars.items()]
    out = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, check=True).stdout
    line = next(ln for ln in out.splitlines() if " up -d " in ln)
    return [Path(f).name for f in re.findall(r" -f (\S+)", line)]


def test_a_linux_docker_engine_maps_host_docker_internal_to_the_host():
    """SDD §17.1: only a Linux machine's own Docker Engine gets compose.linux-host.yaml; on Colima
    and Docker Desktop the name already reaches the developer's machine (host-gateway would be
    their VM)."""
    override = "compose.linux-host.yaml"
    linux = dict(SEAMLESS_HOST_OS="Linux", SEAMLESS_DOCKER_CONTEXT="default")
    assert override in _compose_files(**linux)
    assert override not in _compose_files(**{**linux, "SEAMLESS_DOCKER_CONTEXT": "colima-x"})
    assert override not in _compose_files(**{**linux, "SEAMLESS_HOST_OS": "Darwin"})
    assert override not in _compose_files(**{**linux, "SEAMLESS_ENGINE": "podman"})
    mapped = yaml.safe_load((ROOT / "deploy" / "compose" / override).read_text())
    hosts = mapped["services"]["seamless"]["extra_hosts"]
    assert hosts == ["host.docker.internal:host-gateway"]


# --- a Linux host's own Docker Engine, with no Colima (SDD §17.1; the owner, 2026-10-16) ---


def _clean_env(path: str | None = None) -> dict[str, str]:
    """The test's environment without what would steer the targets (SEAMLESS_*, DOCKER_*)."""
    import os

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("SEAMLESS_", "DOCKER_", "COMPOSE_", "MAKE"))
    }
    if path is not None:
        env["PATH"] = path
    return env


def _dry_run(target: str, **make_vars: str) -> str:
    """`make -n target` with these Make variables and a clean environment."""
    import shutil
    import subprocess

    make = shutil.which("make")
    assert make, "make is not installed"
    args = [make, "-n", "--no-print-directory", target]
    args += [f"{name}={value}" for name, value in make_vars.items()]
    return subprocess.run(
        args, cwd=ROOT, env=_clean_env(), capture_output=True, text=True, check=True
    ).stdout


def _up_line(**make_vars: str) -> str:
    out = _dry_run("seamless-up", **make_vars)
    return next(line for line in out.splitlines() if " up -d " in line)


def test_a_linux_host_runs_the_stack_on_its_own_docker_engine():
    """SDD §17.1: on Linux the targets use the machine's own Docker Engine with no variable (the
    context `default`, DOCKER_HOST honoured for a rootless engine, host.docker.internal mapped); on
    macOS they keep to colima-seamless with DOCKER_HOST unset; an explicit context wins."""
    linux = _up_line(SEAMLESS_HOST_OS="Linux")
    assert "docker --context default " in linux
    assert "-u DOCKER_HOST" not in linux
    assert "compose.linux-host.yaml" in linux
    mac = _up_line(SEAMLESS_HOST_OS="Darwin")
    assert "docker --context colima-seamless " in mac
    assert "-u DOCKER_HOST" in mac
    assert "compose.linux-host.yaml" not in mac
    remote = _up_line(SEAMLESS_HOST_OS="Linux", SEAMLESS_DOCKER_CONTEXT="lab-remote")
    assert "docker --context lab-remote " in remote
    assert "-u DOCKER_HOST" in remote
    assert "compose.linux-host.yaml" not in remote


def test_the_host_decides_the_engine_when_no_variable_says_so(tmp_path):
    """SDD §17.1: with neither SEAMLESS_HOST_OS nor SEAMLESS_DOCKER_CONTEXT set, the targets ask
    `uname -s` - this machine's own engine on Linux, the Colima profile's context on macOS - so a
    Linux host needs no variable at all."""
    import os
    import shutil
    import subprocess

    make = shutil.which("make")
    assert make, "make is not installed"
    for host_os, context in (("Linux", "default"), ("Darwin", "colima-seamless")):
        fakebin = tmp_path / host_os
        fakebin.mkdir()
        (fakebin / "uname").write_text(f"#!/bin/sh\necho {host_os}\n")
        (fakebin / "uname").chmod(0o755)
        out = subprocess.run(
            [make, "-n", "--no-print-directory", "seamless-up"],
            cwd=ROOT,
            env=_clean_env(path=f"{fakebin}:{os.environ['PATH']}"),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        up = next(line for line in out.splitlines() if " up -d " in line)
        assert f"docker --context {context} " in up, (host_os, up)


def test_seamless_colima_up_on_linux_says_that_colima_is_not_needed():
    """SDD §17.1: on a Linux machine's own engine, seamless-colima-up starts nothing; on macOS it
    starts the dedicated profile without activating its context."""
    linux = _dry_run("seamless-colima-up", SEAMLESS_HOST_OS="Linux")
    assert "colima start" not in linux
    assert "Colima is not needed on Linux" in linux
    mac = _dry_run("seamless-colima-up", SEAMLESS_HOST_OS="Darwin")
    assert "colima start seamless --activate=false" in mac


_FAKE_DOCKER = """#!/bin/bash
# a docker CLI for the tests: answers what seamless-check-context asks
case " $* " in
  *" compose version --short "*) [ -n "${FAKE_COMPOSE:-}" ] && echo "$FAKE_COMPOSE" ;;
  *" context inspect "*) [ "${FAKE_CONTEXT:-found}" = found ] ;;
  *" info "*) [ "${FAKE_ENGINE:-up}" = up ] ;;
  *) exit 0 ;;
esac
"""


def _tools(tmp_path: Path) -> Path:
    """A bin directory holding only the tools the Makefile reads at parse time and its check recipe
    runs - never a real docker, wherever this machine keeps one (CI's runner: /usr/bin/docker)."""
    import shutil

    tools = tmp_path / "tools"
    if not tools.exists():
        tools.mkdir()
        for name in ("sh", "bash", "env", "grep", "sed", "awk", "uname", "cat", "head", "tr"):
            found = shutil.which(name)
            if found:
                (tools / name).symlink_to(found)
    return tools


def _check_context(tmp_path: Path, host_os: str, docker: bool = True, **fake: str):
    """Run `make seamless-check-context` for real, with a fake docker (or none) on PATH."""
    import shutil
    import subprocess

    fakebin = tmp_path / "bin"
    fakebin.mkdir(exist_ok=True)
    (fakebin / "docker").unlink(missing_ok=True)
    if docker:
        (fakebin / "docker").write_text(_FAKE_DOCKER)
        (fakebin / "docker").chmod(0o755)
    env = _clean_env(path=f"{fakebin}:{_tools(tmp_path)}")
    env.update(fake)
    make = shutil.which("make")
    assert make, "make is not installed"
    return subprocess.run(
        [make, "--no-print-directory", "seamless-check-context", f"SEAMLESS_HOST_OS={host_os}"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_docker_checks_say_how_to_fix_the_host_they_run_on(tmp_path):
    """SDD §17.1: the targets check that Docker answers and that its Compose plugin is v2.20+
    (depends_on.required), and word the fix for the host: systemctl and the docker group on Linux,
    the Colima profile on macOS."""
    missing = _check_context(tmp_path, "Linux", docker=False)
    assert missing.returncode != 0
    assert "install Docker Engine" in missing.stdout
    assert "https://download.docker.com/linux/rhel/docker-ce.repo" in missing.stdout
    down = _check_context(tmp_path, "Linux", FAKE_ENGINE="down", FAKE_COMPOSE="2.29.7")
    assert down.returncode != 0
    assert "sudo systemctl enable --now docker" in down.stdout
    assert "docker group" in down.stdout
    assert "colima" not in down.stdout.lower()
    mac = _check_context(tmp_path, "Darwin", FAKE_ENGINE="down", FAKE_COMPOSE="2.29.7")
    assert mac.returncode != 0
    assert "make seamless-colima-up" in mac.stdout
    no_compose = _check_context(tmp_path, "Linux", FAKE_COMPOSE="")
    assert no_compose.returncode != 0
    assert "docker-compose-plugin" in no_compose.stdout
    old = _check_context(tmp_path, "Linux", FAKE_COMPOSE="2.19.1")
    assert old.returncode != 0
    assert "older than 2.20" in old.stdout
    for version in ("2.20.0", "v2.29.7", "2.40.3-desktop.1", "10.0.1"):
        ok = _check_context(tmp_path, "Linux", FAKE_COMPOSE=version)
        assert ok.returncode == 0, (version, ok.stdout, ok.stderr)


def _init_next_steps(tmp_path: Path, host_os: str, host_port: str | None = None) -> str:
    """What scripts/compose-init.sh tells to do next on this host (its stderr; the token goes to
    stdout and is never read here). It writes into a scratch directory, never the checkout. With a
    host port, the port is kept in .env as an operator sets it by hand, and the script runs
    again."""
    import subprocess

    fakebin = tmp_path / f"bin-{host_os}"
    fakebin.mkdir()
    (fakebin / "uname").write_text(f"#!/bin/sh\necho {host_os}\n")
    (fakebin / "uname").chmod(0o755)
    target = tmp_path / f"compose-{host_os}"
    target.mkdir()

    def init() -> str:
        return subprocess.run(
            ["bash", str(ROOT / "scripts" / "compose-init.sh"), "--dir", str(target)],
            env=_clean_env(path=f"{fakebin}:/usr/bin:/bin"),
            capture_output=True,
            text=True,
            check=True,
        ).stderr

    err = init()
    if host_port is not None:
        with (target / ".env").open("a", encoding="utf-8") as env_file:
            env_file.write(f"SEAMLESS_HOST_PORT={host_port}\n")
        err = init()
    return err[err.index("Next steps") :]


def test_compose_init_names_the_next_steps_of_the_host_it_runs_on(tmp_path):
    """SDD §17.1: on Linux there is no Colima to start and no `open`; the dashboard is reached on
    the host's loopback, through an SSH tunnel from a workstation."""
    linux = _init_next_steps(tmp_path, "Linux")
    assert "make seamless-up" in linux
    assert "colima" not in linux.lower()
    assert "open http" not in linux
    assert "ssh -L 8080:127.0.0.1:8080" in linux
    mac = _init_next_steps(tmp_path, "Darwin")
    assert "make seamless-colima-up" in mac
    assert "open http://127.0.0.1:8080/" in mac


def test_compose_init_names_the_port_the_stack_listens_on(tmp_path):
    """SDD §17.1: a SEAMLESS_HOST_PORT kept in .env is the port of every next step - the health
    check and both ends of the SSH tunnel on Linux, the browser on macOS."""
    linux = _init_next_steps(tmp_path, "Linux", host_port="18089")
    assert "curl -fsS http://127.0.0.1:18089/api/v1/health" in linux
    assert "ssh -L 18089:127.0.0.1:18089 " in linux
    assert "browse to http://127.0.0.1:18089/" in linux
    assert "8080" not in linux
    mac = _init_next_steps(tmp_path, "Darwin", host_port="18089")
    assert "open http://127.0.0.1:18089/" in mac


def test_the_docker_checks_name_the_fix_for_a_missing_context_and_for_macos(tmp_path):
    """SDD §17.1: the other hints of the checks - a context that does not exist (the Colima
    profile's on macOS; a named one on Linux, which can be left unset for the machine's own
    engine), a named context whose engine does not answer, and the macOS install lines."""
    compose = {"FAKE_COMPOSE": "2.29.7"}
    gone_mac = _check_context(tmp_path, "Darwin", FAKE_CONTEXT="missing", **compose)
    assert gone_mac.returncode != 0
    assert (
        "Docker context 'colima-seamless' not found. Run: make seamless-colima-up"
        in gone_mac.stdout
    )
    named = {"SEAMLESS_DOCKER_CONTEXT": "lab-remote", **compose}
    gone_named = _check_context(tmp_path, "Linux", FAKE_CONTEXT="missing", **named)
    assert gone_named.returncode != 0
    assert "Docker context 'lab-remote' not found. Create it, or leave" in gone_named.stdout
    assert "SEAMLESS_DOCKER_CONTEXT unset to use this machine's own engine" in gone_named.stdout
    named_down = _check_context(tmp_path, "Linux", FAKE_ENGINE="down", **named)
    assert named_down.returncode != 0
    assert "Docker context 'lab-remote' does not answer: start its engine" in named_down.stdout
    assert "systemctl" not in named_down.stdout
    assert "colima" not in named_down.stdout.lower()
    no_docker_mac = _check_context(tmp_path, "Darwin", docker=False)
    assert no_docker_mac.returncode != 0
    assert "docker not found: brew install colima docker docker-compose" in no_docker_mac.stdout
    no_compose_mac = _check_context(tmp_path, "Darwin", FAKE_COMPOSE="")
    assert no_compose_mac.returncode != 0
    assert "Compose plugin v2.20+: brew install docker-compose" in no_compose_mac.stdout


# --- the optional backup overlay (SDD §17, Security.md §12 "restore-tested", audit D-06) ---

BACKUP = ROOT / "deploy" / "openshift" / "backup"


def _backup_docs(name: str) -> list[dict]:
    return [doc for doc in yaml.safe_load_all((BACKUP / name).read_text()) if doc]


def _backup_pod() -> dict:
    (cron,) = _backup_docs("cronjob.yaml")
    assert cron["kind"] == "CronJob"
    return cron["spec"]["jobTemplate"]["spec"]["template"]


def test_backup_cronjob_dumps_the_database_under_its_secret_and_the_restricted_context():
    """One nightly pg_dump of the system of record into its own PVC, with the database's credentials
    from the seamless-db Secret and the security context every workload of the namespace runs under
    (restricted PSA): never as root, read-only root, no capabilities, no SA token."""
    (cron,) = _backup_docs("cronjob.yaml")
    assert cron["spec"]["concurrencyPolicy"] == "Forbid"
    assert cron["spec"]["schedule"].count(" ") == 4
    pod = _backup_pod()["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    (container,) = pod["containers"]
    context = container["securityContext"]
    assert context["readOnlyRootFilesystem"] is True
    assert context["allowPrivilegeEscalation"] is False
    assert context["capabilities"] == {"drop": ["ALL"]}
    assert container["resources"]["limits"]
    refs = {
        env["name"]: env["valueFrom"]["secretKeyRef"]
        for env in container["env"]
        if "valueFrom" in env
    }
    assert {ref["name"] for ref in refs.values()} == {"seamless-db"}
    keys = {"POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"}
    assert {ref["key"] for ref in refs.values()} == keys
    script = container["args"][0]
    assert "pg_dump" in script and "-Fc" in script and "BACKUP_KEEP_DAYS" in script
    claims = {
        v["persistentVolumeClaim"]["claimName"]
        for v in pod["volumes"]
        if "persistentVolumeClaim" in v
    }
    assert claims == {"seamless-backups"}
    (pvc,) = _backup_docs("pvc.yaml")
    assert pvc["kind"] == "PersistentVolumeClaim" and pvc["metadata"]["name"] == "seamless-backups"


def test_backup_pods_are_admitted_by_their_own_network_policies():
    """default-deny-all covers every pod of the namespace, and the database admits the control plane
    only (seamless-postgres-allow-from-seamless): the overlay carries the egress rule of the backup
    pods and the database's ingress rule for them, matched by the CronJob template's pod label."""
    label = _backup_pod()["metadata"]["labels"]["app.kubernetes.io/name"]
    policies = _backup_docs("networkpolicy.yaml")
    egress = [p for p in policies if p["spec"]["policyTypes"] == ["Egress"]]
    ingress = [p for p in policies if p["spec"]["policyTypes"] == ["Ingress"]]
    assert len(egress) == 1 and len(ingress) == 1
    assert egress[0]["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/name"] == label
    (rule,) = egress[0]["spec"]["egress"]
    postgres = {"app.kubernetes.io/name": "seamless-postgres"}
    assert rule["to"][0]["podSelector"]["matchLabels"] == postgres
    assert rule["ports"] == [{"protocol": "TCP", "port": 5432}]
    assert ingress[0]["spec"]["podSelector"]["matchLabels"] == postgres
    (rule,) = ingress[0]["spec"]["ingress"]
    assert rule["from"][0]["podSelector"]["matchLabels"]["app.kubernetes.io/name"] == label
    kustomization = yaml.safe_load((BACKUP / "kustomization.yaml").read_text())
    assert sorted(kustomization["resources"]) == ["cronjob.yaml", "networkpolicy.yaml", "pvc.yaml"]
    assert kustomization["namespace"] == "seamless-migrate"


def test_backup_runbook_names_the_restore_order_and_the_drill():
    """Security.md §12 asks for restore-tested backups: the README beside the overlay is the
    runbook, and restore-job.yaml the one-off restore it describes."""
    text = (BACKUP / "README.md").read_text()
    for needle in ("pg_restore", "restore-job.yaml", "seamless-data", "drill", "Secrets"):
        assert needle in text, needle
    (job,) = _backup_docs("restore-job.yaml")
    assert job["kind"] == "Job"
    (container,) = job["spec"]["template"]["spec"]["containers"]
    assert "pg_restore" in container["args"][0]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True


def test_the_configmap_names_every_port_the_external_egress_opens():
    """SDD §9.3, §15.1, §17 (lab finding #20 of 2026-12-13): SEAMLESS_VERIFY_EGRESS_PORTS is each
    TCP port seamless-allow-egress-external opens - to the migrated VMs too, so a verification
    check reaches them on those alone -, once: validation warns of a check on any other, which
    would time out and fail the verification. The Kubernetes overlay keeps both."""
    config = yaml.safe_load((ROOT / "deploy" / "openshift" / "configmap.yaml").read_text())
    (policy,) = [
        p
        for p in yaml.safe_load_all((ROOT / "deploy/openshift/networkpolicy.yaml").read_text())
        if p and p["metadata"]["name"] == "seamless-allow-egress-external"
    ]
    opened = [
        port["port"]
        for rule in policy["spec"]["egress"]
        for port in rule["ports"]
        if port["protocol"] == "TCP"
    ]
    configured = [int(p) for p in config["data"]["SEAMLESS_VERIFY_EGRESS_PORTS"].split(",")]
    assert sorted(configured) == sorted(set(opened)) and len(configured) == len(set(configured))
    assert {22, 443, 3389} <= set(configured)
