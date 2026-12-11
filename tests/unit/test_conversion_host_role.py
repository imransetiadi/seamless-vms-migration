from __future__ import absolute_import, division, print_function

__metaclass__ = type

import base64
import json
import os
import shlex
import subprocess
import sys

import pytest
import yaml

from ansible_collections.os_migrate.os_migrate.tests.unit import local_sshd

ROLE = os.path.abspath(
    os.path.join(os.path.dirname(__file__), os.pardir, os.pardir, "roles", "conversion_host")
)


def load(*parts):
    with open(os.path.join(ROLE, *parts), encoding="utf-8") as f:
        return yaml.safe_load(f)


def test_security_group_rules_use_the_configurable_source_prefix():
    rules = [
        task["os_migrate.os_migrate.security_group_rule"]
        for task in load("tasks", "main.yml")
        if "os_migrate.os_migrate.security_group_rule" in task
    ]

    assert {rule["protocol"] for rule in rules} == {"tcp", "icmp"}
    for rule in rules:
        assert rule["remote_ip_prefix"] == "{{ os_migrate_conversion_secgroup_remote_ip_prefix }}"
    # Backward compatible default.
    assert load("defaults", "main.yml")["os_migrate_conversion_secgroup_remote_ip_prefix"] == "0.0.0.0/0"


def test_the_keypair_task_takes_its_state_from_each_side():
    """Seamless Migrate SDD 7.2 (issue #112): the role's keypair task takes its state from
    os_migrate_conversion_keypair_state, present unless set - openstack.cloud's keypair then
    refuses a name that holds another key -, and deploy_conversion_hosts.yml passes each side's
    own os_migrate_{src,dst}_conversion_keypair_state, as it passes the keypair's name: a
    re-keyed side's keypair is replaced, the other side's left alone."""
    [keypair] = [
        task["os_migrate.os_migrate.keypair"]
        for task in load("tasks", "main.yml")
        if "os_migrate.os_migrate.keypair" in task
    ]
    assert keypair["state"] == "{{ os_migrate_conversion_keypair_state | default('present') }}"

    path = os.path.join(ROLE, os.pardir, os.pardir, "playbooks", "deploy_conversion_hosts.yml")
    with open(path, encoding="utf-8") as f:
        plays = yaml.safe_load(f)
    deploys = {}
    for play in plays:
        for task in play.get("tasks", []):
            include = task.get("ansible.builtin.include_role") or {}
            if include.get("name") == "os_migrate.os_migrate.conversion_host" and "tasks_from" not in include:
                deploys[task["vars"]["os_migrate_conversion_cloud"]] = task["vars"]
    assert sorted(deploys) == ["dst", "src"]
    for side, variables in deploys.items():
        assert variables["os_migrate_conversion_keypair_state"] == (
            "{{ os_migrate_%s_conversion_keypair_state | default('present') }}" % side
        )
        assert variables["os_migrate_conversion_keypair_name"] == (
            "{{ os_migrate_%s_conversion_keypair_name | default('os_migrate_conv') }}" % side
        )


# --- the inventory's pinned conversion hosts (Seamless Migrate SDD 6.5, 26.4; plan task ST3) ------

ANSIBLE_PLAYBOOK = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
needs_ansible_playbook = pytest.mark.skipif(
    not os.path.exists(ANSIBLE_PLAYBOOK), reason="needs ansible-playbook next to python"
)
needs_sshd = pytest.mark.skipif(
    local_sshd.SSHD is None, reason="needs an sshd binary (openssh-server): SDD 26.9's real ssh"
)

#: the conversion host lookup, stubbed: every name is a server at 127.0.0.1
SERVER_INFO = """#!/usr/bin/python
# WANT_JSON
import json
import sys

with open(sys.argv[1]) as f:
    name = json.load(f)["server"].rstrip("*")
print(json.dumps({"changed": False, "servers": [
    {"id": "server-" + name, "name": name, "status": "ACTIVE", "access_ipv4": "127.0.0.1"}]}))
"""

#: conv_host_inventory.yml adds each side's host; then each host reports what the inventory gave
#: it and, when asked, what ssh did with a command over Ansible's ssh connection
INVENTORY_PLAYBOOK = """---
- name: Add the conversion hosts
  hosts: localhost
  gather_facts: false
  tasks:
    - name: Add each side's conversion host
      ansible.builtin.include_tasks: "{{ tasks_file }}"
      vars:
        inventory_name: "{{ item.alias }}"
        inventory_group: "{{ item.group }}"
        os_migrate_conversion_host_name: "{{ item.name }}"
        os_migrate_conversion_cloud: "{{ item.cloud }}"
      loop:
        - {alias: os_migrate_conv_src, group: conversion_hosts_src, name: conv-src, cloud: src}
        - {alias: os_migrate_conv_dst, group: conversion_hosts_dst, name: conv-dst, cloud: dst}

- name: Reach each conversion host
  hosts: conversion_hosts
  gather_facts: false
  ignore_unreachable: true
  tasks:
    - name: Run a command over ssh
      ansible.builtin.raw: echo connected
      register: reached
      when: reach | bool
    - name: Report the host's ssh arguments and what ssh did
      ansible.builtin.copy:
        dest: "{{ report_dir }}/{{ inventory_hostname }}.json"
        mode: "0600"
        content: "{{ {'common_args': ansible_ssh_common_args | default(None),
                      'extra_args': ansible_ssh_extra_args | default(None),
                      'host_key_checking': ansible_ssh_host_key_checking | default(None),
                      'reached': reached | default(None)} | to_json }}"
      delegate_to: localhost
"""


def playbook_env(run_dir, collections):
    """The environment of an ansible-playbook the tests run under ``run_dir``: a home of its own,
    the modules of ``collections`` alone, and Ansible's own host key checking off."""
    home = os.path.join(run_dir, "home")
    return dict(
        os.environ,
        HOME=home,
        ANSIBLE_HOME=os.path.join(home, ".ansible"),
        ANSIBLE_LOCAL_TEMP=os.path.join(home, "tmp"),
        ANSIBLE_COLLECTIONS_PATH=collections,
        ANSIBLE_COLLECTIONS_SCAN_SYS_PATH="false",
        ANSIBLE_HOST_KEY_CHECKING="False",
        ANSIBLE_SSH_ARGS="-o ControlMaster=no",  # no master connection outlives the run
        ANSIBLE_NOCOLOR="1",
        ANSIBLE_RETRY_FILES_ENABLED="false",
    )


