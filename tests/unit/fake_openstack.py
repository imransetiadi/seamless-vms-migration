"""In-memory fakes for the openstacksdk cloud layer and RemoteShell.

They implement only what volume_common and warm_migration use, record every
call and model the conversion hosts' block devices so that the lsblk
before/after logic of ``OpenStackVolumeBase._attach_volumes`` works.
"""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import io
import itertools
import json
import shlex
import re
import subprocess

try:
    from openstack.exceptions import (
        NotFoundException,
        ResourceFailure,
        ResourceTimeout,
        SDKException,
    )
except ImportError:  # openstacksdk is optional for these tests

    class SDKException(Exception):
        pass

    class NotFoundException(SDKException):
        status_code = 404

    class ResourceFailure(SDKException):
        pass

    class ResourceTimeout(SDKException):
        pass

GIB = 1024 ** 3


class Obj(dict):
    """A dict with attribute access, like openstacksdk resources."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)

    def __setattr__(self, name, value):
        self[name] = value


class FakeCloud:
    def __init__(self, name):
        self.name = name
        self.calls = []
        self.servers = {}
        self.volumes = {}
        self.snapshots = {}
        self.images = {}
        # what Glance reports of a server snapshot (create_server_image) beside its defaults
        self.server_image = {}
        self.devices = {}
        self.ports = {}
        self.networks = {}
        self.subnets = {}
        self.floating_ips = {}
        # Neutron's routers by id, as the credential sees them: one it may not see is absent
        self.routers = {}
        self.addresses = {}
        # the lock files each conversion host holds now, by its address (use_lock)
        self.held_locks = {}
        self.fail_on = {}
        # reads of a volume Cinder takes to finish a detach Nova accepted: until then the volume
        # stays `detaching`, its attachment still listed (0 finishes each detach at once)
        self.detach_reads = 2
        self._detaching = {}
        # the credential: its project, and the role names of its token (a member by default)
        self.current_project_id = "project-%s" % name
        self.roles = ["member", "reader"]
        self.session = _FakeSession(self)
        self._ids = itertools.count(1)
        self.block_storage = _FakeBlockStorage(self)
        self.compute = _FakeCompute(self)
        self.network = _FakeNetwork(self)
        self.image = _FakeImage(self)
        self.downloads = []  # the streamed image downloads (_FakeImage)

    # --- model helpers -------------------------------------------------
    def new_id(self, kind):
        return "%s-%s-%d" % (self.name, kind, next(self._ids))

    def record(self, method, **kwargs):
        self.calls.append((method, kwargs))
        failure = self.fail_on.get(method)
        if failure is not None and failure(kwargs):
            raise RuntimeError("injected %s failure" % method)

    def calls_to(self, *methods):
        return [call for call in self.calls if call[0] in methods]

    def add_conversion_host(self, server_id, address):
        self.servers[server_id] = Obj(
            id=server_id,
            name=server_id,
            status="ACTIVE",
            access_ipv4=address,
            volumes=[],
            image={"id": "conversion-image"},
        )
        self.devices[server_id] = ["/dev/vda"]
        self.addresses[address] = server_id
        return self.servers[server_id]

    def add_port(self, port_id, mac, network_id="net-1", description="", device_id="",
                 fixed_ips=None, project_id=None, device_owner=None):
        self.ports[port_id] = Obj(
            id=port_id,
            mac_address=mac,
            network_id=network_id,
            description=description,
            device_id=device_id,
            fixed_ips=list(fixed_ips or []),
            # Neutron's: the token's project unless an admin names another
            project_id=project_id or self.current_project_id,
        )
        if device_owner is not None:
            self.ports[port_id]["device_owner"] = device_owner
        return self.ports[port_id]

    def add_server(self, server_id, name, image=""):
        self.servers[server_id] = Obj(
            id=server_id,
            name=name,
            status="ACTIVE",
            access_ipv4="",
            volumes=[],
            image=image,
        )
        # an image-booted server's local root disk takes the first device
        self.devices[server_id] = ["/dev/vda"] if image else []
        return self.servers[server_id]

    def add_volume(
        self,
        volume_id,
        name,
        size,
        bootable=False,
        volume_type="ceph",
        server_id=None,
        device=None,
    ):
        volume = Obj(
            id=volume_id,
            name=name,
            size=size,
            bootable=bootable,
            volume_type=volume_type,
            attachments=[],
            status="available",
        )
        self.volumes[volume_id] = volume
        if server_id is not None:
            volume.attachments.append(
                {"server_id": server_id, "device": device, "volume_id": volume_id}
            )
            volume.status = "in-use"
            self.servers[server_id].volumes.append({"id": volume_id})
            if device:
                self.devices.setdefault(server_id, []).append(device)
        return volume

    # --- cloud layer -----------------------------------------------------
    def get_server_by_id(self, server_id):
        return self.servers.get(server_id)

    def get_volume_by_id(self, volume_id):
        # as openstacksdk 4.x: get_volume_by_id is block_storage.get_volume, which raises for a
        # volume Cinder does not have (its docstring's "else None" notwithstanding)
        volume = self.volumes.get(volume_id)
        if volume is None:
            raise NotFoundException("No Volume found for %s" % volume_id)
        self._read_detaching(volume)
        return volume

    def _read_detaching(self, volume, settle=False):
        """A read of ``volume``: each detach Cinder is finishing comes one read closer to its
        end, or - ``settle``, a wait that lets the time pass - ends."""
        pending = self._detaching.get(volume.id)
        if not pending:
            return
        for entry in list(pending):
            entry[1] = 0 if settle else entry[1] - 1
            if entry[1] <= 0:
                pending.remove(entry)
                self._end_detach(volume, entry[0])
        if pending:
            volume.status = "detaching"
        else:
            del self._detaching[volume.id]

    def _end_detach(self, volume, server_id):
        for attachment in list(volume.attachments):
            if attachment["server_id"] == server_id:
                volume.attachments.remove(attachment)
                devices = self.devices.get(server_id, [])
                if attachment["device"] in devices:
                    devices.remove(attachment["device"])
        volume.status = "in-use" if volume.attachments else "available"

    def get_image_by_id(self, image_id):
        return self.images.get(image_id)

    def create_volume_snapshot(self, volume_id, force=False, wait=True, timeout=None, **kwargs):
        self.record(
            "create_volume_snapshot", volume_id=volume_id, force=force, wait=wait, **kwargs
        )
        snapshot = Obj(
            id=self.new_id("snap"),
            volume_id=volume_id,
            size=self.volumes[volume_id].size,
            name=kwargs.get("name"),
            status="available",
        )
        self.snapshots[snapshot.id] = snapshot
        return snapshot

    def create_volume(self, size, wait=True, timeout=None, image=None, bootable=None, **kwargs):
        self.record(
            "create_volume", size=size, wait=wait, image=image, bootable=bootable, **kwargs
        )
        volume = Obj(
            id=self.new_id("vol"),
            size=size,
            bootable=bool(bootable),
            attachments=[],
            status="available",
            image_id=image,
            name=kwargs.get("name"),
            snapshot_id=kwargs.get("snapshot_id"),
            volume_type=kwargs.get("volume_type"),
            description=kwargs.get("description"),
            availability_zone=kwargs.get("availability_zone"),
        )
        self.volumes[volume.id] = volume
        return volume

    def attach_volume(self, server, volume, device=None, wait=True, timeout=None):
        self.record("attach_volume", server=server.id, volume=volume.id)
        volume = self.volumes[volume.id]
        # as openstacksdk 4.x's attach_volume: never a volume that server holds already, nor one
        # that is not available - a volume another server holds stays in-use
        if any(a["server_id"] == server.id for a in volume.attachments):
            raise SDKException("Volume %s already attached to server %s" % (volume.id, server.id))
        if volume.status != "available":
            raise SDKException(
                "Volume %s is not available. Status is '%s'" % (volume.id, volume.status)
            )
        devices = self.devices.setdefault(server.id, [])
        dev = next(
            "/dev/vd" + letter
            for letter in "abcdefghijklmnopqrstuvwxyz"
            if "/dev/vd" + letter not in devices
        )
        devices.append(dev)
        volume.attachments.append(
            {"server_id": server.id, "device": dev, "volume_id": volume.id}
        )
        volume.status = "in-use"

    def detach_volume(self, server, volume, wait=True, timeout=None):
        if wait:
            # openstacksdk 4.x waits for `available` with no bound, its timeout unused: a test that
            # reaches this fails at once instead of a migration hanging (detach_volume_bounded)
            raise AssertionError("detach_volume(wait=True) waits without a bound in openstacksdk 4.x")
        self.record("detach_volume", server=server.id, volume=volume.id)
        volume = self.volumes[volume.id]
        if not any(a["server_id"] == server.id for a in volume.attachments):
            # as Nova and openstacksdk 4.x: deleting an attachment the server does not have is a
            # 404 (compute.delete_volume_attachment(ignore_missing=False))
            raise NotFoundException(
                "Volume %s is not attached to server %s" % (volume.id, server.id)
            )
        if any(entry[0] == server.id for entry in self._detaching.get(volume.id, [])):
            # as Nova: a detach of an attachment already detaching is refused
            raise SDKException(
                "Invalid volume: Volume %s is detaching from server %s already" % (volume.id, server.id)
            )
        if self.detach_reads:
            # like Cinder: Nova accepted the detach, which ends a little later
            self._detaching.setdefault(volume.id, []).append([server.id, self.detach_reads])
            volume.status = "detaching"
        else:
            self._end_detach(volume, server.id)

    def delete_volume(self, name_or_id=None, wait=True, timeout=None, force=False):
        self.record("delete_volume", name_or_id=name_or_id)
        volume = self.volumes.get(name_or_id)
        if volume is None:
            return False
        if volume.attachments:
            raise RuntimeError("volume %s is still attached" % name_or_id)
        del self.volumes[name_or_id]
        return True

    def get_volume_snapshot(self, name_or_id):
        return self.snapshots.get(name_or_id)

    def delete_volume_snapshot(self, name_or_id=None, wait=False, timeout=None):
        self.record("delete_volume_snapshot", name_or_id=name_or_id)
        if any(v.get("snapshot_id") == name_or_id for v in self.volumes.values()):
            # Like RBD: a snapshot with dependent clones cannot be deleted.
            raise RuntimeError("snapshot %s has dependent volumes" % name_or_id)
        return self.snapshots.pop(name_or_id, None) is not None

    def delete_image(self, name_or_id, wait=False, timeout=3600, delete_objects=True):
        self.record("delete_image", name_or_id=name_or_id)
        return self.images.pop(name_or_id, None) is not None

    def wait_for_image(self, image, timeout=3600):
        self.record("wait_for_image", image=image.id)
        return self.images[image.id]


class _FakeSession:
    """keystoneauth's session as far as the token's role names go:
    ``conn.session.auth.get_access(conn.session).role_names``."""

    def __init__(self, cloud):
        self.auth = self
        self.cloud = cloud

    def get_access(self, session):
        return Obj(role_names=list(self.cloud.roles))


class _FakeBlockStorage:
    def __init__(self, cloud):
        self.cloud = cloud

    # the statuses Cinder leaves on its own: a wait for another status sees it reached
    TRANSITIONAL = ("creating", "attaching", "detaching", "downloading", "extending")

    def wait_for_status(self, res, status="available", failures=None, interval=2, wait=None, **kwargs):
        """As openstacksdk's block_storage proxy and resource.wait_for_status: a resource
        already in ``status`` returns at once; else Cinder finishes a transitional status on
        its own, a failure status (``error`` unless ``failures`` says otherwise) raises
        ResourceFailure, a resource that went away raises NotFoundException (4.21's re-read,
        Resource.fetch, does), and any other status - one Cinder will not leave on its own -
        never becomes ``status``: ResourceTimeout once ``wait`` ran out."""
        if wait is None:
            raise AssertionError("wait_for_status without a wait bound waits forever")
        self.cloud.record("wait_for_status", id=res.id, status=status)
        if str(res.get("status") or "").lower() == status.lower():
            return res
        found = self.cloud.volumes.get(res.id) or self.cloud.snapshots.get(res.id)
        if found is None:
            raise NotFoundException("No Volume found for %s" % res.id)
        if res.id in self.cloud.volumes:
            self.cloud._read_detaching(found, settle=True)
        failures = ["error"] if failures is None else failures
        current = str(found.get("status") or "").lower()
        if current in self.TRANSITIONAL:
            found.status = status
        elif current in [failure.lower() for failure in failures]:
            raise ResourceFailure("%s transitioned to failure state %s" % (res.id, current))
        elif current != status.lower():
            raise ResourceTimeout("Timeout waiting for %s to transition to %s" % (res.id, status))
        return found

    def set_volume_bootable_status(self, volume, bootable):
        self.cloud.record("set_volume_bootable_status", volume=volume.id, bootable=bootable)
        self.cloud.volumes[volume.id].bootable = bootable

    def extend_volume(self, volume, size):
        self.cloud.record("extend_volume", volume=volume.id, size=size)
        self.cloud.volumes[volume.id].size = size


class _FakeCompute:
    def __init__(self, cloud):
        self.cloud = cloud

    def get_server(self, server_id):
        return self.cloud.servers[server_id]

    def find_server(self, name_or_id, ignore_missing=True, **query):
        self.cloud.record("find_server", name_or_id=name_or_id)
        if name_or_id in self.cloud.servers:
            return self.cloud.servers[name_or_id]
        named = [s for s in self.cloud.servers.values() if s.name == name_or_id]
        if named:
            return named[0]
        if ignore_missing:
            return None
        raise RuntimeError("server %s not found" % name_or_id)

    def servers(self, details=True, **query):
        self.cloud.record("servers", **query)
        pattern = query.get("name")
        return [
            server
            for server in list(self.cloud.servers.values())
            if pattern is None or re.search(pattern, server.name)
        ]

    def volume_attachments(self, server, **query):
        server_id = getattr(server, "id", server)
        return [
            Obj(volume_id=volume.id, server_id=server_id, device=attachment["device"])
            for volume in self.cloud.volumes.values()
            for attachment in volume.attachments
            if attachment["server_id"] == server_id
        ]

    def delete_server(self, server, ignore_missing=True, force=False):
        server_id = getattr(server, "id", server)
        self.cloud.record("delete_server", server=server_id)
        self.cloud.servers.pop(server_id, None)
        # Like Nova: the ports it did not create itself outlive the server, unbound (the
        # fake's ports are all such ports).
        for port in self.cloud.ports.values():
            if port.device_id == server_id:
                port.device_id = ""
        # Like Nova: volumes of a deleted server are detached.
        for volume in self.cloud.volumes.values():
            volume.attachments = [
                a for a in volume.attachments if a["server_id"] != server_id
            ]
            pending = [e for e in self.cloud._detaching.pop(volume.id, []) if e[0] != server_id]
            if pending:
                self.cloud._detaching[volume.id] = pending
            elif not volume.attachments:
                volume.status = "available"

    def wait_for_delete(self, res, interval=2, wait=120, callback=None):
        self.cloud.record("wait_for_delete", server=res.id)
        return res

    def wait_for_server(self, server, status="ACTIVE", failures=None, interval=2, wait=120):
        """As openstacksdk's: a server in one of ``failures`` raises ResourceFailure."""
        self.cloud.record("wait_for_server", server=server.id)
        current = str(server.get("status") or "")
        if current in (failures or []):
            raise ResourceFailure("Server:%s transitioned to failure state %s" % (server.id, current))
        return server

    def create_server_image(self, server, name, metadata=None, wait=False, timeout=120):
        self.cloud.record("create_server_image", server=server, name=name, wait=wait)
        traits = dict(size=3 * GIB + 5, min_disk=20, virtual_size=None)
        traits.update(self.cloud.server_image)
        image = Obj(id=self.cloud.new_id("img"), name=name, status="active", **traits)
        self.cloud.images[image.id] = image
        return image


