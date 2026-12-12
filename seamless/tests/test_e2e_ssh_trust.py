"""The SSH trust drill, ``tests/e2e/ssh-trust.sh``, against fakes (SDD §26.9, QASuite S-10, S-11,
plan task ST9): it runs the lab's half of S-10 (a rogue sshd at a conversion host's address, in a
cutover before the stop) and of S-11 (the link key's refusals from the destination host), records
the images' versions, and prints what it saw. The fakes stand in for curl, ssh and ssh-keyscan: a
drill that reported PASS whatever they answered would prove nothing.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from seamless_migrate.config import find_repo_root

ROOT = find_repo_root()
DRILL = ROOT / "tests" / "e2e" / "ssh-trust.sh"

PINNED = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPinnedPinnedPinnedPinnedPinnedPinnedPinnedPinn"
ROGUE = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIRogueRogueRogueRogueRogueRogueRogueRogueRogu"
# the migration's error as the API records a refused cutover: the step's name, the run's failure
# (the playbook, its exit, Ansible's fatal line) and inside it the collection's reason (SDD §7.2,
# §26.5), as the 0.5.0-rc.6 lab run recorded it
REASON = (
    "host key refused: the source conversion host (os_migrate_conv_src, server srv-1 at "
    "203.0.113.5) presented SHA256:rogue, not its pinned key SHA256:pinned"
)
REFUSAL = (
    "cutover: import_workloads_cutover.yml failed (exit 2): fatal: [localhost]: FAILED! => "
    '{"changed": false, "msg": "Warm cutover of vm-1 failed: ' + REASON + '"}'
)

FAKE_CURL = r'''#!/usr/bin/env python3
"""curl, as the drill calls it: the API's answers come from the scenario's state directory."""
import json, os, sys
args = sys.argv[1:]
method = "GET"
url = None
i = 0
while i < len(args):
    a = args[i]
    if a == "-X":
        method = args[i + 1]; i += 2; continue
    if a in ("-H", "-m", "-d", "-o"):
        i += 2; continue
    if a.startswith("http"):
        url = a
    i += 1
state = os.environ["FAKE_STATE"]
path, _, query = url.partition("?")
route = path.split("/api/v1", 1)[1]
def load(name):
    with open(os.path.join(state, name)) as f:
        return json.load(f)
def save(name, value):
    with open(os.path.join(state, name), "w") as f:
        json.dump(value, f)
if route.startswith("/migrations/"):
    mid = route.split("/")[2]
    m = load("migration.json")
    scenario = os.environ.get("FAKE_CUTOVER")
    def refuse():
        m.update(phase="failed", error=os.environ["FAKE_REFUSAL"])
        events = load("events.json")
        seq = max(e["seq"] for e in events) + 1
        data = {"side": "source", "pinned": ["SHA256:pinned"], "offered": "SHA256:rogue"}
        events.append({"seq": seq, "kind": "conversion_host.key_refused",
                       "migration_id": mid, "data": data})
        save("events.json", events)
    if method == "POST" and route.endswith("/cutover"):
        # the scenario decides what the run did with the rogue key
        if scenario == "accepted":
            m.update(phase="cutover", downtime_started_at="2026-10-29T10:00:00Z")
        elif scenario in ("refused_in_cutover", "accepted_in_cutover"):
            # SDD 26.5: the cutover checks its hosts inside its cutover phase, before the stop
            m.update(phase="cutover", reads=0)
        else:
            refuse()
        save("migration.json", m)
    elif method == "GET" and m.get("phase") == "cutover" and "reads" in m:
        # a few reads later the check has ended: the refusal, or the stop
        m["reads"] += 1
        if m["reads"] >= 3:
            if scenario == "refused_in_cutover":
                refuse()
            else:
                m["downtime_started_at"] = "2026-10-29T10:00:00Z"
            del m["reads"]
        save("migration.json", m)
    print(json.dumps(m))
elif route.startswith("/plans/"):
    print(json.dumps({"id": "plan-1", "source_provider_id": "src-1"}))
elif route.startswith("/providers/"):
    pin = {"server_id": "srv-1", "keys": [os.environ["FAKE_PINNED"]], "source": "injected",
           "pinned_at": "2026-10-29T09:00:00Z"}
    print(json.dumps({"id": "src-1", "conversion_host_pin": pin}))
elif route == "/events":
    events = load("events.json")
    if "tail=true" in query:
        events = events[-1:]
    print(json.dumps(events))
else:
    sys.exit(22)
'''

FAKE_SSH = r'''#!/usr/bin/env python3
"""ssh, as the drill calls it: the last argument is the remote command; the scenario answers it."""
import os, sys
command = sys.argv[-1]
if "os-release" in command:
    host = next(a for a in sys.argv[1:] if "@" in a).split("@")[1]
    pairs = os.environ.get("FAKE_VERSIONS", "").split(";")
    versions = dict(pair.split("=", 1) for pair in pairs if pair)
    if host not in versions:
        print("ssh: connect to host %s port 22: No route to host" % host, file=sys.stderr)
        sys.exit(255)
    lines = versions[host].split("|")
    if "$PRETTY_NAME" in command:
        # the remote login shell expands it inside double quotes before os-release is read
        lines = ["PRETTY_NAME=" if l.startswith("PRETTY_NAME=") else l for l in lines
                 if not l.startswith(("NAME=", "VERSION_ID="))]
    print("\n".join(lines))
    sys.exit(0)
if os.environ.get("FAKE_LINK_KEY") == "refused" and command.startswith(("ssh -i", "scp -i")):
    # the run's link is gone (its key removed, its entry with it) or never was: sshd refuses the
    # key itself, so every check would look refused without one having run (SDD §26.6)
    print("Permission denied (publickey).", file=sys.stderr)
    sys.exit(255)
if command.rstrip().endswith(" probe"):
    # the gate's answer to its probe: the address the source host saw
    print("203.0.113.6")
    sys.exit(0)
if command.rstrip().endswith(" id"):
    if os.environ.get("FAKE_LINK_ID"):
        print(os.environ["FAKE_LINK_ID"])
        sys.exit(0)
    print("seamless-link gate refused: id", file=sys.stderr)
    sys.exit(2)
if "FORWARD_OPEN" in command:
    # "open": the source host forwards. "session": the key's session stays up, but sshd refuses
    # the forward's channel (restrict), so only a connection through it tells the two apart
    forward = os.environ.get("FAKE_LINK_FORWARD")
    if forward == "open" or (forward == "session" and "/dev/tcp/127.0.0.1/18022" not in command):
        print("FORWARD_OPEN")
    sys.exit(0)
if "scp " in command:
    sys.exit(0 if os.environ.get("FAKE_LINK_SCP") == "ok" else 1)
# a shell, and anything else the link key may not run
sys.exit(255)
'''

FAKE_KEYSCAN = r"""#!/usr/bin/env python3
import os, sys
host = sys.argv[-1]
# OpenSSH 9.6's ssh-keyscan writes the banner it read as a comment line before the keys
print("# " + host + ":22 SSH-2.0-OpenSSH_9.6p1 Ubuntu-3ubuntu13.14")
for key in os.environ["FAKE_OFFERED"].split(";"):
    print(host + " " + key)