def run_inventory(root, name, reach=False, **variables):
    """Run INVENTORY_PLAYBOOK under ``root/name`` with the role's conv_host_inventory.yml and the
    stub lookup; returns (exit status, output, {host: report}). Ansible's own host key checking
    is off, as Seamless's runs have it while SEAMLESS_ANSIBLE_HOST_KEY_CHECKING is false: only
    the inventory's own settings can check a key."""
    collections = os.path.join(root, "collections")
    modules = os.path.join(collections, "ansible_collections", "os_migrate", "os_migrate", "plugins", "modules")
    if not os.path.isdir(modules):
        os.makedirs(modules)
        with open(os.path.join(modules, "server_info.py"), "w") as f:
            f.write(SERVER_INFO)
    run_dir = os.path.join(root, name)
    reports = os.path.join(run_dir, "reports")
    os.makedirs(reports)
    with open(os.path.join(run_dir, "inventory"), "w") as f:
        f.write("localhost ansible_connection=local ansible_python_interpreter=%s\n" % sys.executable)
    with open(os.path.join(run_dir, "play.yml"), "w") as f:
        f.write(INVENTORY_PLAYBOOK)
    extra = dict(
        tasks_file=os.path.join(ROLE, "tasks", "conv_host_inventory.yml"),
        report_dir=reports,
        reach=reach,
        **variables
    )
    with open(os.path.join(run_dir, "vars.json"), "w") as f:
        json.dump(extra, f)
    run = subprocess.run(
        [ANSIBLE_PLAYBOOK, "-i", os.path.join(run_dir, "inventory"), os.path.join(run_dir, "play.yml"),
         "-e", "@" + os.path.join(run_dir, "vars.json")],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        universal_newlines=True, env=playbook_env(run_dir, collections), timeout=300, check=False,
    )
    found = {}
    for host in sorted(os.listdir(reports)):
        with open(os.path.join(reports, host)) as f:
            found[host[: -len(".json")]] = json.load(f)
    return run.returncode, run.stdout, found


