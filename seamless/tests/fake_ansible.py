"""A fake ``ansible-playbook`` for executor tests.

The script records every invocation (argv, cwd, the vars it received, which secret keys were
present and the secrets file mode) as a JSON line, and simulates the artefacts the os-migrate
playbooks produce: ``workloads.yml`` (export), a pre-staged resource's ``<resource>.yml`` (export,
merged as os-migrate merges it), the per-workload progress ``state_file``, the warm
state file, and the ``clouds.yaml`` that ``prelude_common`` writes into the data dir.

Behaviour is driven by ``ANSIBLE_FAKE_*`` environment variables (passed through by the executor).
"""

from __future__ import annotations

import json
import stat
import sys
import textwrap
from pathlib import Path

KIT_PLAYBOOK = "os_migrate.vmware_migration_kit.migration"

SCRIPT = textwrap.dedent(
    """\
    #!{python}
    import json, os, re, stat, sys, time
    from pathlib import Path
    import yaml

    class Loader(yaml.SafeLoader):
        pass  # like Ansible's loader: a !unsafe scalar is a plain (never templated) string

    Loader.add_constructor("!unsafe", lambda loader, node: loader.construct_scalar(node))

    argv = sys.argv[1:]
    record = {{"argv": argv, "cwd": os.getcwd(), "pid": os.getpid(), "pgid": os.getpgrp(),
              "env_keys": sorted(os.environ)}}
    inventory = argv[argv.index("-i") + 1]
    playbook = argv[argv.index("-i") + 2]
    files = [a[1:] for a in argv if a.startswith("@")]
    record["playbook"] = os.path.basename(playbook) if playbook.endswith(".yml") else playbook
    record["inventory"] = Path(inventory).read_text()
    merged = {{}}
    record["raw"] = {{"inventory.yml": record["inventory"]}}
    for f in files:
        text = Path(f).read_text()
        record["raw"][os.path.basename(f)] = text
        data = yaml.load(text, Loader=Loader) or {{}}
        if os.path.basename(f) == "secrets.yml":
            record["secret_keys"] = sorted(data)
            record["secrets_mode"] = oct(stat.S_IMODE(os.stat(f).st_mode))
            record["dst_cloud_keys"] = sorted((data.get("dst_cloud") or {{}}).keys())
        else:
            record["vars"] = data
        merged.update(data)
    # the port_creation_mode each server of workloads.yml had when the playbook started
    workloads = Path(merged.get("os_migrate_data_dir") or ".") / "workloads.yml"
    if merged.get("os_migrate_data_dir") and workloads.exists():
        resources = (yaml.safe_load(workloads.read_text()) or {{}}).get("resources") or []
        record["port_creation_mode"] = [
            (r.get("_migration_params") or {{}}).get("port_creation_mode")
            for r in resources if r.get("type") == "openstack.compute.Server"]
        # the servers the playbook finds there by name (its workload filter selects among these)
        record["servers"] = [
            (r.get("params") or {{}}).get("name")
            for r in resources if r.get("type") == "openstack.compute.Server"]
    # the run's Ceph files as the playbook finds them (SDD 7.2, 28.4): each one's mode, or None
    record["ceph_files"] = {{}}
    for key in ("os_migrate_warm_ceph_conf", "os_migrate_warm_ceph_keyring"):
        ceph_path = merged.get(key)
        if ceph_path:
            mode = None
            if os.path.exists(ceph_path):
                mode = oct(stat.S_IMODE(os.stat(ceph_path).st_mode))
            record["ceph_files"][os.path.basename(ceph_path)] = mode
    # what decides how Ansible's ssh checks a host's key and shares its connections (SDD 7.2)
    record["env"] = {{key: os.environ.get(key) for key in (
        "ANSIBLE_HOST_KEY_CHECKING", "ANSIBLE_SSH_CONTROL_PATH_DIR", "ANSIBLE_SSH_CONTROL_PATH")}}
    # what the control path directory holds as the playbook starts, and its mode
    control = os.environ.get("ANSIBLE_SSH_CONTROL_PATH_DIR")
    record["control_path_dir"] = (
        [sorted(os.listdir(control)), oct(os.stat(control).st_mode & 0o777)]
        if control and os.path.isdir(control) else None)
    # the run's known_hosts as the playbook finds it (SDD 7.2, 26.4): None when there is none
    known_hosts = merged.get("os_migrate_conversion_host_known_hosts")
    record["known_hosts"] = (
        Path(known_hosts).read_text() if known_hosts and Path(known_hosts).is_file() else None)
    # the names an import finds in its data dir's resources file as it starts (SDD 7.2): a
    # pre-staged resource's import_<r>.yml reads <r>.yml; None when there is no such file
    imported = re.fullmatch(r"import_([a-z_]+)\\.yml", record["playbook"])
    resources_file = (Path(merged["os_migrate_data_dir"]) / (imported.group(1) + ".yml")
                      if imported and merged.get("os_migrate_data_dir") else None)
    record["imports"] = (
        sorted((r.get("params") or {{}}).get("name")
               for r in (yaml.safe_load(resources_file.read_text()) or {{}}).get("resources") or [])
        if resources_file is not None and resources_file.is_file() else None)
    log = Path(os.environ["ANSIBLE_FAKE_LOG"])
    with log.open("a") as fh:
        fh.write(json.dumps(record) + "\\n")

    osm = Path(merged.get("os_migrate_data_dir") or merged.get("os_migrate_vmw_data_dir") or ".")
    osm.mkdir(parents=True, exist_ok=True)
    if os.environ.get("ANSIBLE_FAKE_PRELUDE"):
        # the clouds.yaml prelude_common writes from the run's auth variables (its template)
        clouds = {{side: {{"auth": merged["os_migrate_" + side + "_auth"]}}
                  for side in ("src", "dst") if merged.get("os_migrate_" + side + "_auth")}}
        (osm / "clouds.yaml").write_text(yaml.safe_dump({{"clouds": clouds}}))
    else:
        (osm / "clouds.yaml").write_text("clouds: {{src: {{auth: {{password: leak}}}}}}\\n")
    name = os.environ.get("ANSIBLE_FAKE_VM_NAME", "web-01")
    server_id = os.environ.get("ANSIBLE_FAKE_SERVER_ID", "srv-1")
    # one of several VMs, each its own server - a lab's tenant pairs: ANSIBLE_FAKE_SERVERS maps
    # their names to their ids, and the run's workload filter selects one by its name
    servers = json.loads(os.environ.get("ANSIBLE_FAKE_SERVERS") or "{{}}")
    wanted = [f.get("regex") for f in merged.get("os_migrate_workloads_filter") or []
              if isinstance(f, dict)]
    for candidate, candidate_id in servers.items():
        if any(regex and re.search(regex, candidate) for regex in wanted):
            name, server_id = candidate, candidate_id
            break
    # the volumes the export lists for the server, by Cinder id (the default VM's boot volume)
    volume_ids = [v for v in os.environ.get("ANSIBLE_FAKE_VOLUME_IDS", "vol-1").split(",") if v]
    base = record["playbook"]
    print("PLAY [migrator] ****")
    print("TASK [" + base + "] ****")
    # os-migrate's export of a pre-staged resource (SDD 7.2): ANSIBLE_FAKE_SOURCE_RESOURCES maps a
    # resource to the names the source holds, and export_<r>.yml adds each to the data dir's <r>.yml
    # or replaces its same-named entry there - filesystem.write_or_replace_resource, which never
    # prunes the file, so an entry the source no longer holds stays
    source_resources = json.loads(os.environ.get("ANSIBLE_FAKE_SOURCE_RESOURCES") or "{{}}")
    exported = re.fullmatch(r"export_([a-z_]+)\\.yml", base)
    if exported and exported.group(1) in source_resources:
        resources_file = osm / (exported.group(1) + ".yml")
        doc = (yaml.safe_load(resources_file.read_text()) if resources_file.is_file() else None)
        doc = doc or {{"os_migrate_version": "1.0.5", "resources": []}}
        by_name = {{(r.get("params") or {{}}).get("name"): r for r in doc["resources"]}}
        for item in source_resources[exported.group(1)]:
            by_name[item] = {{"type": "fake." + exported.group(1), "params": {{"name": item}}}}
        doc["resources"] = list(by_name.values())
        resources_file.write_text(yaml.safe_dump(doc))
    report = os.environ.get("ANSIBLE_FAKE_HOSTS_REPORT")
    if base == "deploy_conversion_hosts.yml" and report:
        # the conversion_host role's report of the servers it created and found, written after
        # its server tasks - before what may fail later in the deploy (SDD 6.5)
        folder = osm / "conversion"
        folder.mkdir(mode=0o700, exist_ok=True)
        (folder / "hosts.json").write_text(report)
    if os.environ.get("ANSIBLE_FAKE_HANG_ON") == base:
        # a playbook still running when its step is cancelled
        print("TASK [" + base + " : wait] ****")
        sys.stdout.flush()
        time.sleep(30)
    long_line = int(os.environ.get("ANSIBLE_FAKE_LONG_LINE", "0"))
    if long_line:
        print("ok: [localhost] => " + "x" * long_line)
    sys.stdout.flush()

    if base == "export_workloads.yml":
        doc = {{"os_migrate_version": "1.0.5", "resources": [{{
            "type": "openstack.compute.Server",
            "params": {{
                "name": name,
                "flavor_ref": {{"name": os.environ.get("ANSIBLE_FAKE_FLAVOR", "m1.small"),
                               "project_name": "finance", "domain_name": "Default"}},
                "ports": [{{"params": {{
                    "mac_address": "fa:16:3e:00:00:01",
                    "network_ref": {{"name": "app-net", "project_name": "finance",
                                    "domain_name": "Default"}},
                    "fixed_ips_refs": [{{"ip_address": "10.0.0.5", "subnet_ref": {{
                        "name": "app-subnet", "project_name": "finance",
                        "domain_name": "Default"}}}}]}}}}],
                "volumes": [{{"params": {{"name": "data", "volume_type": "ceph-hdd"}},
                             "_info": {{"id": volume_id}}}} for volume_id in volume_ids],
                "security_group_refs": [{{"name": "default", "project_name": "finance",
                                          "domain_name": "Default"}}],
            }},
            "_info": {{"id": server_id}},
            # the role passes the run's boot_disk_copy, false by default (SDD §6.1)
            "_migration_params": {{"boot_volume_params": {{"volume_type": "ceph-ssd"}},
                                  "boot_disk_copy": bool(merged.get(
                                      "os_migrate_workloads_boot_disk_copy", False))}},
        }}]}}
        if os.environ.get("ANSIBLE_FAKE_PORT_SECURITY_GROUPS"):
            # a collection that records each port's security groups (SDD §6.6)
            for port in doc["resources"][0]["params"]["ports"]:
                port["params"]["security_group_refs"] = [{{"name": "default",
                    "project_name": "finance", "domain_name": "Default"}}]
                port["params"]["is_port_security_enabled"] = True
        floating = os.environ.get("ANSIBLE_FAKE_FLOATING")
        if floating:
            # "{{address}}@{{network}}": a floating IP on the port's 10.0.0.5
            address, network = floating.split("@", 1)
            doc["resources"][0]["params"]["floating_ips"] = [{{"params": {{
                "fixed_ip_address": "10.0.0.5", "floating_ip_address": address,
                "floating_network_ref": {{"name": network, "project_name": "admin",
                                         "domain_name": "Default"}}}}}}]
        twin = os.environ.get("ANSIBLE_FAKE_TWIN_ID")
        if twin:
            # os-migrate exports by name: another server of the project with the same name
            other = json.loads(json.dumps(doc["resources"][0]))
            other["_info"]["id"] = twin
            doc["resources"].append(other)
        (osm / "workloads.yml").write_text(yaml.safe_dump(doc))

    stop_task = {{
        "import_workloads.yml": "os_migrate.os_migrate.import_workloads : Perform workload stop "
                                "if os_migrate_workload_stop_before_migration is true",
        "import_workloads_cutover.yml": "os_migrate.os_migrate.import_workloads_warm : "
                                        "Stop the source server",
    }}.get(base)
    kit_task = ("os_migrate.vmware_migration_kit.import_workloads : "
                "Migrate Guest from Vmware using nbdkit " + name)
    if base == "{kit}" and merged.get("cutover"):
        # kit 2.2.7 has no power-off task: its migrate module powers the VM off inside this one
        # (a Windows guest before the copy, any other after the conversion; review RV26-03)
        stop_task = kit_task
    elif base == "{kit}":
        # a CBT pass runs the same task: no conversion, no power-off (review RV28-06)
        print("TASK [" + kit_task + "] ****")
        print("ok: [localhost]")
        sys.stdout.flush()
    if stop_task and os.environ.get("ANSIBLE_FAKE_FAIL_BEFORE_STOP"):
        # a task before the stop - the kit's checks, its SSH to the conversion host - fails, first
        # hanging this long (a step cancelled meanwhile); review RV34A-02
        print("TASK [" + base + " : Check the source and the conversion host] ****")
        sys.stdout.flush()
        time.sleep(float(os.environ.get("ANSIBLE_FAKE_PRE_HANG", "0")))
        print("fatal: [localhost]: FAILED! => " + os.environ["ANSIBLE_FAKE_FAIL_BEFORE_STOP"])
        sys.exit(2)
    if stop_task:
        print("TASK [" + stop_task + "] ****")
        sys.stdout.flush()
        # the guest shuts down: the task's result line comes this much later
        time.sleep(float(os.environ.get("ANSIBLE_FAKE_STOP_HANG", "0")))
        skipped = os.environ.get("ANSIBLE_FAKE_STOP_SKIPPED")
        print("skipping: [localhost]" if skipped else "ok: [localhost]")
        sys.stdout.flush()
        Path(os.environ.get("ANSIBLE_FAKE_STOP_MARK", "/dev/null")).write_text(str(time.time()))

    if base in ("import_workloads.yml", "import_workloads_precopy.yml",
                "import_workloads_cutover.yml"):
        logs = osm / "workload_logs"
        logs.mkdir(exist_ok=True)
        # named as import_workload_prelim names it (SDD §7.2)
        stem = name.replace("%", "%25").replace("/", "%2F").replace("\\0", "%00")
        (logs / (stem + ".state")).write_text(json.dumps({{"/dev/vda": 50.0, "/dev/vdb": 100.0}}))
        time.sleep(float(os.environ.get("ANSIBLE_FAKE_SLEEP", "0.3")))

    def fake_extents(base, n):
        # what ANSIBLE_FAKE_EXTENTS says the pass used of each disk's extents (SDD 28.5): JSON, or
        # "@FILE" read at each run; a "by_pass" map answers by the pass number, "final" for the
        # cutover's, else "default" - so a lab rehearsal scripts a whole migration's passes
        raw = os.environ.get("ANSIBLE_FAKE_EXTENTS", "{{}}")
        if raw.startswith("@"):
            with open(raw[1:]) as fh:
                raw = fh.read()
        use = json.loads(raw)
        if "by_pass" in use:
            by = use["by_pass"]
            key = "final" if base == "import_workloads_cutover.yml" else str(n)
            return by.get(key, by.get("default", {{}}))
        return use

    if base in ("import_workloads_precopy.yml", "import_workloads_cutover.yml"):
        warm = osm / "workload_warm"
        warm.mkdir(exist_ok=True)
        path = warm / (server_id + ".json")
        state = json.loads(path.read_text()) if path.exists() else {{
            "server_id": server_id, "server_name": name, "transfer_uuid": "t-1",
            "dest_volumes": {{}}, "passes": [], "pending_snapshot": None,
            "destination_server_id": None}}
        n = len(state["passes"]) + 1
        kind = "final" if base == "import_workloads_cutover.yml" else (
            "full" if n == 1 else "delta")
        skipped_pass = bool(os.environ.get("ANSIBLE_FAKE_SKIP_PASS"))  # the role skipped it
        if not skipped_pass:
            state["passes"].append({{"number": n, "kind": kind,
                "started_at": "2026-10-08T10:00:00Z", "ended_at": "2026-10-08T10:05:00Z",
                "bytes_scanned": 1000, "bytes_changed": 1000 // n,
                "bytes_transferred": 900 // n, "duration_s": 300.0 / n,
                # how the pass used each disk's extents, as a test says (SDD 6.3, 28.5)
                "extents": fake_extents(base, n)}})
        if kind == "final" and not skipped_pass:
            state["destination_server_id"] = "dst-" + server_id
        if os.environ.get("ANSIBLE_FAKE_DEST_VOLUMES") and not state["dest_volumes"]:
            # the destination volume the first pass creates for the boot disk, as the warm role
            # records it (warm_migration's dest_volumes, SDD 6.3)
            state["dest_volumes"] = {{"/dev/vda": {{"dest_id": "dst-" + server_id + "-vda",
                "name": "os-migrate-" + server_id, "size": 1, "bootable": True}}}}
        path.write_text(json.dumps(state))
        # the warm role's "Record what the cutover will refuse" (SDD 6.6, 7.2)
        if (base == "import_workloads_precopy.yml" and not skipped_pass
                and not os.environ.get("ANSIBLE_FAKE_NO_REFUSALS_FILE")):
            refusals = json.loads(os.environ.get("ANSIBLE_FAKE_REFUSALS", "[]"))
            (warm / (server_id + ".refusals.json")).write_text(json.dumps(refusals))

    failure = os.environ.get("ANSIBLE_FAKE_FAIL", "")
    if failure and (os.environ.get("ANSIBLE_FAKE_FAIL_ON", base) == base):
        unreachable = os.environ.get("ANSIBLE_FAKE_UNREACHABLE")
        if unreachable:
            # a host Ansible's ssh could not reach, by its inventory name: its message carries
            # what ssh printed (SDD 7.2)
            print("fatal: [" + unreachable + "]: UNREACHABLE! => " + failure)
            sys.exit(4)
        item = os.environ.get("ANSIBLE_FAKE_FAIL_ITEM")
        if item is not None:
            # a loop task's failed item as the default callback prints it - the item whole,
            # then its result -, and the recap after it (SDD 13.4)
            print("failed: [localhost] (item=" + item + ") => " + failure)
            print("PLAY RECAP ****")
            print("localhost : ok=3 changed=0 unreachable=0 failed=1 skipped=0 ignored=0")
            sys.exit(2)
        print("fatal: [localhost]: FAILED! => " + failure)
        sys.exit(2)
    # a successful import/cutover created the destination server (a skipped stop means the
    # role skipped the workload and created nothing)
    created = os.environ.get("ANSIBLE_FAKE_CREATED")
    if created and stop_task and not os.environ.get("ANSIBLE_FAKE_STOP_SKIPPED"):
        with open(created, "a") as fh:
            # the name the playbook gives the server: the kit's own name of the VM (SDD 7.2)
            fh.write(os.environ.get("ANSIBLE_FAKE_CREATED_NAME", name) + "\\n")
    print("PLAY RECAP ****")
    """
)


def install(directory: Path) -> Path:
    """Write the fake script into ``directory`` and return its path."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "ansible-playbook"
    path.write_text(SCRIPT.format(python=sys.executable, kit=KIT_PLAYBOOK))
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
    return path


def read_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
