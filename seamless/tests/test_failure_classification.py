"""The workload includes of the cold and warm roles print only the VM id (review RV7-02), and a
failed cold export's volume map no volume name (review RV8-05): the executor classifies a failure
by its playbook output's tail (classify_failure), and an include line carrying the whole workload -
names, metadata, tags, a boot volume's image properties such as Nova's os_shutdown_timeout - or a
failure result carrying the tenant's volume names turned a stuck detach, meant to be permanent
(SDD §6.6), transient. Real ansible-playbook runs over the real collection code."""

from __future__ import annotations

import ast
import builtins
import http.server
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest
import yaml

from seamless_migrate.config import find_repo_root
from seamless_migrate.executors.ansible import SERVER_TYPE, TRANSIENT, classify_failure
from seamless_migrate.executors.base import PermanentStepError, TransientStepError

#: a module that runs the cold export's detach of a data volume (OpenstackVolumeExport.
#: _detach_data_volumes_from_source, the real detach_volume_bounded) against a cloud whose
#: detach never ends: Cinder keeps the source VM's attachment, so it fails "Timed out after 1 s"
PROBE = textwrap.dedent(
    """\
    #!/usr/bin/python
    from ansible.module_utils.basic import AnsibleModule
    from ansible_collections.os_migrate.os_migrate.plugins.module_utils.volume_common import (
        OpenstackVolumeExport,
    )


    class _Obj(dict):
        def __getattr__(self, key):
            try:
                return self[key]
            except KeyError:
                raise AttributeError(key)


    class Conn:
        def get_server_by_id(self, sid):
            return _Obj(id=sid, name=sid, image=_Obj(id="img-1"), access_ipv4="192.0.2.1")

        def get_volume_by_id(self, vid):
            return _Obj(id=vid, status="detaching",
                        attachments=[{"server_id": "srv-1", "device": "/dev/vdb"}])

        def detach_volume(self, server, volume, wait):
            pass


    class Shell:
        def __init__(self, *args):
            pass

        def test_ssh_connection(self):
            pass


    class SerServer:
        def migration_params(self):
            return {"boot_disk_copy": False}


    class SourceVolume(OpenstackVolumeExport):
        def __init__(self, conn, budget):
            self.source_instance_id = "srv-1"
            self.ser_server = SerServer()
            super().__init__(conn, "conv-1", "/nonexistent", "cloud-user", "uuid-1",
                             shell_factory=Shell, timeout=budget)
            self.volume_map = {"/dev/vdb": {"source_id": "vol-data"}}


    def main():
        module = AnsibleModule(argument_spec=dict(budget=dict(type="int", default=1)))
        host = SourceVolume(Conn(), module.params["budget"])
        host._detach_data_volumes_from_source()
        module.exit_json(changed=True)


    if __name__ == "__main__":
        main()
    """
)

#: roles/import_workloads: main.yml includes workload.yml for each workload (its loop item is the
#: whole server resource), whose block exposes the volumes and whose rescue ends in a fail
#: the included tasks: expose the volumes, and the rescue's fail - naming the workload by id here,
#: so that only the include line can carry its data
WORKLOAD = textwrap.dedent(
    """\
    - name: Import a workload
      block:
        - name: Expose source volumes
          detach_probe:
            budget: 1
          register: exports
      rescue:
        - name: Fail if there was a problem in the migration
          ansible.builtin.fail:
            msg: "Failed to import {{ item['_info']['id'] }}."
    """
)

#: each role's task that includes the per-workload tasks, by its file and name
INCLUDES = {
    "import_workloads": ("roles/import_workloads/tasks/main.yml", "Import workloads"),
    "import_workloads_warm": (
        "roles/import_workloads_warm/tasks/main.yml",
        "Run the warm action for each workload",
    ),
}


def _include_task(role: str) -> dict:
    """The role's own include task, its loop over the test's workloads and its target the test's
    workload.yml - everything else, loop_control included, as the role has it."""
    path, name = INCLUDES[role]
    task = next(
        t for t in yaml.safe_load((find_repo_root() / path).read_text()) if t.get("name") == name
    )
    task = {k: v for k, v in task.items() if k not in ("when", "tags")}
    task["ansible.builtin.include_tasks"] = "workload.yml"
    task["loop"] = "{{ workloads }}"
    return task


def _playbook() -> str:
    playbook = shutil.which("ansible-playbook", path=str(Path(sys.executable).parent))
    if playbook is None:
        pytest.skip("needs ansible-core next to the interpreter")
    return playbook


def _collections(tmp_path: Path) -> Path:
    """A collections path whose os_migrate.os_migrate is this repository."""
    root = tmp_path / "collections"
    if not root.exists():
        namespace = root / "ansible_collections" / "os_migrate"
        namespace.mkdir(parents=True)
        (namespace / "os_migrate").symlink_to(find_repo_root(), target_is_directory=True)
    return root