class _FakeImage:
    """Glance's image data, as a streamed download returns it: an image's ``data`` trait."""

    def __init__(self, cloud):
        self.cloud = cloud

    def download_image(self, image, stream=False, **kwargs):
        image_id = getattr(image, "id", image)
        self.cloud.record("download_image", image=image_id, stream=stream)
        download = _FakeDownload((self.cloud.images.get(image_id) or {}).get("data") or b"")
        self.cloud.downloads.append(download)
        return download


class _FakeDownload:
    def __init__(self, data):
        self.data, self.closed = data, False

    def iter_content(self, chunk_size=1):
        for start in range(0, len(self.data), chunk_size):
            yield self.data[start:start + chunk_size]

    def close(self):
        self.closed = True


def qcow2_header(virtual_size):
    """The first bytes of a qcow2 file declaring ``virtual_size`` (its header: magic, version,
    backing file, cluster bits, then the size at offset 24, big-endian)."""
    return b"QFI\xfb" + (3).to_bytes(4, "big") + bytes(16) + virtual_size.to_bytes(8, "big") + bytes(480)


class _FakeNetwork:
    """Neutron ports, subnets, floating IPs and routers: enough for ports recreated through
    Neutron, their rollback and the destination check before the stop (SDD 6.6)."""

    def __init__(self, cloud):
        self.cloud = cloud

    def ports(self, **query):
        self.cloud.record("ports", **query)

        def matches(port, key, value):
            # Neutron's fixed_ips filter: "ip_address=X" or "subnet_id=Y" entries, each of
            # which a fixed IP of the port must match
            if key == "fixed_ips":
                held = port.get("fixed_ips") or []
                wanted = [v.split("=", 1) for v in value]
                return all(any(ip.get(k) == v for ip in held) for k, v in wanted)
            return port.get(key) == value

        return [
            port
            for port in list(self.cloud.ports.values())
            if all(matches(port, key, value) for key, value in query.items())
        ]

    def get_network(self, network_id):
        self.cloud.record("get_network", network_id=network_id)
        return self.cloud.networks[network_id]

    def subnets(self, **query):
        self.cloud.record("subnets", **query)
        return [
            subnet
            for subnet in list(self.cloud.subnets.values())
            if all(subnet.get(key) == value for key, value in query.items())
        ]

    def find_router(self, name_or_id, ignore_missing=True, **query):
        """A router by id, as Neutron shows it to the credential: None (or NotFoundException)
        for one of another project an admin alone sees."""
        self.cloud.record("find_router", name_or_id=name_or_id)
        router = self.cloud.routers.get(name_or_id)
        if router is None and not ignore_missing:
            raise NotFoundException("No Router found for %s" % name_or_id)
        return router

    def ips(self, **query):
        self.cloud.record("ips", **query)
        return [
            fip
            for fip in list(self.cloud.floating_ips.values())
            if all(fip.get(key) == value for key, value in query.items())
        ]

    def create_port(self, **params):
        self.cloud.record("create_port", **params)
        port = Obj(params, id=self.cloud.new_id("port"), device_id="")
        port.setdefault("description", "")
        port.setdefault("project_id", self.cloud.current_project_id)
        port.setdefault("fixed_ips", [])
        self.cloud.ports[port.id] = port
        return port

    def delete_port(self, port, ignore_missing=True):
        port_id = getattr(port, "id", port)
        self.cloud.record("delete_port", port=port_id)
        self.cloud.ports.pop(port_id, None)


