"""Runs the router interface playbooks with ansible-playbook (Seamless Migrate SDD 7.2, lab
finding #13 of 2026-12-12): which routers' interfaces the export writes and which interfaces
the import makes.

A pre-staging that left a source router out because the destination already holds one of its
name still owes that router its interfaces on the networks it pre-staged: without them the
pre-staged subnet reaches no external network, and the VM's floating IP fails after its source
stopped. So the interfaces have their own routers filter, `os_migrate_router_interfaces_filter`
(by default the routers'), and the import makes only those on a network of
`os_migrate_router_interfaces_networks_filter` (by default any): never one on a subnet the
destination had before.

The collection is copied into a temporary collections path; the modules that talk to a cloud
are replaced by stubs that record their arguments, so the roles' own filtering runs.
"""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import json
import os
import shutil
import subprocess
import sys

import openstack
import pytest
import yaml

from ansible_collections.os_migrate.os_migrate.plugins.module_utils import (
    const,
    router_interface,
)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir))
BIN = os.path.dirname(sys.executable)
ANSIBLE_PLAYBOOK = os.path.join(BIN, "ansible-playbook")

pytestmark = pytest.mark.skipif(
    not os.path.exists(ANSIBLE_PLAYBOOK), reason="needs ansible-playbook next to python"
)

STUBBED = ("os_routers_info", "export_router_interfaces", "import_router_interface")

STUB = r'''#!/usr/bin/python
# WANT_JSON
import json
import sys

NAME = %(name)r
WORLD = %(world)r
CALLS = %(calls)r

with open(sys.argv[1]) as f:
    args = dict((k, v) for k, v in json.load(f).items() if not k.startswith("_ansible"))
with open(CALLS, "a") as f:
    f.write(json.dumps({"module": NAME, "args": args}) + "\n")
result = {"changed": False}
if NAME == "os_routers_info":
    with open(WORLD) as f:
        result["openstack_routers"] = json.load(f)["routers"]
print(json.dumps(result))
'''

SOURCE_ROUTERS = [
    # the destination already holds a router of this name (lab finding #13): not imported over
    {"name": "lab-router", "id": "uuid-lab-router"},
    # the destination lacks it: pre-staged
    {"name": "new-router", "id": "uuid-new-router"},
    # on no pre-staged network
    {"name": "other-router", "id": "uuid-other-router"},
]


def _ref(name):
    return {"name": name, "project_name": const.REF_AUTH, "domain_name": const.REF_AUTH}


def interface(router, network, subnet, address):
    """A router interface as export_router_interfaces serializes it."""
    refs = {
        "device_id": "uuid-" + router,
        "device_ref": _ref(router),
        "fixed_ips": [{"subnet_id": "uuid-" + subnet, "ip_address": address}],
        "fixed_ips_refs": [{"subnet_ref": _ref(subnet), "ip_address": address}],
        "network_id": "uuid-" + network,
        "network_ref": _ref(network),
    }

    class Disconnected(router_interface.RouterInterface):
        @staticmethod
        def _refs_from_sdk(conn, sdk_res):
            return refs

    port = openstack.network.v2.port.Port(
        id="uuid-port-" + address,
        device_id="uuid-" + router,
        device_owner="network:router_interface",
        fixed_ips=[{"subnet_id": "uuid-" + subnet, "ip_address": address}],
        network_id="uuid-" + network,
    )
    return Disconnected.from_sdk(None, port).data


INTERFACES = [
    # the pre-staged private-subnet on the router the destination already has
    interface("lab-router", "private", "private-subnet", "192.168.100.1"),
    # the same router on a network the destination had before: its subnet is the destination's
    interface("lab-router", "shared-net", "shared-subnet", "10.10.0.1"),
    interface("new-router", "private2", "private2-subnet", "192.168.200.1"),
    interface("other-router", "elsewhere", "elsewhere-subnet", "172.16.0.1"),
]