"""

# each host's /etc/os-release as written (quoted, PRETTY_NAME after NAME), `ssh -V`,
# `cloud-init --version`
VERSIONS = ";".join(
    [
        '203.0.113.10=NAME="Red Hat Enterprise Linux"|VERSION_ID="9.4"'
        '|PRETTY_NAME="Red Hat Enterprise Linux 9.4 (Plow)"|OpenSSH_8.7p1, OpenSSL 3.2.2'
        "|/usr/bin/cloud-init 23.4",
        '203.0.113.11=NAME="Ubuntu"|VERSION_ID="24.04"|PRETTY_NAME="Ubuntu 24.04.1 LTS"'
        "|OpenSSH_9.6p1 Ubuntu-3ubuntu13.5, OpenSSL 3.0.13|/usr/bin/cloud-init 24.1.3",
    ]
)


class Lab:
    """A fake lab: the fakes first on PATH, the API's state, and the drill's environment."""

    def __init__(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, body in (("curl", FAKE_CURL), ("ssh", FAKE_SSH), ("ssh-keyscan", FAKE_KEYSCAN)):
            path = bin_dir / name
            path.write_text(body, encoding="utf-8")
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "FAKE_STATE": str(self.state),
            "FAKE_PINNED": PINNED,
            "FAKE_OFFERED": ROGUE,
            "FAKE_REFUSAL": REFUSAL,
            "SEAMLESS_URL": "http://127.0.0.1:8080",
            "TOKEN": "drill-token-not-a-secret",  # gitleaks:allow
            "MIGRATION": "mig-1",
            "SRC_HOST": "203.0.113.5",
            "DST_HOST": "203.0.113.6",
            "SSH_USER": "cloud-user",
            "SSH_IDENTITY": str(tmp_path / "id_ed25519"),
            "LINK_KEY": "/home/cloud-user/.ssh/seamless-link",
            "IMAGE_HOSTS": "",
            "BOUND": "5",
        }

    def run(self, **overrides: str) -> subprocess.CompletedProcess[str]:
        """The drill once, on a fresh migration awaiting its cutover."""
        migration = {
            "id": "mig-1",
            "plan_id": "plan-1",
            "phase": "awaiting_cutover",
            "error": None,
            "downtime_started_at": None,
        }
        (self.state / "migration.json").write_text(json.dumps(migration))
        phase = {"seq": 7, "kind": "migration.phase", "migration_id": "mig-1", "data": {}}
        (self.state / "events.json").write_text(json.dumps([phase]))
        return subprocess.run(
            ["bash", str(DRILL)],
            env={**self.env, **overrides},
            capture_output=True,
            text=True,
            timeout=120,
        )


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def test_the_drill_fails_when_a_rogue_host_key_is_accepted(lab: Lab):
    """S-10's lab half (QASuite LAB-SSH01): the host offers another key than the pin, the cutover
    is requested, and the run must refuse it before the stop. A run that went on with the rogue
    key is the failure the drill exists to catch."""
    accepted = lab.run(FAKE_CUTOVER="accepted")
    assert accepted.returncode != 0, accepted.stdout + accepted.stderr
    assert "FAIL  S-10" in accepted.stdout and "accepted" in accepted.stdout, accepted.stdout
    # the refusal before the stop, named as the API records it, passes
    refused = lab.run(FAKE_CUTOVER="refused")
    out = refused.stdout + refused.stderr
    assert "PASS  S-10" in refused.stdout and "FAIL  S-10" not in refused.stdout, out
    assert "host key refused:" in refused.stdout
    # a host that still offers its pinned key is not a rogue: the drill says so instead of a verdict
    same = lab.run(FAKE_OFFERED=PINNED, FAKE_CUTOVER="refused")
    assert "NOT RUN  S-10" in same.stdout and "pinned key" in same.stdout, same.stdout
    assert "FAIL  S-10" not in same.stdout


def test_the_drill_reads_the_refusal_inside_the_migrations_error(lab: Lab):
    """The migration's error is the step's name and the run's failure, the collection's reason
    inside it (SDD §7.2): the drill looks for the reason in it, not at its start. The 0.5.0-rc.6
    lab run refused the rogue key before the stop, and the drill called it another failure. The
    keys the host offers are its key lines: ssh-keyscan's banner comment is none."""
    refused = lab.run(FAKE_CUTOVER="refused")
    assert refused.returncode == 0, refused.stdout + refused.stderr
    assert "PASS  S-10 refused before the stop" in refused.stdout, refused.stdout
    assert "S-10  pinned: ssh-ed25519; offered: ssh-ed25519\n" in refused.stdout
    # a cutover that failed for another reason is still no refusal
    other = "cutover: import_workloads_cutover.yml failed (exit 2): fatal: [localhost]: timeout"
    failed = lab.run(FAKE_CUTOVER="refused", FAKE_REFUSAL=other)
    assert failed.returncode != 0
    assert "FAIL  S-10 the migration failed for another reason" in failed.stdout, failed.stdout