class FakeProcess:
    """Stand-in for the Popen of a remote command (text mode)."""

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = None
        self._final_rc = returncode
        self.stdout = io.StringIO(stdout)
        self.stderr = io.StringIO(stderr)
        self.pid = 4242
        self.terminated = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = self._final_rc
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True

    def communicate(self, input=None, timeout=None):
        self.wait()
        return self.stdout.read(), self.stderr.read()


def receive_process(scanned=1000, changed=100, transferred=60, returncode=0, error=None):
    """A finished blocksync receive: progress on stderr, summary on stdout."""
    if error is not None:
        summary = {"ok": False, "error": error}
        stderr = "blocksync: error: %s\n" % error
    else:
        summary = {
            "ok": True,
            "chunks": 4,
            "chunks_changed": 1,
            "bytes_scanned": scanned,
            "bytes_changed": changed,
            "bytes_transferred": transferred,
            "duration_s": 0.25,
        }
        lines = [
            json.dumps(
                {"event": "progress", "bytes_done": done, "bytes_total": scanned,
                 "pct": round(100.0 * done / scanned, 2)}
            )
            for done in (0, scanned // 2, scanned)
        ]
        lines.insert(1, "blocksync: a log line from the sender")
        stderr = "\n".join(lines) + "\n"
    return FakeProcess(returncode, json.dumps(summary) + "\n", stderr)


class FakeShell:
    """RemoteShell replacement bound to a FakeCloud conversion host."""

    def __init__(self, cloud, address, ssh_user, key_path=None, receive=None, val=None, out=None):
        self.cloud = cloud
        self.address = address
        self.ssh_user = ssh_user
        self.key_path = key_path
        self.receive = receive
        self.val = val
        self.out = out
        self.commands = []
        self.copied = []

    def ssh_preamble(self):
        return ["ssh", "-o", "BatchMode=yes", "%s@%s" % (self.ssh_user, self.address)]

    def test_ssh_connection(self):
        self.commands.append(["echo connected"])

    def _volumes_held(self):
        """{device: volume} of the volumes this conversion host holds."""
        server_id = self.cloud.addresses[self.address]
        return {
            attachment["device"]: volume
            for volume in self.cloud.volumes.values()
            for attachment in volume.attachments
            if attachment["server_id"] == server_id
        }

    def cmd_out(self, command, **kwargs):
        self.commands.append(list(command))
        if self.out is not None:
            # a test's answer to a command (an rbd diff, for one); None leaves it to the fake
            answer = self.out(list(command))
            if answer is not None:
                return answer
        if command[:2] == ["mktemp", "-d"]:
            # as mktemp: the template's X's made random, here the same on every call
            return shlex.split(command[2])[0].replace("XXXXXXXXXX", "Rnd0Ab12Cd")
        if command[:3] == ["sudo", "rm", "-vf"]:  # use_lock releases its lock
            self.cloud.held_locks.get(self.address, set()).discard(command[3])
        if command and command[0] == "lsblk":
            server_id = self.cloud.addresses[self.address]
            return "\n".join(self.cloud.devices[server_id])
        if len(command) == 2 and command[0] == "cat" and command[1].startswith("/sys/block/"):
            # as virtio-blk: a volume's disk shows the serial Nova gives it, the volume id cut to
            # 20 characters; a disk no volume backs shows none; a gone disk has no such file
            device = "/dev/" + command[1].split("/")[3]
            volume = self._volumes_held().get(device)
            if volume is not None:
                return volume.id[:20]
            server_id = self.cloud.addresses[self.address]
            if device in self.cloud.devices.get(server_id, []):
                return ""
            raise subprocess.CalledProcessError(1, command)
        return ""

    def cmd_val(self, command, **kwargs):
        self.commands.append(list(command))
        if self.val is not None:
            rc = self.val(list(command))
            if rc is not None:
                return rc
        if command[:2] == ["timeout", "1"]:
            return 124  # "timeout 1 nc -l PORT" timed out: the port is free
        if command[:2] == ["test", "-b"] and command[2].startswith("/dev/disk/by-id/virtio-"):
            # udev's link of a virtio serial exists while the volume is on this host
            serial = command[2][len("/dev/disk/by-id/virtio-"):]
            return 0 if any(v.id[:20] == serial for v in self._volumes_held().values()) else 1
        if command[:2] == ["sudo", "flock"]:
            # use_lock takes the lock file; on a real conversion host a holder taking it again
            # waits for itself until it times out - here the test fails at once
            lock = command[6] + ".lock"
            held = self.cloud.held_locks.setdefault(self.address, set())
            if lock in held:
                raise AssertionError("%s is held already on %s: use_lock does not nest" % (lock, self.address))
            held.add(lock)
        return 0

    def cmd_sub(self, command, **kwargs):
        self.commands.append(list(command))
        if self.receive is not None:
            return self.receive(list(command))
        return receive_process()

    def scp_to(self, source, destination):
        with open(source, "r", encoding="utf-8") as f:
            self.copied.append((destination, f.read()))
        return 0


class ShellFactory:
    """``shell_factory`` for OpenStackVolumeBase: one FakeShell per call."""

    def __init__(self, clouds, receive=None, val=None, out=None):
        self.clouds = clouds
        self.receive = receive
        self.val = val
        self.out = out
        self.shells = []

    def __call__(self, address, ssh_user, key_path=None, **pin):
        cloud = next(c for c in self.clouds if address in c.addresses)
        shell = FakeShell(
            cloud, address, ssh_user, key_path, receive=self.receive, val=self.val, out=self.out
        )
        # what a pinned module gives RemoteShell: known_hosts, side, server (Seamless Migrate
        # SDD 6.6); {} for a module without ssh_known_hosts, which passes upstream's three
        shell.pin = pin
        self.shells.append(shell)
        return shell

    def at(self, address):
        return [shell for shell in self.shells if shell.address == address]

    def commands_at(self, address):
        return [command for shell in self.at(address) for command in shell.commands]


def server_volume_data(
    volume_id, name, size, device, server_id, bootable=False, volume_type="ceph",
    description=None, availability_zone="nova",
):
    return {
        "type": "openstack.network.ServerVolume",
        "params": {
            "availability_zone": availability_zone,
            "description": description,
            "name": name,
            "volume_type": volume_type,
        },
        "_info": {
            "id": volume_id,
            "size": size,
            "is_bootable": bootable,
            "attachments": [
                {"device": device, "server_id": server_id, "volume_id": volume_id}
            ],
        },
        "_migration_params": {},
    }


def workload_data(
    server_id="srv-1", name="vm1", volumes=(), image_ref=None, boot_disk_copy=True,
    boot_volume_params=None, ports=(),
):
    params = {"availability_zone": None, "name": None, "description": None,
              "volume_type": None}
    params.update(boot_volume_params or {})
    return {
        "type": "openstack.compute.Server",
        "params": {
            "name": name,
            "image_ref": image_ref,
            "volumes": list(volumes),
            "ports": list(ports),
            "floating_ips": [],
            "security_group_refs": [],
            "flavor_ref": {"name": "m1.small", "project_name": None, "domain_name": None},
        },
        "_info": {"id": server_id, "status": "ACTIVE"},
        # As exported: Server.migration_param_defaults plus boot_disk_copy.
        "_migration_params": {
            "boot_disk_copy": boot_disk_copy,
            "floating_ip_mode": "auto",
            "boot_volume_params": params,
            "port_creation_mode": "nova",
            "data_copy": True,
            "boot_volume": {"uuid": None},
            "additional_volumes": [{"uuid": None}],
            "use_nbdkit_direct": False,
            "nbdkit_socket_uri": None,
            "nbdkit_export_name": None,
        },
    }


def run_module(module, args, conn, shell_factory=None):
    """Run an Ansible module's main() in-process; returns its JSON result.

    The cloud connection is ``conn`` and RemoteShell is ``shell_factory``;
    ``_exit_code`` and ``_connected`` are added to the result.
    """
    import contextlib
    import sys

    from unittest import mock

    from ansible.module_utils import basic
    from ansible_collections.os_migrate.os_migrate.plugins.module_utils import (
        os_auth,
        volume_common,
    )

    try:
        from ansible.module_utils.testing import patch_module_args
    except ImportError:  # ansible-core < 2.19

        def patch_module_args(module_args):
            payload = json.dumps({"ANSIBLE_MODULE_ARGS": module_args}).encode()
            return mock.patch.object(basic, "_ANSIBLE_ARGS", payload)

    from ansible.module_utils.common import warnings as module_warnings

    # a module process starts with no warnings: in-process runs share the registries
    for registry in ("_global_warnings", "_global_deprecations"):
        getattr(module_warnings, registry, {}).clear()
    connect = mock.Mock(return_value=conn)
    stdout = io.StringIO()
    with contextlib.ExitStack() as stack:
        try:
            from ansible.module_utils import _internal
        except ImportError:  # ansible-core < 2.18
            _internal = None
        # ansible-core 2.18 has the package but not the flag (CI's collection job pins < 2.19)
        if hasattr(_internal, "is_controller"):
            # never the controller, which ansible-core 2.19 and later mark once a test imported
            # its code: a controller's module.warn() displays instead of returning the warning
            stack.enter_context(mock.patch.object(_internal, "is_controller", False))
        stack.enter_context(patch_module_args(args))
        stack.enter_context(mock.patch.object(os_auth, "get_connection", connect))
        if shell_factory is not None:
            stack.enter_context(
                mock.patch.object(volume_common, "RemoteShell", shell_factory)
            )
        stack.enter_context(mock.patch.object(sys, "stdout", stdout))
        try:
            module.main()
            code = None
        except SystemExit as exit_info:
            code = exit_info.code
    result = json.loads(stdout.getvalue())
    result["_exit_code"] = code
    result["_connected"] = connect.called
    return result