def options_of(common_args):
    """The -o options of an ansible_ssh_common_args string, split as Ansible splits it."""
    assert isinstance(common_args, str), "no common arguments: %r" % (common_args,)
    words = shlex.split(common_args)
    assert words[::2] == ["-o"] * (len(words) // 2) and len(words) % 2 == 0, words
    return dict(word.split("=", 1) for word in words[1::2])


@needs_ansible_playbook
@needs_sshd
def test_the_inventory_pins_the_host_through_its_common_args(tmp_path):
    """Seamless Migrate SDD 6.5, 26.4 (plan task ST3): with os_migrate_conversion_host_known_hosts,
    conv_host_inventory.yml gives each conversion host the strict host key options under its
    inventory name, in ansible_ssh_common_args (which Ansible gives ssh, scp and sftp), the
    algorithms of the keys the file pins under that name, and its own host key checking, and
    drops the extra arguments' StrictHostKeyChecking=no. Over Ansible's ssh connection, with
    Ansible's host key checking off, a real sshd is reached under the alias that pins its key and
    refused under the one that pins another; a file ssh-keygen cannot read fails the inventory."""
    server = local_sshd.LocalSshd()
    try:
        rsa = local_sshd.keygen(str(tmp_path / "rsa"), "rsa")
        rogue = local_sshd.keygen(str(tmp_path / "rogue"))
        known_hosts = local_sshd.write_known_hosts(
            str(tmp_path / "known_hosts"),
            [
                ("os_migrate_conv_src", server.host_keys["ed25519"]),
                ("os_migrate_conv_dst", rogue),
                ("os_migrate_conv_src", rsa),
            ],
        )
        rc, out, reports = run_inventory(
            str(tmp_path), "pinned", reach=True,
            os_migrate_conversion_host_known_hosts=known_hosts,
            os_migrate_conversion_host_ssh_user=server.user,
            os_migrate_conversion_keypair_private_path=server.client_key,
            ansible_port=server.port,
        )
    finally:
        server.stop()

    assert sorted(reports) == ["os_migrate_conv_dst", "os_migrate_conv_src"], out
    for alias, algorithms in (
        ("os_migrate_conv_src", "ssh-ed25519,rsa-sha2-512,rsa-sha2-256"),
        ("os_migrate_conv_dst", "ssh-ed25519"),
    ):
        report = reports[alias]
        assert options_of(report["common_args"]) == {
            "StrictHostKeyChecking": "yes",
            "UserKnownHostsFile": known_hosts,
            "GlobalKnownHostsFile": "/dev/null",
            "HostKeyAlias": alias,
            "CheckHostIP": "no",
            "UpdateHostKeys": "no",
            "VerifyHostKeyDNS": "no",
            "HashKnownHosts": "yes",
            "HostKeyAlgorithms": algorithms,
            "IdentitiesOnly": "yes",
        }, report
        assert report["extra_args"] is None, report
        assert report["host_key_checking"] in (True, "True", "true"), report

    reached = reports["os_migrate_conv_src"]["reached"]
    assert not reached.get("unreachable") and "connected" in reached["stdout"], (reached, out)
    refused = reports["os_migrate_conv_dst"]["reached"]
    assert refused.get("unreachable") and "Host key verification failed." in refused["msg"], (refused, out)

    rc, out, reports = run_inventory(
        str(tmp_path), "missing",
        os_migrate_conversion_host_known_hosts=str(tmp_path / "no-such-file"),
        os_migrate_conversion_host_ssh_user="cloud-user",
        os_migrate_conversion_keypair_private_path=str(tmp_path / "key"),
    )
    assert rc != 0 and reports == {}, out
    assert "Cannot stat" in out and "no-such-file" in out, out


@needs_ansible_playbook
def test_the_inventory_without_a_known_hosts_file_keeps_upstreams_extra_args(tmp_path):
    """Seamless Migrate SDD 6.5, 26.4 (plan task ST3): without os_migrate_conversion_host_known_hosts
    - unset, or empty - conv_host_inventory.yml adds each conversion host as upstream does: the
    extra arguments' StrictHostKeyChecking=no, no common arguments and no host key checking of
    its own."""
    for name, variables in (("unset", {}), ("empty", {"os_migrate_conversion_host_known_hosts": ""})):
        rc, out, reports = run_inventory(
            str(tmp_path), name,
            os_migrate_conversion_host_ssh_user="cloud-user",
            os_migrate_conversion_keypair_private_path=str(tmp_path / "key"),
            **variables
        )
        assert rc == 0, out
        assert sorted(reports) == ["os_migrate_conv_dst", "os_migrate_conv_src"], out
        for report in reports.values():
            assert (report["common_args"], report["extra_args"], report["host_key_checking"]) == (
                None, "-o StrictHostKeyChecking=no", None
            ), (name, report)


# --- the injected host key and the report (Seamless Migrate SDD 6.5, 26.3; plan task ST4) ---------

DEPLOY = os.path.join(ROLE, os.pardir, os.pardir, "playbooks", "deploy_conversion_hosts.yml")

#: the server task's arguments without a host key - upstream's, once those it omits are gone
UPSTREAM_SERVER_ARGUMENTS = sorted([
    "name", "flavor", "image", "key_name", "boot_from_volume", "volume_size", "terminate_volume",
    "network", "security_groups", "auto_ip", "wait", "timeout", "cloud",
])

#: Nova, stubbed: its servers by name in nova.json, under the directory each stub names
STUB_HEAD = '''#!/usr/bin/python
# WANT_JSON
import base64
import json
import os
import sys
import uuid

NOVA = %r


def arguments():
    with open(sys.argv[1]) as f:
        return dict((k, v) for k, v in json.load(f).items() if not k.startswith("_ansible_"))


def servers():
    with open(os.path.join(NOVA, "nova.json")) as f:
        return json.load(f)


def answer(params, **result):
    # as AnsibleModule answers: the arguments it got come back as the result's invocation
    result["invocation"] = {"module_args": params}
    print(json.dumps(result))
'''

#: Neutron, stubbed for a run that gives run_deploy() one: its networks, subnets, routers and security
#: groups in neutron.json, each in a project, created in the token's. Each stub looks a name up as its
#: vendored openstack.cloud module does - in its project when it is given one, else across every
#: project, which Neutron shows an admin - and fails, as openstacksdk's find does, on a name two of
#: them share
NEUTRON_HEAD = '''
KINDS = {"networks": "Network", "subnets": "Subnet", "routers": "Router", "security_groups": "SecurityGroup"}


def fail(msg):
    print(json.dumps({"failed": True, "msg": msg}))
    sys.exit(1)


def neutron():
    with open(os.path.join(NOVA, "neutron.json")) as f:
        return json.load(f)


def save(state):
    with open(os.path.join(NOVA, "neutron.json"), "w") as f:
        json.dump(state, f)


def find(state, kind, name_or_id, project_id=None):
    by_id = [r for r in state[kind] if r["id"] == name_or_id]
    if by_id:
        return by_id[0]
    named = [r for r in state[kind]
             if r["name"] == name_or_id and project_id in (None, r["project_id"])]
    if len(named) > 1:
        fail("More than one %s exists with the name '%s'." % (KINDS[kind], name_or_id))
    return named[0] if named else None


def must_find(state, kind, name_or_id, project_id=None):
    found = find(state, kind, name_or_id, project_id)
    if found is None:
        fail("No %s found for %s" % (KINDS[kind], name_or_id))
    return found


def create(state, kind, name, project_id, **fields):
    resource = dict(fields, id=str(uuid.uuid4()), name=name, project_id=project_id or state["token_project"])
    state[kind].append(resource)
    save(state)
    return resource
'''

#: the vendored network module: found in its project, or created there
NETWORK_STUB = '''
params = arguments()
state = neutron()
network = find(state, "networks", params["name"], params.get("project"))
if network is None:
    network = create(state, "networks", params["name"], params.get("project"))
    answer(params, changed=True, network=network, id=network["id"])
else:
    answer(params, changed=False, network=network, id=network["id"])
'''

#: the vendored subnet module: its network, then the subnet, both in its project
SUBNET_STUB = '''
params = arguments()
state = neutron()
project = params.get("project")
network = must_find(state, "networks", params["network_name"], project)
subnet = find(state, "subnets", params["name"], project)
if subnet is None:
    subnet = create(state, "subnets", params["name"], project, network_id=network["id"])
    answer(params, changed=True, subnet=subnet, id=subnet["id"])
else:
    answer(params, changed=False, subnet=subnet, id=subnet["id"])
'''

#: the vendored router module: the router and each interface's subnet in its project; the external
#: network in its project, else in every one; an interface's network, as the module looks it up, in
#: every project whatever its project
ROUTER_STUB = '''
params = arguments()
state = neutron()
project = params.get("project")
router = find(state, "routers", params["name"], project)
external = None
if params.get("network"):
    external = find(state, "networks", params["network"], project) or must_find(state, "networks", params["network"])
interfaces = []
for iface in params.get("interfaces") or []:
    subnet = must_find(state, "subnets", iface["subnet"], project)
    network = must_find(state, "networks", iface["net"])
    interfaces.append({"network_id": network["id"], "subnet_id": subnet["id"]})
if router is None:
    router = create(state, "routers", params["name"], project,
                    external_network_id=external["id"] if external else None, interfaces=interfaces)
    answer(params, changed=True, router=router)
else:
    answer(params, changed=False, router=router)
'''

#: the vendored security_group module: found in its project, or created there
SECURITY_GROUP_STUB = '''
params = arguments()
state = neutron()
group = find(state, "security_groups", params["name"], params.get("project"))
if group is None:
    group = create(state, "security_groups", params["name"], params.get("project"), rules=[])
    answer(params, changed=True, security_group=group)
else:
    answer(params, changed=False, security_group=group)
'''

#: the vendored security_group_rule module: the rule's group in its project
SECURITY_GROUP_RULE_STUB = '''
params = arguments()
state = neutron()
group = must_find(state, "security_groups", params["security_group"], params.get("project"))
group.setdefault("rules", []).append(params["protocol"])
save(state)
answer(params, changed=True)
'''

#: the vendored networks_info module: the networks of the name that match its filters - none without
#: a stubbed Neutron
NETWORKS_INFO_STUB = '''
params = arguments()
filters = params.get("filters") or {}
known = neutron()["networks"] if os.path.exists(os.path.join(NOVA, "neutron.json")) else []
networks = [n for n in known
            if params.get("name") in (None, n["id"], n["name"])
            and all(n.get(k) == v for k, v in filters.items())]
answer(params, changed=False, networks=networks)
'''

#: the security group, its rules and the keypair: nothing to do here
NOOP_STUB = '''
answer(arguments(), changed=False)
'''

#: the role's lookup: the servers of the name, with the user data Nova details to an admin
SERVER_INFO_STUB = '''
params = arguments()
answer(params, changed=False, servers=[s for s in servers().values() if s["name"] == params["server"]])
'''

#: the vendored server module: a server of the name is found as it is; another is created, and Nova
#: keeps its user data and shows it, base64-encoded, to an admin - in the server the module returns.
#: Each call's arguments are kept in calls.json. With a stubbed Neutron, a server it creates takes its
#: network as openstacksdk's create_server does - by id, or by name in every project an admin sees -
#: and its security groups as Nova does, by name or id among its project's; a server it finds has its
#: security groups checked as the module's update does, each looked up in every project
SERVER_STUB = '''
params = arguments()
calls_file = os.path.join(NOVA, "calls.json")
calls = []
if os.path.exists(calls_file):
    with open(calls_file) as f:
        calls = json.load(f)
with open(calls_file, "w") as f:
    json.dump(calls + [params], f)
nova = servers()
server = nova.get(params["name"])
if os.path.exists(os.path.join(NOVA, "neutron.json")):
    state = neutron()
    for group in params.get("security_groups") or []:
        must_find(state, "security_groups", group, state["token_project"] if server is None else None)
if server is None:
    network_id = None
    if os.path.exists(os.path.join(NOVA, "neutron.json")) and params.get("network"):
        network_id = must_find(neutron(), "networks", params["network"])["id"]
    user_data = params.get("userdata")
    server = nova[params["name"]] = {
        "id": str(uuid.uuid4()), "name": params["name"], "status": "ACTIVE",
        "user_data": base64.b64encode(user_data.encode("utf-8")).decode("ascii") if user_data else None,
    }
    if network_id:
        server["network_id"] = network_id
    with open(os.path.join(NOVA, "nova.json"), "w") as f:
        json.dump(nova, f)
    answer(params, changed=True, server=server)
else:
    answer(params, changed=False, server=server)
'''

#: the vendored floating_ip module: each call's arguments are kept in floating_ips.json; what the
#: module does with them is openstack.cloud's, not modelled here - but, with a stubbed Neutron, its
#: lookups of the external network and the nat_destination, each in every project an admin sees
FLOATING_IP_STUB = '''
params = arguments()
if os.path.exists(os.path.join(NOVA, "neutron.json")):
    for key in ("network", "nat_destination"):
        if params.get(key):
            must_find(neutron(), "networks", params[key])
calls_file = os.path.join(NOVA, "floating_ips.json")
calls = []
if os.path.exists(calls_file):
    with open(calls_file) as f:
        calls = json.load(f)
with open(calls_file, "w") as f:
    json.dump(calls + [params], f)
answer(params, changed=True)
'''


def deploy_play():
    """The deploy playbook's includes of the role, one per side with that side's variables, as
    includes of its main tasks (the role's dependencies, which need clouds, stay out), under the
    role's defaults."""
    with open(DEPLOY, encoding="utf-8") as f:
        plays = yaml.safe_load(f)
    tasks = []
    for play in plays:
        for task in play.get("tasks", []):
            include = task.get("ansible.builtin.include_role") or {}
            if include.get("name") == "os_migrate.os_migrate.conversion_host" and "tasks_from" not in include:
                tasks.append({
                    "name": task["name"],
                    "ansible.builtin.include_tasks": os.path.join(ROLE, "tasks", "main.yml"),
                    "vars": task["vars"],
                    "when": task["when"],
                })
    assert [task["vars"]["os_migrate_conversion_cloud"] for task in tasks] == ["src", "dst"], tasks
    return [{
        "name": "Deploy the conversion hosts",
        "hosts": "localhost",
        "gather_facts": False,
        "vars_files": [os.path.join(ROLE, "defaults", "main.yml")],
        "tasks": tasks,
    }]


def run_deploy(root, name, servers=None, neutron=None, **variables):
    """Run deploy_play() at -vvv under ``root/name`` against the stubbed Nova, which holds
    ``servers`` ({name: server}) at the start - and, given ``neutron`` (NEUTRON_HEAD's state), the
    stubbed Neutron too, which neutron_of() reads at the end; returns (exit status, output, the
    server module's calls, the role's report - None without one -, Nova's servers at the end)."""
    run_dir = os.path.join(root, name)
    nova = os.path.join(run_dir, "nova")
    collections = os.path.join(run_dir, "collections")
    modules = os.path.join(collections, "ansible_collections", "os_migrate", "os_migrate", "plugins", "modules")
    os.makedirs(nova)
    os.makedirs(modules)
    with open(os.path.join(nova, "nova.json"), "w") as f:
        json.dump(servers or {}, f)
    stubs = [
        ("security_group", NOOP_STUB),
        ("security_group_rule", NOOP_STUB),
        ("keypair", NOOP_STUB),
        ("server_info", SERVER_INFO_STUB),
        ("server", SERVER_STUB),
        ("floating_ip", FLOATING_IP_STUB),
        ("networks_info", NETWORKS_INFO_STUB),
    ]
    if neutron is not None:
        with open(os.path.join(nova, "neutron.json"), "w") as f:
            json.dump(neutron, f)
        stubs[:2] = [("security_group", SECURITY_GROUP_STUB), ("security_group_rule", SECURITY_GROUP_RULE_STUB)]
        stubs += [("network", NETWORK_STUB), ("subnet", SUBNET_STUB), ("router", ROUTER_STUB)]
    for module, body in stubs:
        with open(os.path.join(modules, module + ".py"), "w") as f:
            f.write(STUB_HEAD % nova + NEUTRON_HEAD + body)
    with open(os.path.join(run_dir, "inventory"), "w") as f:
        f.write("localhost ansible_connection=local ansible_python_interpreter=%s\n" % sys.executable)
    with open(os.path.join(run_dir, "play.yml"), "w") as f:
        yaml.safe_dump(deploy_play(), f, default_flow_style=False, sort_keys=False)
    login_key = os.path.join(run_dir, "ssh.key")
    local_sshd.keygen(login_key)
    data_dir = os.path.join(run_dir, "osm")
    extra = dict(
        os_migrate_data_dir=data_dir,
        os_migrate_conversion_keypair_generate=False,
        os_migrate_conversion_keypair_private_path=login_key,
        os_migrate_src_conversion_flavor_name="m1.large",
        os_migrate_dst_conversion_flavor_name="m1.large",
        os_migrate_src_conversion_manage_network=False,
        os_migrate_dst_conversion_manage_network=False,
        os_migrate_src_conversion_manage_fip=False,
        os_migrate_dst_conversion_manage_fip=False,
    )
    extra.update(variables)
    with open(os.path.join(run_dir, "vars.json"), "w") as f:
        json.dump(extra, f)
    run = subprocess.run(
        [ANSIBLE_PLAYBOOK, "-vvv", "-i", os.path.join(run_dir, "inventory"), os.path.join(run_dir, "play.yml"),
         "-e", "@" + os.path.join(run_dir, "vars.json")],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        universal_newlines=True, env=playbook_env(run_dir, collections), timeout=300, check=False,
    )
    calls = []
    if os.path.exists(os.path.join(nova, "calls.json")):
        with open(os.path.join(nova, "calls.json")) as f:
            calls = json.load(f)
    report = None
    if os.path.exists(os.path.join(data_dir, "conversion", "hosts.json")):
        with open(os.path.join(data_dir, "conversion", "hosts.json")) as f:
            report = json.load(f)
    with open(os.path.join(nova, "nova.json")) as f:
        return run.returncode, run.stdout, calls, report, json.load(f)


def key_body(path):
    """The base64 lines of the private key at ``path``, between its BEGIN and END lines."""
    with open(path, encoding="ascii") as f:
        return [line for line in f.read().splitlines() if line and not line.startswith("-----")]


def secrets_of(*paths, **texts):
    """{name: text} of what no output may show: each base64 line of the private keys at ``paths``
    - but a line its public key (``path.pub``) holds as well: an RSA key's body repeats the public
    modulus, which may be printed -, and ``texts``."""
    found = dict(texts)
    for path in paths:
        with open(path + ".pub", encoding="ascii") as f:
            public = f.read()
        for number, line in enumerate(key_body(path), 1):
            if line not in public:
                found["%s line %d" % (os.path.basename(path), number)] = line
    return found


def leaked(output, secrets):
    """The names of the secrets the output shows."""
    return sorted(name for name, text in secrets.items() if text and text in output)


def shown(output, secrets):
    """The output for a failure message, each secret blanked: no key reaches a test's output."""
    for text in secrets.values():
        if text:
            output = output.replace(text, "<secret>")
    return output


def cloud_config_of(user_data):
    """The cloud-config a user data holds, parsed as cloud-init parses it. Only booleans and names
    are asserted on what holds a key, so that no failure message shows one."""
    is_cloud_config = isinstance(user_data, str) and user_data.startswith("#cloud-config\n")
    assert is_cloud_config, "the user data is no cloud-config"
    return yaml.safe_load(user_data)


def task_outputs(output, name):
    """What the output shows of each run of the task called ``name``: its banner to the next."""
    return [part for part in output.split("TASK [") if part.startswith(name + "]")]


def earlier_user_data(root):
    """The user data of a server created earlier with an injected host key of its own, as Nova
    details it to an admin (base64), and that key's path."""
    earlier = os.path.join(root, "earlier_host_key")
    public = local_sshd.keygen(earlier)
    with open(earlier, encoding="ascii") as f:
        cloud_config = "#cloud-config\n" + yaml.safe_dump(
            {"ssh_deletekeys": True, "ssh_keys": {"ed25519_private": f.read(), "ed25519_public": public}}
        )
    return base64.b64encode(cloud_config.encode("utf-8")).decode("ascii"), earlier


@needs_ansible_playbook
def test_a_created_conversion_host_gets_the_injected_host_key_as_user_data(tmp_path):
    """Seamless Migrate SDD 6.5, 26.3 (plan task ST4): given a host key - the private half of an
    ed25519 pair, as a file -, the role creates its side's conversion host with cloud-init's
    ssh_keys as the server's userdata: ed25519_private the file's text, ed25519_public its public
    half, and ssh_deletekeys true, so the host presents that key alone. The report, 0600 in a 0700
    folder beside the role's other outputs, names the server it created under the side's alias."""
    key = str(tmp_path / "host_key")
    public = local_sshd.keygen(key)
    secrets = secrets_of(key)
    rc, out, calls, report, nova = run_deploy(
        str(tmp_path), "created",
        os_migrate_src_conversion_host_key_private_path=key,
        os_migrate_deploy_dst_conversion_host=False,
    )
    assert rc == 0, shown(out, secrets)
    names = [call["name"] for call in calls]
    assert names == ["os_migrate_conv_src"], names
    cloud_config = cloud_config_of(calls[0].get("userdata"))
    keys = cloud_config.get("ssh_keys") or {}
    with open(key, encoding="ascii") as f:
        injected = keys.get("ed25519_private") == f.read()
    assert injected, "ed25519_private is not the host key's private half, byte for byte"
    assert sorted(keys) == ["ed25519_private", "ed25519_public"], sorted(keys)
    public_half = keys["ed25519_public"].split()[:2]
    assert public_half == public.split()[:2], public_half
    deletes = cloud_config.get("ssh_deletekeys") is True
    assert deletes, "ssh_deletekeys is not true"
    assert sorted(cloud_config) == ["ssh_deletekeys", "ssh_keys"], sorted(cloud_config)

    assert report == {
        "created": [{"alias": "os_migrate_conv_src", "id": nova["os_migrate_conv_src"]["id"]}],
        "found": [],
    }, report
    conversion = tmp_path / "created" / "osm" / "conversion"
    assert oct(os.stat(str(conversion)).st_mode & 0o777) == "0o700"
    assert oct(os.stat(str(conversion / "hosts.json")).st_mode & 0o777) == "0o600"


@needs_ansible_playbook
def test_the_server_task_never_logs_the_user_data(tmp_path):
    """Seamless Migrate SDD 6.5, 26.3 (plan task ST4): at -vvv, a run that creates one conversion
    host with an injected key and finds the other - created earlier with a key of its own - prints
    no line of either private key and neither user data as Nova returns it (base64): the lookup
    and the server task run with no_log, since Nova's server details carry the user data to an
    admin, and no other task prints the private half or holds it in a fact."""
    key = str(tmp_path / "host_key")
    local_sshd.keygen(key)
    earlier, earlier_key = earlier_user_data(str(tmp_path))
    found = {"id": "4b1f2a9e-0c7d-4f1e-9a55-2d3c4b5a6f70", "name": "os_migrate_conv_dst",
             "status": "ACTIVE", "user_data": earlier}
    rc, out, calls, report, nova = run_deploy(
        str(tmp_path), "logged",
        servers={"os_migrate_conv_dst": found},
        os_migrate_src_conversion_host_key_private_path=key,
    )
    secrets = secrets_of(key, earlier_key, earlier=earlier, injected=nova["os_migrate_conv_src"]["user_data"])
    assert rc == 0, shown(out, secrets)
    names = [call["name"] for call in calls]
    assert names == ["os_migrate_conv_src", "os_migrate_conv_dst"], names
    injected = bool(calls[0].get("userdata")) and bool(nova["os_migrate_conv_src"]["user_data"])
    assert injected, "no key was injected: nothing to hide"
    for task in ("Look up the os_migrate conversion host", "Create os_migrate conversion host"):
        runs = task_outputs(out, task)
        hidden = len(runs) == 2 and all("'no_log: true' was specified for this result" in run for run in runs)
        assert hidden, shown("TASK [".join([""] + runs), secrets)

    leaks = leaked(out, secrets)
    assert leaks == [], "the output shows %s" % leaks
    assert report == {
        "created": [{"alias": "os_migrate_conv_src", "id": nova["os_migrate_conv_src"]["id"]}],
        "found": [{"alias": "os_migrate_conv_dst", "id": found["id"]}],
    }, report


@needs_ansible_playbook
def test_a_found_conversion_host_is_reported_as_found_and_gets_no_user_data(tmp_path):
    """Seamless Migrate SDD 6.5, 26.3, 26.4 (plan task ST4): a conversion host the role finds keeps
    its own key - Nova keeps its earlier user data - and gets no user data, even when the run gave
    its side a host key; the other side's host, created, gets its own side's key. The report names
    the found one under found and the created one under created, each with its id and its side's
    alias: the run pins the injected key of a server the role created alone."""
    src_key = str(tmp_path / "src_host_key")
    dst_key = str(tmp_path / "dst_host_key")
    local_sshd.keygen(src_key)
    local_sshd.keygen(dst_key)
    earlier, earlier_key = earlier_user_data(str(tmp_path))
    found = {"id": "9d8c7b6a-5f4e-4d3c-8b2a-190817263544", "name": "os_migrate_conv_src",
             "status": "ACTIVE", "user_data": earlier}
    secrets = secrets_of(src_key, dst_key, earlier_key, earlier=earlier)
    rc, out, calls, report, nova = run_deploy(
        str(tmp_path), "found",
        servers={"os_migrate_conv_src": dict(found)},
        os_migrate_src_conversion_host_key_private_path=src_key,
        os_migrate_dst_conversion_host_key_private_path=dst_key,
    )
    assert rc == 0, shown(out, secrets)
    names = [call["name"] for call in calls]
    assert names == ["os_migrate_conv_src", "os_migrate_conv_dst"], names
    assert sorted(calls[0]) == UPSTREAM_SERVER_ARGUMENTS, sorted(calls[0])
    with open(dst_key, encoding="ascii") as f:
        injected = (cloud_config_of(calls[1].get("userdata")).get("ssh_keys") or {}).get(
            "ed25519_private") == f.read()
    assert injected, "the created host did not get its own side's key"
    unchanged = nova["os_migrate_conv_src"] == found
    assert unchanged, "the found server changed"

    assert report == {
        "created": [{"alias": "os_migrate_conv_dst", "id": nova["os_migrate_conv_dst"]["id"]}],
        "found": [{"alias": "os_migrate_conv_src", "id": found["id"]}],
    }, report


@needs_ansible_playbook
def test_without_a_host_key_the_server_task_passes_no_user_data(tmp_path):
    """Seamless Migrate SDD 6.5, 26.3 (plan task ST4): without a host key - unset, or empty - the
    server task passes no user data at all: exactly upstream's arguments. The role still reports
    the servers it created."""
    for name, variables in (
        ("unset", {}),
        ("empty", {"os_migrate_src_conversion_host_key_private_path": "",
                   "os_migrate_dst_conversion_host_key_private_path": ""}),
    ):
        rc, out, calls, report, nova = run_deploy(str(tmp_path), name, **variables)
        assert rc == 0, out
        names = [call["name"] for call in calls]
        assert names == ["os_migrate_conv_src", "os_migrate_conv_dst"], (name, names)
        for call in calls:
            assert sorted(call) == UPSTREAM_SERVER_ARGUMENTS, (name, sorted(call))
        assert [server["user_data"] for server in nova.values()] == [None, None], name
        assert report == {
            "created": [
                {"alias": "os_migrate_conv_src", "id": nova["os_migrate_conv_src"]["id"]},
                {"alias": "os_migrate_conv_dst", "id": nova["os_migrate_conv_dst"]["id"]},
            ],
            "found": [],
        }, (name, report)


@needs_ansible_playbook
def test_a_host_key_that_is_no_ed25519_key_fails_the_role_before_its_server_task(tmp_path):
    """Seamless Migrate SDD 6.5, 26.3 (plan task ST4): cloud-init writes the injected key as the
    host's ed25519 key, so a key of another type - RSA here - fails the role before its server
    task, and its private half is printed nowhere."""
    key = str(tmp_path / "rsa_host_key")
    local_sshd.keygen(key, "rsa")
    secrets = secrets_of(key)
    rc, out, calls, report, nova = run_deploy(
        str(tmp_path), "rsa",
        os_migrate_src_conversion_host_key_private_path=key,
        os_migrate_deploy_dst_conversion_host=False,
    )
    assert rc != 0, shown(out, secrets)
    untouched = calls == [] and nova == {} and report is None
    assert untouched, "the server task ran"
    runs = task_outputs(out, "Read the public half of the injected host key")
    refused = len(runs) == 1 and "FAILED!" in runs[0] and "ssh-rsa" in runs[0]
    assert refused, shown(out, secrets)
    leaks = leaked(out, secrets)
    assert leaks == [], "the output shows %s" % leaks


# --- a host's floating IP (Seamless Migrate SDD 6.5, 7.2; the owner's decision of 2026-10-30) ----

#: upstream's arguments of create_fip.yml's floating_ip task without an address, once those it omits
#: are gone; the task with an address passes floating_ip_address as well
UPSTREAM_FLOATING_IP_ARGUMENTS = sorted([
    "server", "network", "nat_destination", "state", "wait", "timeout", "reuse", "cloud",
])


def floating_ip_calls(root, name):
    """The floating_ip module's calls of run_deploy's run ``root/name``, each its arguments."""
    path = os.path.join(root, name, "nova", "floating_ips.json")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return json.load(f)


def floating_ips_asked(calls):
    """{host: (the address its call names - None without one -, its reuse)} of the calls."""
    return dict((call["server"], (call.get("floating_ip_address"), call["reuse"])) for call in calls)


@needs_ansible_playbook
def test_without_an_address_a_host_takes_a_detached_floating_ip_as_upstream(tmp_path):
    """Seamless Migrate SDD 6.5: os_migrate_conversion_floating_ip_reuse is true by default, and a
    side that does not set os_migrate_{src,dst}_conversion_floating_ip_reuse keeps upstream's
    floating IP tasks: without an address reuse true - the module takes a floating IP the
    project holds detached when there is one -, with an address that address and reuse true;
    each call has exactly upstream's arguments."""
    assert load("defaults", "main.yml")["os_migrate_conversion_floating_ip_reuse"] is True
    rc, out = run_deploy(
        str(tmp_path), "upstream",
        os_migrate_src_conversion_manage_fip=True,
        os_migrate_dst_conversion_manage_fip=True,
        os_migrate_dst_conversion_floating_ip_address="192.0.2.10",
    )[:2]
    assert rc == 0, out
    calls = floating_ip_calls(str(tmp_path), "upstream")
    assert floating_ips_asked(calls) == {
        "os_migrate_conv_src": (None, True),
        "os_migrate_conv_dst": ("192.0.2.10", True),
    }, calls
    assert [sorted(call) for call in calls] == [
        UPSTREAM_FLOATING_IP_ARGUMENTS,
        sorted(UPSTREAM_FLOATING_IP_ARGUMENTS + ["floating_ip_address"]),
    ], calls


@needs_ansible_playbook
def test_a_side_whose_floating_ip_reuse_is_false_asks_for_a_new_floating_ip(tmp_path):
    """Seamless Migrate SDD 6.5, 7.2 (the owner's decision of 2026-10-30, SDD 26.10 decision 14):
    deploy_conversion_hosts.yml passes a side's os_migrate_{src,dst}_conversion_floating_ip_reuse
    as the role's os_migrate_conversion_floating_ip_reuse, and the floating IP task without an
    address passes it as reuse, a boolean also when it comes as text (-e name=false): false asks
    the module for a new floating IP, never one the project holds detached - the control plane's
    choice for a host in a plan's project. The other side keeps upstream's reuse true, and a side
    with an address keeps upstream's task, whatever the variable says."""
    rc, out = run_deploy(
        str(tmp_path), "project",
        os_migrate_src_conversion_manage_fip=True,
        os_migrate_dst_conversion_manage_fip=True,
        os_migrate_src_conversion_floating_ip_reuse=False,
    )[:2]
    assert rc == 0, out
    calls = floating_ip_calls(str(tmp_path), "project")
    assert floating_ips_asked(calls) == {
        "os_migrate_conv_src": (None, False),
        "os_migrate_conv_dst": (None, True),
    }, calls
    assert [sorted(call) for call in calls] == [UPSTREAM_FLOATING_IP_ARGUMENTS] * 2, calls

    rc, out = run_deploy(
        str(tmp_path), "text",
        os_migrate_src_conversion_manage_fip=True,
        os_migrate_dst_conversion_manage_fip=True,
        os_migrate_src_conversion_floating_ip_address="192.0.2.20",
        os_migrate_src_conversion_floating_ip_reuse=False,
        os_migrate_dst_conversion_floating_ip_reuse="false",
    )[:2]
    assert rc == 0, out
    calls = floating_ip_calls(str(tmp_path), "text")
    assert floating_ips_asked(calls) == {
        "os_migrate_conv_src": ("192.0.2.20", True),
        "os_migrate_conv_dst": (None, False),
    }, calls


# --- a host in its own project (Seamless Migrate SDD 7.2, 27.6; the lab finding of 2026-12-11) ----

#: the project of the deploy's credential - the provider's own, an admin's -, a tenant's whose plan
#: deployed its own conversion host earlier (SDD 27.5), and the one that holds the external network
PROVIDER = "0f0f0f0f0f0f4f0f8f0f0f0f0f0f0f01"
TENANT = "0f0f0f0f0f0f4f0f8f0f0f0f0f0f0f02"
SERVICES = "0f0f0f0f0f0f4f0f8f0f0f0f0f0f0f03"


def tenant_neutron():
    """Neutron as a provider's admin sees it once a tenant's plan deployed its conversion host: the
    tenant's os_migrate_conv network, subnet, router and security group, and the external network."""
    return {
        "token_project": PROVIDER,
        "networks": [
            {"id": "net-public", "name": "public", "project_id": SERVICES},
            {"id": "net-tenant", "name": "os_migrate_conv", "project_id": TENANT},
        ],
        "subnets": [{"id": "subnet-tenant", "name": "os_migrate_conv", "project_id": TENANT,
                     "network_id": "net-tenant"}],
        "routers": [{"id": "router-tenant", "name": "os_migrate_conv", "project_id": TENANT,
                     "external_network_id": "net-public",
                     "interfaces": [{"network_id": "net-tenant", "subnet_id": "subnet-tenant"}]}],
        "security_groups": [{"id": "sg-tenant", "name": "os_migrate_conv", "project_id": TENANT,
                             "rules": ["tcp", "icmp"]}],
    }


def neutron_of(root, name):
    """The stubbed Neutron of run_deploy's run ``root/name`` at its end."""
    with open(os.path.join(root, name, "nova", "neutron.json")) as f:
        return json.load(f)


def in_project(state, project):
    """{kind: [resource]} of a project's resources in a stubbed Neutron."""
    return dict((kind, [r for r in state[kind] if r["project_id"] == project])
                for kind in ("networks", "subnets", "routers", "security_groups"))


@needs_ansible_playbook
def test_a_deploy_keeps_to_its_own_project_where_another_holds_the_same_names(tmp_path):
    """Seamless Migrate SDD 7.2, 27.6 (the lab finding of 2026-12-11): Neutron shows an admin every
    project's resources, so once a tenant's plan deployed its conversion host (SDD 27.5), the names
    os_migrate_conv of its network, subnet, router and security group are two to the provider's
    admin: the role names its side's project - the prelude's os_migrate_{src,dst}_project_id - to
    each of them, finds and creates its own there, gives the router, the server and the floating
    IP's nat_destination its network's id, and leaves the tenant's as they were."""
    before = tenant_neutron()
    rc, out, calls, report, nova = run_deploy(
        str(tmp_path), "admin", neutron=tenant_neutron(),
        os_migrate_src_project_id=PROVIDER,
        os_migrate_deploy_dst_conversion_host=False,
        os_migrate_src_conversion_manage_network=True,
        os_migrate_src_conversion_manage_fip=True,
        os_migrate_src_conversion_external_network_name="public",
    )
    assert rc == 0, out
    after = neutron_of(str(tmp_path), "admin")
    assert in_project(after, TENANT) == in_project(before, TENANT)
    own = in_project(after, PROVIDER)
    assert [[r["name"] for r in own[kind]] for kind in sorted(own)] == [["os_migrate_conv"]] * 4, own
    [network], [subnet], [router], [group] = (own[kind] for kind in ("networks", "subnets", "routers", "security_groups"))
    assert subnet["network_id"] == network["id"], own
    assert router["external_network_id"] == "net-public", router
    assert router["interfaces"] == [{"network_id": network["id"], "subnet_id": subnet["id"]}], router
    assert group["rules"] == ["tcp", "icmp"], group
    assert [call["network"] for call in calls] == [network["id"]], calls
    assert nova["os_migrate_conv_src"]["network_id"] == network["id"], nova
    fips = floating_ip_calls(str(tmp_path), "admin")
    assert [(call["network"], call["nat_destination"]) for call in fips] == [("public", network["id"])], fips


@needs_ansible_playbook
def test_a_hosts_network_is_its_own_projects_else_the_name_as_upstream(tmp_path):
    """Seamless Migrate SDD 7.2, 27.6: with a network it does not manage, the server takes its own
    project's network of the name, by id, when that project holds one - another project's of the
    name aside -; else the name, as upstream, which finds a network another project shares with it.
    A run that knows no project (os_migrate_src_filter_current_project false: no prelude project id)
    passes the name, as upstream."""
    neutron = tenant_neutron()
    neutron["networks"].append({"id": "net-own", "name": "os_migrate_conv", "project_id": PROVIDER})
    neutron["networks"].append({"id": "net-shared", "name": "shared-net", "project_id": SERVICES})
    for name, variables, network in (
        ("own", {"os_migrate_src_project_id": PROVIDER}, "net-own"),
        ("shared", {"os_migrate_src_project_id": PROVIDER, "os_migrate_src_conversion_net_name": "shared-net"},
         "shared-net"),
        ("no-project", {"os_migrate_src_conversion_net_name": "shared-net"}, "shared-net"),
    ):
        rc, out, calls, report, nova = run_deploy(
            str(tmp_path), name, neutron=neutron, os_migrate_deploy_dst_conversion_host=False, **variables
        )
        assert rc == 0, (name, out)
        assert [call["network"] for call in calls] == [network], (name, calls)
        assert sorted(calls[0]) == UPSTREAM_SERVER_ARGUMENTS, (name, sorted(calls[0]))


@needs_ansible_playbook
def test_a_found_hosts_security_group_is_its_own_projects_by_id(tmp_path):
    """Seamless Migrate SDD 7.2, 27.6 (the lab finding of 2026-12-11): the vendored server module
    checks a conversion host it finds against its security groups, each looked up by name or id in
    every project an admin sees - another project's os_migrate_conv group makes the name two. The
    server task passes its group's id, the security group task's, so a found host keeps its group."""
    neutron = tenant_neutron()
    neutron["networks"].append({"id": "net-own", "name": "os_migrate_conv", "project_id": PROVIDER})
    neutron["security_groups"].append({"id": "sg-own", "name": "os_migrate_conv", "project_id": PROVIDER,
                                       "rules": []})
    found = {"id": "9d8c7b6a-5f4e-4d3c-8b2a-190817263544", "name": "os_migrate_conv_src",
             "status": "ACTIVE", "user_data": None}
    rc, out, calls, report, nova = run_deploy(
        str(tmp_path), "found", servers={"os_migrate_conv_src": dict(found)}, neutron=neutron,
        os_migrate_src_project_id=PROVIDER, os_migrate_deploy_dst_conversion_host=False,
    )
    assert rc == 0, out
    assert [call["security_groups"] for call in calls] == [["sg-own"]], calls
    assert nova["os_migrate_conv_src"] == found, nova
    assert report == {"created": [], "found": [{"alias": "os_migrate_conv_src", "id": found["id"]}]}, report


def test_every_neutron_task_of_the_role_names_its_sides_project():
    """Seamless Migrate SDD 7.2, 27.6: each task of the role that finds, creates or deletes a
    network, subnet, router, security group or rule by name - the deploy's and delete.yml's - names
    os_migrate_conversion_project_id as its project, omitted when empty (upstream's tasks), and the
    deploy and delete playbooks pass each side's prelude project id as that variable."""
    modules = ["os_migrate.os_migrate." + m for m in ("network", "subnet", "router", "security_group", "security_group_rule")]
    seen = []
    for tasks_file in ("main.yml", "create_network.yml", "delete.yml", "delete_network.yml"):
        for task in load("tasks", tasks_file):
            for module in modules:
                if module in task:
                    seen.append((tasks_file, module))
                    assert task[module].get("project") == (
                        "{{ os_migrate_conversion_project_id | default(omit, true) }}"
                    ), (tasks_file, task["name"])
    assert len(seen) == 10, seen
    assert load("defaults", "main.yml")["os_migrate_conversion_project_id"] == ""

    for playbook, tasks_from in (("deploy_conversion_hosts.yml", None), ("delete_conversion_hosts.yml", "delete.yml")):
        with open(os.path.join(ROLE, os.pardir, os.pardir, "playbooks", playbook), encoding="utf-8") as f:
            plays = yaml.safe_load(f)
        sides = {}
        for play in plays:
            for task in play.get("tasks", []):
                include = task.get("ansible.builtin.include_role") or {}
                if include.get("name") == "os_migrate.os_migrate.conversion_host" and include.get("tasks_from") == tasks_from:
                    sides[task["vars"]["os_migrate_conversion_cloud"]] = task["vars"]
        assert sorted(sides) == ["dst", "src"], (playbook, sides)
        for side, variables in sides.items():
            assert variables["os_migrate_conversion_project_id"] == (
                "{{ os_migrate_%s_project_id | default('') }}" % side
            ), (playbook, side)


# --- the inventory of a deploy without a static link (Seamless Migrate SDD 7.2, 26.6) -------------

#: after the deploy playbook's first play, what the inventory holds: each conversion host group's
#: hosts and each host's address
GROUPS_REPORT_PLAY = {
    "name": "Report the conversion hosts the inventory holds",
    "hosts": "localhost",
    "gather_facts": False,
    "tasks": [{
        "name": "Report the conversion host groups",
        "ansible.builtin.copy": {
            "dest": "{{ report }}",
            "mode": "0600",
            "content": "{{ {'groups': {'conversion_hosts': groups['conversion_hosts'] | default([]),"
                       " 'conversion_hosts_src': groups['conversion_hosts_src'] | default([]),"
                       " 'conversion_hosts_dst': groups['conversion_hosts_dst'] | default([])},"
                       " 'addresses': dict(groups['conversion_hosts'] | default([])"
                       " | zip(groups['conversion_hosts'] | default([])"
                       " | map('extract', hostvars, 'ansible_ssh_host')))} | to_json }}",
        },
    }],
}


def deploy_inventory_play():
    """The deploy playbook's first play, run on this machine under the role's defaults: its tasks as
    they are - each include of the role an include of the role's tasks file, as in deploy_play() -
    but the waits for the hosts' sshd - a pause, a port's banner -, which need real hosts; then
    GROUPS_REPORT_PLAY."""
    with open(DEPLOY, encoding="utf-8") as f:
        first = yaml.safe_load(f)[0]
    tasks = []
    for task in first["tasks"]:
        if "ansible.builtin.pause" in task or "ansible.builtin.wait_for" in task:
            continue
        include = task.get("ansible.builtin.include_role") or {}
        if include.get("name") == "os_migrate.os_migrate.conversion_host":
            task = dict((key, value) for key, value in task.items() if key != "ansible.builtin.include_role")
            task["ansible.builtin.include_tasks"] = os.path.join(ROLE, "tasks", include.get("tasks_from", "main.yml"))
        tasks.append(task)
    play = dict(first, hosts="localhost", gather_facts=False, tasks=tasks,
                vars_files=[os.path.join(ROLE, "defaults", "main.yml")])
    return [play, GROUPS_REPORT_PLAY]


@needs_ansible_playbook
def test_a_deploy_without_a_static_link_puts_both_hosts_in_the_inventory(tmp_path):
    """Seamless Migrate SDD 7.2, 26.6: a pre-staging passes os_migrate_link_conversion_hosts: false,
    and its content install still sets up the conversion hosts - the copy tools, and the sshd the
    runs' own links need. deploy_conversion_hosts.yml's later plays reach the hosts through the
    groups its first play fills, the content install's through conversion_hosts: that play adds
    both hosts with their addresses whether or not it makes a static link, which a pre-staging
    found empty - every play after it matching no host, the hosts left without qemu-utils and
    nbdkit, and the first cutover failing on them."""
    with open(DEPLOY, encoding="utf-8") as f:
        plays = yaml.safe_load(f)
    [content] = [
        play for play in plays
        if any((task.get("ansible.builtin.include_role") or {}).get("name") == "os_migrate.os_migrate.conversion_host_content"
               and "tasks_from" not in task["ansible.builtin.include_role"]
               for task in play.get("tasks", []))
    ]
    assert content["hosts"] == "conversion_hosts", content

    run_dir = tmp_path / "prestage"
    collections = os.path.join(str(tmp_path), "collections")
    modules = os.path.join(collections, "ansible_collections", "os_migrate", "os_migrate", "plugins", "modules")
    os.makedirs(modules)
    with open(os.path.join(modules, "server_info.py"), "w") as f:
        f.write(SERVER_INFO)
    run_dir.mkdir()
    (run_dir / "inventory").write_text(
        "localhost ansible_connection=local ansible_python_interpreter=%s\n" % sys.executable
    )
    with open(str(run_dir / "play.yml"), "w") as f:
        yaml.safe_dump(deploy_inventory_play(), f, default_flow_style=False, sort_keys=False)
    report = run_dir / "groups.json"
    # a pre-staging's variables (SDD 7.2): no static link; the deploys themselves, which need
    # clouds, are run_deploy's
    (run_dir / "vars.json").write_text(json.dumps(dict(
        report=str(report),
        os_migrate_data_dir=str(run_dir / "osm"),
        os_migrate_link_conversion_hosts=False,
        os_migrate_deploy_src_conversion_host=False,
        os_migrate_deploy_dst_conversion_host=False,
        os_migrate_src_conversion_host_name="conv-src",
        os_migrate_dst_conversion_host_name="conv-dst",
        os_migrate_src_conversion_host_ssh_user="cloud-user",
        os_migrate_dst_conversion_host_ssh_user="cloud-user",
        os_migrate_conversion_keypair_private_path=str(tmp_path / "ssh.key"),
    )))
    run = subprocess.run(
        [ANSIBLE_PLAYBOOK, "-i", str(run_dir / "inventory"), str(run_dir / "play.yml"),
         "-e", "@" + str(run_dir / "vars.json")],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        universal_newlines=True, env=playbook_env(str(run_dir), collections), timeout=300, check=False,
    )
    assert run.returncode == 0, run.stdout
    found = json.loads(report.read_text())
    assert found["groups"] == {
        "conversion_hosts": ["os_migrate_conv_src", "os_migrate_conv_dst"],
        "conversion_hosts_src": ["os_migrate_conv_src"],
        "conversion_hosts_dst": ["os_migrate_conv_dst"],
    }, (found, run.stdout)
    assert found["addresses"] == {"os_migrate_conv_src": "127.0.0.1", "os_migrate_conv_dst": "127.0.0.1"}, found