def test_the_drill_waits_for_the_verdict_of_a_cutover_that_has_not_stopped_the_source(lab: Lab):
    """A cutover checks its hosts and its link inside its `cutover` phase, before the stop (SDD
    §26.5): the phase alone is no verdict. The 0.5.0-rc.6 lab run of the drill called the rogue key
    accepted the moment the phase read `cutover`, before the check had run."""
    refused = lab.run(FAKE_CUTOVER="refused_in_cutover")
    assert "PASS  S-10" in refused.stdout and "FAIL  S-10" not in refused.stdout, refused.stdout
    assert "host key refused:" in refused.stdout
    # a cutover that went on to stop the source with the rogue key is still the failure
    stopped = lab.run(FAKE_CUTOVER="accepted_in_cutover")
    assert stopped.returncode != 0
    assert "FAIL  S-10" in stopped.stdout and "accepted" in stopped.stdout, stopped.stdout


def test_a_link_session_whose_forward_is_refused_is_no_open_forward(lab: Lab):
    """`restrict` refuses a forward's channel, not the key's session: `ssh -N -L` stays up either
    way, so S-11 connects through the forward and looks for the source's sshd (QASuite LAB-SSH04).
    The 0.5.0-rc.6 lab run reported a forward from a session that merely stayed open."""
    session = lab.run(FAKE_CUTOVER="refused", FAKE_LINK_FORWARD="session")
    assert session.returncode == 0, session.stdout + session.stderr
    assert "PASS  S-11 the link key may not forward" in session.stdout, session.stdout
    opened = lab.run(FAKE_CUTOVER="refused", FAKE_LINK_FORWARD="open")
    assert opened.returncode != 0 and "FAIL  S-11 the link key opened a forward" in opened.stdout