def _run_playbook(tmp_path: Path, playbook: str, work: Path) -> str:
    """Run work/play.yml; its output as AnsibleExecutor._run_playbook reads it."""
    home = tmp_path / "home"
    env = {
        "PATH": f"{Path(playbook).parent}:/usr/bin:/bin",
        "HOME": str(home),
        "ANSIBLE_COLLECTIONS_PATH": str(_collections(tmp_path)),
        "ANSIBLE_HOME": str(home / ".ansible"),
        "ANSIBLE_LOCAL_TEMP": str(home / ".ansible" / "tmp"),
        "ANSIBLE_REMOTE_TEMP": str(home / ".ansible" / "tmp"),
        "ANSIBLE_RETRY_FILES_ENABLED": "0",
        "ANSIBLE_NOCOLOR": "1",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    run = subprocess.run(
        [playbook, "play.yml"],
        cwd=work,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,  # as AnsibleExecutor._run_playbook reads it
        text=True,
        timeout=180,
        check=False,
    )
    assert run.returncode != 0, run.stdout
    return run.stdout


def _import_output(tmp_path: Path, role: str, workload: dict) -> str:
    playbook = _playbook()
    work = tmp_path / "work"
    (work / "library").mkdir(parents=True)
    (work / "library" / "detach_probe.py").write_text(PROBE)
    (work / "workload.yml").write_text(WORKLOAD)
    (work / "play.yml").write_text(
        yaml.safe_dump(
            [
                {
                    "name": "Import workloads",
                    "hosts": "localhost",
                    "connection": "local",
                    "gather_facts": False,
                    "vars": {"workloads": [workload]},
                    "tasks": [_include_task(role)],
                }
            ],
            sort_keys=False,
        )
    )
    output = _run_playbook(tmp_path, playbook, work)
    assert "Timed out after 1 s waiting to detach volume vol-data from server srv-1" in output
    return output


def _workload(name: str, image_properties: dict) -> dict:
    return {
        "type": SERVER_TYPE,
        "_info": {"id": "srv-1"},
        "_migration_params": {"boot_disk_copy": False, "data_copy": True},
        "params": {
            "name": name,
            "metadata": {"owner": "finance"},
            # os-migrate's ServerVolume params: the boot volume carries the Glance properties of
            # the image it was made from (volume_image_metadata)
            "volumes": [
                {
                    "_info": {"id": "vol-root"},
                    "params": {"name": "root", "volume_image_metadata": image_properties},
                },
                {"_info": {"id": "vol-data"}, "params": {"name": "data"}},
            ],
        },
    }


@pytest.mark.parametrize("role", sorted(INCLUDES))
def test_a_stuck_detach_fails_permanently_whatever_the_workload_data_holds(tmp_path, role):
    """The include line names the workload by its id only: a VM whose name and boot image
    properties say "timeout" - Nova's standard os_shutdown_timeout - adds nothing transient to it,
    and the stuck detach fails permanently through this stand-in rescue. The roles' own rescue
    messages and progress lines still name the VM - owner question q8 (review RV36A-01)."""
    workload = _workload("web-timeout-01", {"os_distro": "rhel", "os_shutdown_timeout": "60"})

    output = _import_output(tmp_path, role, workload)

    included = [line for line in output.splitlines() if line.startswith("included:")]
    assert included and all(line.endswith("(item=srv-1)") for line in included), included
    assert classify_failure(output) is PermanentStepError


#: the real import_workload_export_volumes on the collection's fakes, its data volume named by
#: argv[1]: a cold export whose detach of that volume never ends (Cinder keeps the source VM's
#: attachment) fails; prints the module's failure result
EXPORT_FAILURE = textwrap.dedent(
    """\
    import json
    import sys
    from unittest import mock

    from ansible_collections.os_migrate.os_migrate.plugins.module_utils import volume_common
    from ansible_collections.os_migrate.os_migrate.plugins.modules import (
        import_workload_export_volumes as export,
    )
    from ansible_collections.os_migrate.os_migrate.tests.unit import fake_openstack as fake

    name = sys.argv[1]
    src = fake.FakeCloud("src")
    src.add_conversion_host("src-conv", "10.0.0.10")
    src.add_server("srv-1", "vm1")
    src.servers["srv-1"].status = "SHUTOFF"
    src.add_volume("vol-root", "vm1-root", 10, bootable=True, server_id="srv-1", device="/dev/vda")
    src.add_volume("vol-data", name, 10, server_id="srv-1", device="/dev/vdb")
    src.detach_volume = lambda server, volume, wait=True, timeout=None: None
    data = fake.workload_data(volumes=[
        fake.server_volume_data("vol-root", "vm1-root", 10, "/dev/vda", "srv-1", bootable=True),
        fake.server_volume_data("vol-data", name, 10, "/dev/vdb", "srv-1"),
    ])
    args = {"conversion_host": {"id": "src-conv"}, "ssh_key_path": "/keys/k",
            "ssh_user": "cloud-user", "timeout": 2, "data": data}
    with mock.patch.object(volume_common.time, "sleep"):
        result = fake.run_module(export, args, src, fake.ShellFactory([src]))
    for key in ("_exit_code", "_connected", "failed", "invocation"):
        result.pop(key, None)
    print(json.dumps(result))
    """
)

#: a module failing with the result a real module run failed with
FAIL_AS = textwrap.dedent(
    """\
    #!/usr/bin/python
    import json

    from ansible.module_utils.basic import AnsibleModule


    def main():
        module = AnsibleModule(argument_spec=dict(result_file=dict(type="path", required=True)))
        with open(module.params["result_file"]) as handle:
            module.fail_json(**json.load(handle))


    if __name__ == "__main__":
        main()
    """
)


def _export_failure(tmp_path: Path, volume_name: str) -> Path:
    """The real export module's failure result for the stuck detach, in a file."""
    run = subprocess.run(
        [sys.executable, "-c", EXPORT_FAILURE, volume_name],
        env={
            **os.environ,
            "PYTHONPATH": str(_collections(tmp_path)),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    assert (
        result["msg"] == "Timed out after 2 s waiting to detach volume vol-data from server srv-1"
    )
    path = tmp_path / "result.json"
    path.write_text(json.dumps(result))
    return path


@pytest.mark.parametrize("volume_name", ["vm1-data", "db-timeout-archive"])
def test_a_failed_exports_volume_names_never_make_a_stuck_detach_transient(tmp_path, volume_name):
    """The cold export fails with its volume map, for the role's rescue, and Ansible prints that
    result on the task's line: the same stuck detach was permanent for a data volume named
    "vm1-data" and transient for one named "db-timeout-archive". The map leaves the names out."""
    result_file = _export_failure(tmp_path, volume_name)
    work = tmp_path / "work"
    (work / "library").mkdir(parents=True)
    (work / "library" / "fail_as.py").write_text(FAIL_AS)
    task = {
        "name": "Import a workload",
        "block": [
            {
                "name": "Expose source volumes",
                "fail_as": {"result_file": str(result_file)},
                "register": "exports",
            }
        ],
        "rescue": [
            {
                "name": "Fail if there was a problem in the migration",
                "ansible.builtin.fail": {"msg": "Failed to import srv-1."},
            }
        ],
    }
    play = {
        "name": "Import workloads",
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "tasks": [task],
    }
    (work / "play.yml").write_text(yaml.safe_dump([play], sort_keys=False))

    output = _run_playbook(tmp_path, _playbook(), work)

    assert "Timed out after 2 s waiting to detach volume vol-data from server srv-1" in output
    assert volume_name not in output, output
    assert classify_failure(output) is PermanentStepError


#: the real export module on the collection's fakes (test_cold_export_failure's source host): its
#: NBD server's start on the conversion host goes through the real RemoteShell.cmd_out, whose ssh
#: exits with the status given - 255 ssh's own failure, any other the remote command's; prints the
#: module's failure result
NBD_START_FAILURE = textwrap.dedent(
    """\
    import json
    import subprocess
    import sys
    from unittest import mock

    from ansible_collections.os_migrate.os_migrate.plugins.module_utils import volume_common
    from ansible_collections.os_migrate.os_migrate.plugins.modules import (
        import_workload_export_volumes as export,
    )
    from ansible_collections.os_migrate.os_migrate.tests.unit import fake_openstack as fake
    from ansible_collections.os_migrate.os_migrate.tests.unit import (
        test_cold_export_failure as cold,
    )

    status = int(sys.argv[1])
    RealShell = volume_common.RemoteShell  # run_module patches the name with the factory


    class NbdServerFails(cold.SourceHost):
        def __call__(self, address, ssh_user, key_path=None):
            shell = super().__call__(address, ssh_user, key_path)
            out = shell.cmd_out
            real = RealShell(address, ssh_user, key_path)

            def ssh_exits(args, **kwargs):
                raise subprocess.CalledProcessError(status, args)

            def cmd_out(command, **kwargs):
                if "nbdkit" in command and "--readonly" in command:
                    with mock.patch.object(volume_common.subprocess, "check_output", ssh_exits):
                        return real.cmd_out(command, **kwargs)
                return out(command, **kwargs)

            shell.cmd_out = cmd_out
            return shell


    src, data = cold._boot_from_volume_vm()
    with mock.patch.object(volume_common.time, "sleep"):
        result = fake.run_module(export, dict(cold.COMMON, data=data), src, NbdServerFails(src))
    for key in ("_exit_code", "_connected", "failed", "invocation"):
        result.pop(key, None)
    print(json.dumps(result))
    """
)


@pytest.mark.parametrize(
    ("status", "expected"),
    [(1, PermanentStepError), (255, TransientStepError), (-9, TransientStepError)],
    ids=["the remote command fails by itself", "ssh fails", "ssh killed by a signal"],
)
def test_a_remote_command_failing_by_itself_stays_permanent_and_ssh_failing_transient(
    tmp_path, status, expected
):
    """SDD §6.6 (reviews RV15-01, RV42B-02, RV43B-05): the cold export's NBD server fails to start
    on the conversion host with the source VM stopped. Its error quoted ssh's whole command line,
    `-o ConnectTimeout=10` among its options, which TRANSIENT reads as a "timeout": a failure no
    retry fixes was retried, another export with the source stopped. A remote command failing by
    itself names its program and status and stays permanent; ssh's own failure (255), and ssh
    killed by a signal on the host that runs it (no remote command failed), keep its command line,
    retried as transient as §6.6 relies on."""
    run = subprocess.run(
        [sys.executable, "-c", NBD_START_FAILURE, str(status)],
        env={
            **os.environ,
            "PYTHONPATH": str(_collections(tmp_path)),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    result_file = tmp_path / "result.json"
    result_file.write_text(run.stdout)
    work = tmp_path / "work"
    (work / "library").mkdir(parents=True)
    (work / "library" / "fail_as.py").write_text(FAIL_AS)
    task = {
        "name": "Import a workload",
        "block": [
            {
                "name": "Expose source volumes",
                "fail_as": {"result_file": str(result_file)},
                "register": "exports",
            }
        ],
        "rescue": [
            {
                "name": "Fail if there was a problem in the migration",
                "ansible.builtin.fail": {"msg": "Failed to import srv-1."},
            }
        ],
    }
    play = {
        "name": "Import workloads",
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "tasks": [task],
    }
    (work / "play.yml").write_text(yaml.safe_dump([play], sort_keys=False))

    output = _run_playbook(tmp_path, _playbook(), work)

    # ssh's command line only where ssh itself failed or was killed - no remote command failed
    assert ("ConnectTimeout" in output) is (status == 255 or status < 0), output[-2000:]
    assert classify_failure(output) is expected


def _collection_error_classes() -> dict[str, str]:
    """Every exception class the collection's plugins define, by name, with its file: a class
    deriving from a built-in exception, from another such class, or from a library one named
    ...Error or ...Exception."""
    bases: dict[str, tuple[list[str], str]] = {}
    for path in sorted((find_repo_root() / "plugins").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ClassDef):
                names = [ast.unparse(b).rsplit(".", 1)[-1] for b in node.bases]
                bases[node.name] = (names, str(path.relative_to(find_repo_root())))

    def is_error(name: str, seen: frozenset[str] = frozenset()) -> bool:
        if isinstance(getattr(builtins, name, None), type) and issubclass(
            getattr(builtins, name), BaseException
        ):
            return True
        if name in bases and name not in seen:
            return any(is_error(base, seen | {name}) for base in bases[name][0])
        return name.endswith(("Error", "Exception"))

    return {name: path for name, (_, path) in bases.items() if is_error(name)}


def test_no_collection_error_reads_transient_by_its_class_name():
    """SDD §6.6 (owner question q8, review RV35A-01): ansible-core before 2.19 - the image's and
    CI's pin - prints an escaped exception's qualified class name in the task output the executor
    classifies, so an error class of the collection whose name matches TRANSIENT turns every
    failure it raises transient - a stuck detach retried with the cold source stopped. None may."""
    errors = _collection_error_classes()
    assert "ConversionHostUnreachable" in errors and "DiskIdentityError" in errors
    assert {name: path for name, path in errors.items() if TRANSIENT.search(name)} == {}


def _what_ansible_core_prints_of_the_collection() -> dict[str, str]:
    """What ansible-core before 2.19 can print of the collection's code in the output the executor
    classifies, with the file defining it: a raised class qualified by its module's dotted path
    (ansible_collections.os_migrate.os_migrate.plugins.<dir>.<module>.<Class>), and an escaped
    error's traceback - each frame's file path and function or method name."""
    root = find_repo_root()
    found: dict[str, str] = {}
    for path in sorted((root / "plugins").rglob("*.py")):
        relative = path.relative_to(root)
        module = ".".join(relative.with_suffix("").parts)
        found[module] = str(relative)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ClassDef):
                found[f"{module}.{node.name}"] = str(relative)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # a frame is its file and its function: kept apart per file (review RV37B-02)
                found[f"{relative}:{node.name}"] = str(relative)
    return found


def test_nothing_ansible_core_prints_of_the_collection_reads_transient():
    """SDD §6.6 (owner question q8, reviews RV35A-01, RV36A-02, RV41A-09): beside a raised class's
    own name, ansible-core before 2.19 prints its module path, and an escaped error's traceback
    names each frame's file and function - a module, class, function or method of the collection
    whose name matches TRANSIENT so turns a permanent failure transient, a stuck detach retried
    with the cold source stopped. None may: any expression can raise out of its own frame (an
    index, a call), so no predicate is "raising nothing" for sure - the one that read so was
    renamed."""
    found = _what_ansible_core_prints_of_the_collection()
    assert "plugins.module_utils.volume_common.DetachStuck" in found
    assert "plugins/module_utils/volume_common.py:wait_for_lock" in found
    assert {name: path for name, path in found.items() if TRANSIENT.search(name)} == {}


@pytest.mark.parametrize(
    "path, mutate",
    [
        (
            "plugins/module_utils/blocksync.py",
            lambda text: (
                text
                + '\n\ndef is_timeout(err):\n    raise RuntimeError(f"Volume {err} is stuck")\n'
            ),
        ),
        (
            "plugins/module_utils/volume_common.py",
            lambda text: text.replace("def gave_up_waiting(err):", "def is_timeout(err):", 1),
        ),
        (
            "plugins/module_utils/volume_common.py",
            lambda text: text + '\n\ndef index_timeout(err):\n    return err.args[0] == "late"\n',
        ),
    ],
    ids=[
        "a raising is_timeout in another module",
        "the predicate named after a timeout again",
        "a predicate that raises by an index",
    ],
)
def test_the_transient_guard_flags_every_name_that_reads_transient(
    tmp_path, monkeypatch, path, mutate
):
    """Reviews RV36A-02, RV37B-02, RV41A-09: a function of the collection whose name matches
    TRANSIENT fails the guard - raising or not: an expression such as `err.args[0]` raises out of
    its frame without a raise statement, and the 2.18 traceback prints that frame's name."""
    root = tmp_path / "repo"
    shutil.copytree(find_repo_root() / "plugins", root / "plugins")
    target = root / path
    target.write_text(mutate(target.read_text(encoding="utf-8")), encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "find_repo_root", lambda: root)
    with pytest.raises(AssertionError):
        test_nothing_ansible_core_prints_of_the_collection_reads_transient()


#: the collection's refusals (SDD §6.6) in the words its modules fail with: argv[1] the kind -
#: "key", a host key refused, or "link" -, argv[2] a known_hosts file that pins the source host;
#: prints the module's failure result
REFUSAL = textwrap.dedent(
    """\
    import json
    import sys

    from ansible_collections.os_migrate.os_migrate.plugins.module_utils import volume_common

    kind, known_hosts = sys.argv[1:3]
    if kind == "key":
        shell = volume_common.RemoteShell(
            "192.0.2.21", "cloud-user", known_hosts=known_hosts, side="source", server="srv-src-9"
        )
        said = "\\n".join([
            "@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @",
            "The fingerprint for the ED25519 key sent by the remote host is",
            "SHA256:" + "A" * 43 + ".",
            "Host key verification failed.",
        ])
        message = shell._refusal(volume_common.refused_host_key(said))
    else:
        message = str(volume_common.link_refused("192.0.2.21", "Permission denied (publickey)"))
    print(json.dumps({"msg": message}))
    """
)

#: what an earlier task of the run printed, which TRANSIENT reads as transient
RETRIED = "the last pass met a Timeout, then HTTP 503 and a Connection reset: retried"


def _collection_refusal(tmp_path: Path, kind: str) -> Path:
    """The collection's own refusal message of ``kind``, as a module's failure result in a
    file."""
    from seamless_migrate.security.host_keys import KnownHost, write_known_hosts
    from tests.key_support import public_key

    known_hosts = tmp_path / "known_hosts"
    write_known_hosts(known_hosts, [KnownHost("os_migrate_conv_src", None, (public_key(1),))])
    run = subprocess.run(
        [sys.executable, "-c", REFUSAL, kind, str(known_hosts)],
        env={
            **os.environ,
            "PYTHONPATH": str(_collections(tmp_path)),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    path = tmp_path / f"{kind}-refusal.json"
    path.write_text(run.stdout)
    return path


def _failing_with(tmp_path: Path, result_file: Path) -> str:
    """A run that printed something TRANSIENT reads, then failed with the module result in
    ``result_file``: its output."""
    work = tmp_path / "work"
    (work / "library").mkdir(parents=True)
    (work / "library" / "fail_as.py").write_text(FAIL_AS)
    play = {
        "name": "Import workloads",
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "tasks": [
            {"name": "Report the last pass", "ansible.builtin.debug": {"msg": RETRIED}},
            {"name": "Transfer the volumes", "fail_as": {"result_file": str(result_file)}},
        ],
    }
    (work / "play.yml").write_text(yaml.safe_dump([play], sort_keys=False))
    return _run_playbook(tmp_path, _playbook(), work)


def _unreachable_with(tmp_path: Path, said: str) -> str:
    """A run that printed something TRANSIENT reads, then met a conversion host whose ssh - a
    stand-in for OpenSSH's client, which prints ``said`` and exits 255 as ssh does on a refusal -
    refused it: Ansible's unreachable message carries ssh's words. Its output."""
    work = tmp_path / "work"
    work.mkdir(parents=True)
    ssh = work / "ssh"
    ssh.write_text("#!/bin/sh\ncat >&2 <<'SAID'\n" + said + "\nSAID\nexit 255\n")
    ssh.chmod(0o755)
    plays = [
        {
            "name": "Add the conversion host",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "tasks": [
                {"name": "Report the last pass", "ansible.builtin.debug": {"msg": RETRIED}},
                {
                    "name": "Add conversion host to inventory",
                    "ansible.builtin.add_host": {
                        "name": "os_migrate_conv_dst",
                        "ansible_host": "192.0.2.10",
                        "ansible_user": "cloud-user",
                        "ansible_connection": "ssh",
                        "ansible_ssh_executable": str(ssh),
                    },
                },
            ],
        },
        {
            "name": "Configure destination conversion host",
            "hosts": "os_migrate_conv_dst",
            "gather_facts": False,
            "tasks": [{"name": "Reach the host", "ansible.builtin.ping": {}}],
        },
    ]
    (work / "play.yml").write_text(yaml.safe_dump(plays, sort_keys=False))
    return _run_playbook(tmp_path, _playbook(), work)


@pytest.mark.parametrize(
    "case",
    ["the collection's refusal", "Host key verification failed.", "no matching host key type"],
)
def test_a_refused_host_key_is_permanent_whatever_else_the_output_says(tmp_path, case):
    """SDD §7.2, §26.5 (plan task ST5): an output that names a refused host key fails the run
    permanently, whatever else it holds - here a Timeout, an HTTP 503 and a Connection reset an
    earlier task printed, which TRANSIENT reads: the refusal is read before the transient
    patterns. The collection's refusal ("host key refused: ...", §6.6), and ssh's own words as
    Ansible's unreachable message carries them: "Host key verification failed." and "no matching
    host key type found". Real ansible-playbook runs."""
    if case == "the collection's refusal":
        output = _failing_with(tmp_path, _collection_refusal(tmp_path, "key"))
        assert "host key refused: the source conversion host (os_migrate_conv_src, server" in output
    elif case == "Host key verification failed.":
        output = _unreachable_with(
            tmp_path,
            "No ED25519 host key is known for os_migrate_conv_dst and you have requested strict "
            "checking.\nHost key verification failed.",
        )
        assert "UNREACHABLE!" in output and "Host key verification failed." in output
    else:
        output = _unreachable_with(
            tmp_path,
            "Unable to negotiate with 192.0.2.10 port 22: no matching host key type found. "
            "Their offer: ssh-rsa",
        )
        assert "UNREACHABLE!" in output and "no matching host key type found" in output
    assert TRANSIENT.search(output[-8000:]), output[-2000:]
    assert classify_failure(output) is PermanentStepError


@pytest.mark.parametrize("carried", [False, True], ids=["the transfer's", "the warm sync's"])
def test_a_refused_link_is_permanent(tmp_path, carried):
    """SDD §7.2, §26.5 (plan task ST5): the collection's refusal of the link by the source
    conversion host ("link refused by the source conversion host ...", §6.6) - the cold transfer's
    message, or a warm sync's failure that carries it - fails the run permanently, whatever else
    the output holds."""
    result_file = _collection_refusal(tmp_path, "link")
    refusal = json.loads(result_file.read_text())["msg"]
    assert refusal == (
        "link refused by the source conversion host (os_migrate_conv_src at 192.0.2.21): "
        "Permission denied (publickey)"
    )
    if carried:
        message = f"the warm sync of /dev/vdb failed: {refusal}; the receiver exited 1"
        result_file.write_text(json.dumps({"msg": message}))
    output = _failing_with(tmp_path, result_file)
    assert refusal in output
    assert TRANSIENT.search(output[-8000:]), output[-2000:]
    assert classify_failure(output) is PermanentStepError


#: a module whose Nova call meets HAProxy's 503 page while no nova-api answers, through the real
#: openstacksdk's raise_from_response (lab finding #44): its option ``escape`` says whether it
#: fails as the role fails a warm cutover - its message carrying the error - or lets the
#: HttpException escape, a module failure whose traceback the output carries
SDK_503 = textwrap.dedent(
    """\
    #!/usr/bin/python
    import requests
    from ansible.module_utils.basic import AnsibleModule
    from openstack import exceptions

    URL = "https://overcloud.example:13774/v2.1/servers/00000000-0000-4000-8000-000000000044"
    PAGE = (
        "<html><body><h1>503 Service Unavailable</h1>\\n"
        "No server is available to handle this request.\\n"
        "</body></html>\\n"
    )


    def main():
        module = AnsibleModule(argument_spec=dict(escape=dict(type="bool", required=True)))
        response = requests.Response()
        response.status_code = 503
        response.reason = "Service Unavailable"
        response.headers["content-type"] = "text/html"
        response._content = PAGE.encode()
        response.url = URL
        response.request = requests.Request("GET", URL).prepare()
        if module.params["escape"]:
            exceptions.raise_from_response(response)
        try:
            exceptions.raise_from_response(response, error_message="No Server found for srv-1")
        except exceptions.HttpException as exc:
            module.fail_json(msg=f"Warm cutover of web-01 failed: {exc}")


    if __name__ == "__main__":
        main()
    """
)


@pytest.mark.parametrize("escape", [False, True], ids=["the role's message", "a module failure"])
def test_openstacksdks_503_fails_a_run_transiently(tmp_path, escape):
    """SDD §7.2 (lab finding #44, LAB-W16): a Nova call that met HAProxy's 503 page while
    nova-api was down failed a warm cutover for good - openstacksdk says "503 Service Unavailable"
    where keystoneauth says "HTTP 503" -, and a cold cutover's source cleanup crashed in the same
    window, its escaped error in the output (a MODULE FAILURE's traceback before ansible-core
    2.19). Both fail the run transiently, retried. Real ansible-playbook runs over the real
    openstacksdk's error."""
    pytest.importorskip("openstack")
    work = tmp_path / "work"
    (work / "library").mkdir(parents=True)
    (work / "library" / "sdk_503.py").write_text(SDK_503)
    play = {
        "name": "Import workloads",
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "tasks": [{"name": "Wait for the source to stop", "sdk_503": {"escape": escape}}],
    }
    (work / "play.yml").write_text(yaml.safe_dump([play], sort_keys=False))

    output = _run_playbook(tmp_path, _playbook(), work)

    assert "503 Service Unavailable: No server is available to handle this request." in output
    if escape:
        assert "HttpException: 503: Server Error for url: " in output, output[-2000:]
    else:
        assert "Warm cutover of web-01 failed: No Server found for srv-1: " in output
    assert classify_failure(output) is TransientStepError, output[-2000:]


#: a security group rule as os-migrate exports it (synthetic names and ids)
RULE = {
    "type": "openstack.network.SecurityGroupRule",
    "params": {
        "description": "web",
        "direction": "ingress",
        "ether_type": "IPv4",
        "port_range_max": 443,
        "port_range_min": 443,
        "protocol": "tcp",
        "remote_group_ref": None,
        "remote_ip_prefix": "0.0.0.0/0",
        "security_group_ref": {
            "name": "web-sg",
            "project_name": "tc01-a",
            "domain_name": "Default",
        },
    },
    "_info": {"id": "rule-1", "project_id": "project-tc01", "security_group_id": "sg-1"},
}


class _Keystone(http.server.BaseHTTPRequestHandler):
    """Keystone, and the cloud's APIs, behind a route that drops requests: POST /v3/auth/tokens
    answers a token whose catalog puts the identity and network services at this server, or the
    server's ``status`` with Keystone's error; the services' version discovery is answered; every
    other request's connection is closed without a response, as RHOSO's route dropped a
    pre-staging's request while Neutron answered every request it got (lab finding #47)."""

    def _answer(self, status: int, body: dict, headers: dict[str, str] | None = None) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        if self.path != "/v3/auth/tokens":
            return  # no response: the server closes the connection
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        status = self.server.status  # type: ignore[attr-defined]
        if status != 201:
            message = "The request you have made requires authentication."
            error = {"code": status, "title": "Unauthorized", "message": message}
            self._answer(status, {"error": error})
            return
        url = "http://{}:{}".format(*self.server.server_address[:2])
        catalog = [
            {
                "id": f"service-{kind}",
                "type": kind,
                "name": kind,
                "endpoints": [
                    {
                        "id": f"endpoint-{kind}",
                        "interface": "public",
                        "region": "regionOne",
                        "region_id": "regionOne",
                        "url": url + path,
                    }
                ],
            }
            for kind, path in (("identity", "/v3"), ("network", "/network"))
        ]
        scope = {"id": "project-tc01", "name": "tc01-a", "domain": {"id": "default"}}
        token = {
            "methods": ["application_credential"],
            "expires_at": "2099-01-01T00:00:00.000000Z",
            "issued_at": "2026-12-16T05:25:00.000000Z",
            "user": {"id": "user-tc01", "name": "tc01", "domain": {"id": "default"}},
            "project": scope,
            "roles": [{"id": "role-member", "name": "member"}],
            "catalog": catalog,
        }
        self._answer(201, {"token": token}, {"X-Subject-Token": "synthetic-token"})

    def do_GET(self) -> None:
        path = self.path.split("?")[0].rstrip("/")
        url = "http://{}:{}".format(*self.server.server_address[:2])
        if path == "/v3":
            self._answer(200, {"version": _version("v3.14", "stable", f"{url}/v3/")})
        elif path in ("/network", "/network/v2.0"):
            versions = [_version("v2.0", "CURRENT", f"{url}/network/v2.0/")]
            self._answer(200, {"versions": versions})
        # else no response: the server closes the connection

    def do_PUT(self) -> None:
        pass

    def do_DELETE(self) -> None:
        pass

    def log_message(self, *args: object) -> None:
        pass


def _version(version_id: str, status: str, href: str) -> dict:
    """A version as an API's version discovery lists it."""
    return {"id": version_id, "status": status, "links": [{"rel": "self", "href": href}]}


@pytest.mark.parametrize(
    "keystone_status, transient",
    [(201, True), (401, False)],
    ids=["a dropped connection", "an expired credential"],
)
def test_a_dropped_connection_is_retried_and_a_refused_credential_is_not(
    tmp_path, keystone_status, transient
):
    """SDD §7.1, §7.2 (lab findings #41, #47): the collection's real security group rule import
    signs in at a Keystone of the test process whose cloud closes the connection of every call
    without a response, as RHOSO's route dropped a pre-staging's request. The module
    fails naming keystoneauth's ConnectFailure and the dropped connection, never a traceback, and
    the run is retried; with a credential Keystone refuses (an expired one: 401) it fails at its
    sign-in, naming the cloud and the status, and the run fails for good. Real ansible-playbook
    runs over the real collection, openstacksdk and keystoneauth."""
    pytest.importorskip("openstack")
    playbook = _playbook()
    keystone = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Keystone)
    keystone.status = keystone_status  # type: ignore[attr-defined]
    threading.Thread(target=keystone.serve_forever, daemon=True).start()
    try:
        work = tmp_path / "work"
        work.mkdir()
        (work / "clouds.yaml").write_text(
            yaml.safe_dump(
                {
                    "clouds": {
                        "dst": {
                            "auth_type": "v3applicationcredential",
                            "auth": {
                                "auth_url": f"http://127.0.0.1:{keystone.server_address[1]}/v3",
                                "application_credential_id": "0f1e2d3c4b5a69788796a5b4c3d2e1f0",
                                "application_credential_secret": "synthetic-not-a-secret",
                            },
                            "region_name": "regionOne",
                        }
                    }
                }
            )
        )
        play = {
            "name": "Import security group rules",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "environment": {"OS_CLIENT_CONFIG_FILE": str(work / "clouds.yaml")},
            "tasks": [
                {
                    "name": "Import security group rule",
                    "os_migrate.os_migrate.import_security_group_rule": {
                        "cloud": "dst",
                        "data": RULE,
                    },
                }
            ],
        }
        (work / "play.yml").write_text(yaml.safe_dump([play], sort_keys=False))
        output = _run_playbook(tmp_path, playbook, work)
    finally:
        keystone.shutdown()
        keystone.server_close()

    assert "MODULE FAILURE" not in output and "Traceback" not in output, output[-3000:]
    if transient:
        assert "ConnectFailure: Unable to establish connection to http://127.0.0.1:" in output
        assert "('Connection aborted.', RemoteDisconnected(" in output, output[-3000:]
        assert classify_failure(output) is TransientStepError, output[-3000:]
    else:
        said = "the sign-in to cloud 'dst' failed: HTTP 401 Unauthorized - Keystone refused its"
        assert said in output, output[-3000:]
        assert "0f1e2d3c4b5a69788796a5b4c3d2e1f0" not in output
        assert classify_failure(output) is PermanentStepError, output[-3000:]