class Env:
    def __init__(self, root):
        self.root = root
        self.collections = os.path.join(root, "collections")
        target = os.path.join(self.collections, "ansible_collections", "os_migrate", "os_migrate")
        for item in ("plugins", "roles", "playbooks", "meta"):
            shutil.copytree(
                os.path.join(REPO, item),
                os.path.join(target, item),
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        shutil.copy(os.path.join(REPO, "galaxy.yml"), target)
        self.world_file = os.path.join(root, "world.json")
        self.calls_file = os.path.join(root, "calls.jsonl")
        for name in STUBBED:
            with open(os.path.join(target, "plugins", "modules", name + ".py"), "w") as f:
                f.write(STUB % {"name": name, "world": self.world_file, "calls": self.calls_file})
        self.playbooks = os.path.join(target, "playbooks")
        self.data_dir = os.path.join(root, "data")
        os.makedirs(self.data_dir)
        with open(os.path.join(self.data_dir, "router_interfaces.yml"), "w") as f:
            yaml.safe_dump(
                {"os_migrate_version": const.OS_MIGRATE_VERSION, "resources": INTERFACES}, f
            )
        with open(self.world_file, "w") as f:
            json.dump({"routers": SOURCE_ROUTERS}, f)

    def run(self, playbook, **extra_vars):
        if os.path.exists(self.calls_file):
            os.remove(self.calls_file)
        variables = {
            "os_migrate_data_dir": self.data_dir,
            "os_migrate_src_auth": {"auth_url": "https://src.example.invalid:5000/v3"},
            "os_migrate_dst_auth": {"auth_url": "https://dst.example.invalid:5000/v3"},
            "os_migrate_src_filter_current_project": False,
            "os_migrate_dst_filter_current_project": False,
        }
        variables.update(extra_vars)
        vars_file = os.path.join(self.root, "vars.json")
        with open(vars_file, "w") as f:
            json.dump(variables, f)
        home = os.path.join(self.root, "home")
        env = dict(
            os.environ,
            PATH=BIN + os.pathsep + os.environ.get("PATH", ""),
            HOME=home,
            ANSIBLE_HOME=os.path.join(home, ".ansible"),
            ANSIBLE_LOCAL_TEMP=os.path.join(home, "tmp"),
            ANSIBLE_COLLECTIONS_PATH=self.collections,
            ANSIBLE_COLLECTIONS_SCAN_SYS_PATH="false",
            ANSIBLE_NOCOLOR="1",
            ANSIBLE_RETRY_FILES_ENABLED="false",
        )
        proc = subprocess.run(
            [
                ANSIBLE_PLAYBOOK,
                "-i",
                os.path.join(REPO, "inventory", "localhost.yml"),
                os.path.join(self.playbooks, playbook + ".yml"),
                "-e",
                "@" + vars_file,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            env=env,
            timeout=300,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout
        calls = []
        if os.path.exists(self.calls_file):
            with open(self.calls_file) as f:
                calls = [json.loads(line) for line in f]
        return calls


def regexes(*names):
    return [{"regex": "^" + name + "$"} for name in names]


def exported(calls):
    """The ids of the routers whose interfaces the export wrote."""
    return [c["args"]["name"] for c in calls if c["module"] == "export_router_interfaces"]


def imported(calls):
    """(router, network) of each interface the import made."""
    return [
        (
            c["args"]["data"]["params"]["device_ref"]["name"],
            c["args"]["data"]["params"]["network_ref"]["name"],
        )
        for c in calls
        if c["module"] == "import_router_interface"
    ]


@pytest.fixture
def env(tmp_path):
    return Env(str(tmp_path))


def test_the_interfaces_of_a_router_the_destination_already_holds_are_exported(env):
    calls = env.run(
        "export_router_interfaces",
        os_migrate_routers_filter=regexes("new-router"),
        os_migrate_router_interfaces_filter=regexes("new-router", "lab-router"),
    )
    assert exported(calls) == ["uuid-lab-router", "uuid-new-router"]


def test_without_their_own_filter_interfaces_follow_the_routers_filter(env):
    calls = env.run("export_router_interfaces", os_migrate_routers_filter=regexes("lab-router"))
    assert exported(calls) == ["uuid-lab-router"]


def test_only_the_interfaces_on_the_pre_staged_networks_are_imported(env):
    calls = env.run(
        "import_router_interfaces",
        os_migrate_routers_filter=regexes("new-router"),
        os_migrate_router_interfaces_filter=regexes("new-router", "lab-router"),
        os_migrate_router_interfaces_networks_filter=regexes("private", "private2"),
    )
    assert imported(calls) == [("lab-router", "private"), ("new-router", "private2")]


def test_by_default_every_interface_of_the_routers_filter_is_imported(env):
    calls = env.run("import_router_interfaces", os_migrate_routers_filter=regexes("lab-router"))
    assert imported(calls) == [("lab-router", "private"), ("lab-router", "shared-net")]