def test_the_link_checks_run_only_with_a_link_key_the_source_host_accepts(lab: Lab):
    """S-11's refusals say something only of a key the source host accepts: a key that is gone -
    the run that made it has ended (SDD §26.6) - or never had an entry is refused for every check,
    so each would read PASS without having run. The drill asks the gate first (`probe`, answered
    with the address the source host saw) and says NOT RUN when no answer comes. The 0.5.0-rc.6
    lab run passed a link key's path after its run had ended."""
    gone = lab.run(FAKE_CUTOVER="refused", FAKE_LINK_KEY="refused")
    assert "NOT RUN  S-11" in gone.stdout and "PASS  S-11" not in gone.stdout, gone.stdout
    assert "during a pass" in gone.stdout
    # a key the gate answers: the four checks run
    accepted = lab.run(FAKE_CUTOVER="refused")
    assert accepted.stdout.count("PASS  S-11") == 4 and "NOT RUN  S-11" not in accepted.stdout


def test_the_drill_fails_when_the_link_key_runs_a_command(lab: Lab):
    """S-11's lab half (QASuite LAB-SSH04): from the destination host, the run's link key may run
    neither `id`, a shell, scp nor a forward to another port on the source host."""
    ran = lab.run(FAKE_CUTOVER="refused", FAKE_LINK_ID="uid=1000(cloud-user) gid=1000(cloud-user)")
    assert ran.returncode != 0
    assert "FAIL  S-11" in ran.stdout and "id" in ran.stdout, ran.stdout + ran.stderr
    assert "uid=1000" not in ran.stdout.split("FAIL  S-11")[0]
    forwarded = lab.run(FAKE_CUTOVER="refused", FAKE_LINK_FORWARD="open")
    assert forwarded.returncode != 0 and "FAIL  S-11" in forwarded.stdout, forwarded.stdout
    assert "forward" in forwarded.stdout
    copied = lab.run(FAKE_CUTOVER="refused", FAKE_LINK_SCP="ok")
    assert copied.returncode != 0 and "FAIL  S-11" in copied.stdout, copied.stdout
    assert "scp" in copied.stdout
    # every refusal: the four checks pass, and the drill exits 0
    refused = lab.run(FAKE_CUTOVER="refused")
    assert refused.returncode == 0, refused.stdout + refused.stderr
    # a verdict's FAIL, not Ansible's "FAILED!" in the refusal the migration's error carries
    out = refused.stdout
    assert out.count("PASS  S-11") == 4 and "FAIL  " not in out, out


def test_the_drill_records_the_images_versions(lab: Lab):
    """The results go in QASuite §13 with the images and their OpenSSH and cloud-init versions
    (SDD §26.9): the drill reads each host's os-release, `ssh -V` and `cloud-init --version` and
    prints them on one line per image; a host it cannot reach is said so, never left out. The
    PRETTY_NAME is read from os-release as written: a `$PRETTY_NAME` in the remote command was
    expanded by the remote login shell before os-release was read, and the 0.5.0-rc.6 lab run
    printed `?` for every image."""
    hosts = "rhel9=203.0.113.10 ubuntu2404=203.0.113.11 rocky9=203.0.113.12"
    ran = lab.run(FAKE_CUTOVER="refused", FAKE_VERSIONS=VERSIONS, IMAGE_HOSTS=hosts)
    rhel = "VERSIONS  rhel9: Red Hat Enterprise Linux 9.4 (Plow) | OpenSSH_8.7p1 | cloud-init 23.4"
    assert rhel in ran.stdout, ran.stdout
    ubuntu = "VERSIONS  ubuntu2404: Ubuntu 24.04.1 LTS | OpenSSH_9.6p1 | cloud-init 24.1.3"
    assert ubuntu in ran.stdout
    assert "VERSIONS  rocky9: not read" in ran.stdout
    # the versions are a record, not a check: the drill still exits 0
    assert ran.returncode == 0, ran.stdout + ran.stderr
