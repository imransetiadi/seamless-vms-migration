# Copyright: Seamless Migrate contributors
# Apache License 2.0 (see LICENSE)
"""Warm migration of OpenStack workloads (SDD 6).

A warm migration copies a server's disks while it keeps running: every pass
snapshots the source volumes into temporary volumes attached to the source
conversion host (``OpenstackWarmSnapshot``) and synchronises them into
persistent destination volumes attached to the destination conversion host
with blocksync (``OpenstackWarmSync``). Only the final pass runs after the
source is shut down, so downtime is proportional to the last delta.

Everything a pass needs to resume or clean up is kept in the warm state file
``{state_dir}/{source_server_id}.json`` (``WarmState``).
"""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import datetime
import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from ansible_collections.os_migrate.os_migrate.plugins.module_utils import blocksync
from ansible_collections.os_migrate.os_migrate.plugins.module_utils import extents as extent_query
from ansible_collections.os_migrate.os_migrate.plugins.module_utils.server_port import (
    port_description,
)
from ansible_collections.os_migrate.os_migrate.plugins.module_utils.volume_common import (
    serialized_volume_type,
    ATTACH_LOCK_FILE_DESTINATION,
    ATTACH_LOCK_FILE_SOURCE,
    DEFAULT_TIMEOUT,
    OpenStackVolumeBase,
    SshRefused,
    destination_volume_sdk_params,
    detach_volume_bounded,
    image_volume_size,
    link_host_key_refused,
    link_refused,
    link_shell,
    refused_link,
    use_lock,
    volume_or_none,
)

BOOT_DEVICE = "/dev/vda"
PASS_KINDS = ("full", "delta", "final")
REQUESTED_PASS_KINDS = ("auto",) + PASS_KINDS
DEFAULT_PARALLEL_DISKS = 4
DEFAULT_TMP_PREFIX = "os-migrate-"
#: where a pass's copy of blocksync goes on each host: a directory mktemp makes, 0700, its name
#: this and ten random characters, the script inside it (R-02, Seamless Migrate SDD 6.4)
BLOCKSYNC_REMOTE_DIR = "/tmp/seamless-blocksync-{transfer_uuid}"
BLOCKSYNC_SCRIPT = "blocksync.py"

_SAFE_SERVER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SAFE_TRANSFER_UUID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")


def utc_now():
    """ISO-8601 UTC timestamp ending in ``Z`` (millisecond precision)."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (now.microsecond // 1000)


def _checked_server_id(server_id):
    if not isinstance(server_id, str) or not _SAFE_SERVER_ID.match(server_id):
        raise ValueError("unsafe server id for a warm state file: %r" % (server_id,))
    return server_id


def _checked_transfer_uuid(transfer_uuid):
    if not isinstance(transfer_uuid, str) or not _SAFE_TRANSFER_UUID.match(transfer_uuid):
        raise ValueError("invalid transfer uuid: %r" % (transfer_uuid,))
    return transfer_uuid


class WarmState:
    """The warm state file of one source server (SDD 6.3).

    Written atomically (temporary file + rename) with mode 0600.
    """

    def __init__(
        self,
        state_dir,
        server_id,
        server_name=None,
        transfer_uuid=None,
        dest_volumes=None,
        passes=None,
        pending_snapshot=None,
        destination_server_id=None,
        extent_bases=None,
        extents_off=None,
    ):
        self.state_dir = state_dir
        self.server_id = _checked_server_id(server_id)
        self.server_name = server_name
        self.transfer_uuid = transfer_uuid
        self.dest_volumes = dest_volumes if dest_volumes is not None else {}
        self.passes = passes if passes is not None else []
        self.pending_snapshot = pending_snapshot
        self.destination_server_id = destination_server_id
        # per device, the base of the next extent query - the last completed pass's snapshot -
        # and the devices whose check missed, tracking off until the migration ends (SDD 6.3,
        # 28.4, 28.5)
        self.extent_bases = extent_bases if extent_bases is not None else {}
        self.extents_off = list(extents_off) if extents_off is not None else []

    @staticmethod
    def path_for(state_dir, server_id):
        return os.path.join(state_dir, _checked_server_id(server_id) + ".json")

    @property
    def path(self):
        return self.path_for(self.state_dir, self.server_id)

    @classmethod
    def load(cls, state_dir, server_id):
        """Load the state of ``server_id``; a fresh state if there is none."""
        path = cls.path_for(state_dir, server_id)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return cls(state_dir, server_id)
        if data.get("server_id") not in (None, server_id):
            raise ValueError(
                "%s belongs to server %s, not %s" % (path, data.get("server_id"), server_id)
            )
        return cls(
            state_dir,
            server_id,
            server_name=data.get("server_name"),
            transfer_uuid=data.get("transfer_uuid"),
            dest_volumes=data.get("dest_volumes") or {},
            passes=data.get("passes") or [],
            pending_snapshot=data.get("pending_snapshot"),
            destination_server_id=data.get("destination_server_id"),
            extent_bases=data.get("extent_bases") or {},
            extents_off=data.get("extents_off") or [],
        )

    def exists(self):
        return os.path.exists(self.path)

    def to_dict(self):
        return {
            "server_id": self.server_id,
            "server_name": self.server_name,
            "transfer_uuid": self.transfer_uuid,
            "dest_volumes": self.dest_volumes,
            "passes": self.passes,
            "pending_snapshot": self.pending_snapshot,
            "destination_server_id": self.destination_server_id,
            "extent_bases": self.extent_bases,
            "extents_off": self.extents_off,
        }

    def save(self):
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            dir=self.state_dir, prefix="." + self.server_id + ".", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.to_dict(), f, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        # the directory too, so the rename outlives a crash: a rollback reads
        # here what to delete (Seamless Migrate SDD 6.3); a filesystem that
        # cannot sync a directory - some network or FUSE mounts - keeps the file
        try:
            directory = os.open(self.state_dir, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as err:
            logging.getLogger("osp-osp").warning(
                "Could not sync %s after writing the warm state: %s", self.state_dir, err
            )

    def delete(self):
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass


def next_pass_kind(state, requested):
    """The kind of the next sync pass.

    ``auto`` is ``full`` until destination volumes exist, then ``delta``; a
    ``delta`` without destination volumes is a ``full`` pass; ``final`` (the
    pass after the source is stopped) and ``full`` are kept as requested.
    """
    if requested not in REQUESTED_PASS_KINDS:
        raise ValueError(
            "pass kind must be one of %s, got %r" % (", ".join(REQUESTED_PASS_KINDS), requested)
        )
    has_destination = bool(state.dest_volumes)
    if requested == "auto":
        return "delta" if has_destination else "full"
    if requested == "delta" and not has_destination:
        return "full"
    return requested


def build_warm_block_device_mapping(dest_volumes):
    """block_device_mapping_v2 for the destination server.

    ``/dev/vda`` boots (index 0), every other volume is attached (-1). No
    volume is deleted with the server: they hold the migrated data and are
    reused by a retried cutover or removed explicitly by a rollback.
    """
    mapping = []
    for dev in sorted(dest_volumes):
        mapping.append(
            {
                "boot_index": 0 if dev == BOOT_DEVICE else -1,
                "delete_on_termination": False,
                "destination_type": "volume",
                "device_name": dev.split("/")[-1],
                "source_type": "volume",
                "uuid": dest_volumes[dev]["dest_id"],
            }
        )
    return mapping


def parse_blocksync_progress(line):
    """``{"bytes_done", "bytes_total", "pct"}`` of a receiver progress line."""
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        event = json.loads(line)
    except ValueError:
        return None
    if not isinstance(event, dict) or event.get("event") != "progress":
        return None
    try:
        return {
            "bytes_done": int(event["bytes_done"]),
            "bytes_total": int(event["bytes_total"]),
            "pct": float(event["pct"]),
        }
    except (KeyError, TypeError, ValueError):
        return None


def parse_blocksync_summary(output):
    """The JSON summary printed by ``blocksync receive`` as its last line."""
    for line in reversed(output.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            summary = json.loads(line)
        except ValueError:
            return None
        return summary if isinstance(summary, dict) else None
    return None


def sender_pattern(script):
    """pkill's pattern for the senders started from ``script`` (a run's link's, SDD 26.6): its
    path, its first character in brackets so that the pkill's own sudo does not match it."""
    return "[%s]%s send" % (script[0], script[1:].replace(".", "[.]"))


def blocksync_remote_dir(transfer_uuid):
    """The name the private directories of a pass's copies of blocksync start with."""
    return BLOCKSYNC_REMOTE_DIR.format(transfer_uuid=_checked_transfer_uuid(transfer_uuid))


def script_check_words(sha256, script):
    """Shell words that go on only when ``script`` is the copy whose SHA-256 is ``sha256``, else
    fail with exit 2 and one line on stderr: what runs before every ``sudo python3`` of it (R-02,
    SDD 6.4). sha256sum reads the check from its standard input, ``-`` named for BSD's."""
    refusal = "blocksync: error: %s does not match its SHA-256" % script
    return [
        "echo", shlex.quote("%s  %s" % (sha256, script)), "|", "sha256sum", "-c", "-",
        ">/dev/null", "2>&1", "||", "{", "echo", shlex.quote(refusal), ">&2;", "exit", "2;",
        "};",
    ]


def blocksync_source():
    """Source of blocksync.py, also when imported from an AnsiballZ zip."""
    loader = getattr(blocksync, "__loader__", None)
    if loader is not None and hasattr(loader, "get_source"):
        try:
            source = loader.get_source(blocksync.__name__)
        except (ImportError, OSError):
            source = None
        if source:
            return source
    with open(blocksync.__file__, "r", encoding="utf-8") as f:
        return f.read()


def blocksync_receive_command(
    transfer_uuid,
    dest_device,
    source_device,
    source_ssh,
    ssh_user,
    chunk_size=blocksync.DEFAULT_CHUNK_SIZE,
    workers=blocksync.DEFAULT_WORKERS,
    assume_zero=False,
    progress_interval=blocksync.DEFAULT_PROGRESS_INTERVAL,
    python="python3",
    source_serial=None,
    dest_serial=None,
    dest_script=None,
    source_script=None,
    sha256=None,
    source_gate=False,
    extents_path=None,
    extents_mode=None,
):
    """Shell words that run ``blocksync receive`` on the destination host.

    The receiver runs as root (it writes a block device) and spawns the
    sender through ``source_ssh`` (the SSH preamble from the destination to
    the source conversion host). That SSH runs as ``ssh_user`` because the
    conversion-host link key belongs to that user. Every word is quoted for
    the destination shell, and the sender's remote words are quoted once
    more for the source shell, so device paths are never interpreted.
    ``source_serial`` and ``dest_serial`` are the volume ids each end's
    device must show as its virtio serial (Seamless Migrate SDD 6.2).
    ``dest_script`` and ``source_script`` are each host's copy of blocksync;
    given ``sha256``, each host checks its copy before sudo runs it (R-02) -
    the source host's sender alone when ``source_gate`` is false: through a
    run's link the gate's forced command checks it, and runs the send only
    as written here (SDD 6.2, 26.6).
    """
    remote_dir = blocksync_remote_dir(transfer_uuid)
    dest_script = dest_script or remote_dir + "/" + BLOCKSYNC_SCRIPT
    source_script = source_script or dest_script
    sender_remote = [
        "sudo", "-n", python, source_script, "send",
        "--device", source_device,
        "--chunk-size", str(int(chunk_size)),
        "--workers", str(int(workers)),
    ]
    if source_serial:
        sender_remote += ["--expect-serial", source_serial]
    if extents_path:
        # the extents file beside the sender's script, which the link's gate admits (SDD 28.5)
        sender_remote += ["--extents", extents_path, "--extents-mode", extents_mode]
    sender = ["sudo", "-n", "-u", ssh_user, "--"] + list(source_ssh)
    if sha256 and not source_gate:
        sender += script_check_words(sha256, source_script)
    sender += [shlex.quote(word) for word in sender_remote]
    receiver = [
        "sudo", "-n", python, dest_script, "receive",
        "--device", dest_device,
        "--chunk-size", str(int(chunk_size)),
        "--workers", str(int(workers)),
        "--progress-interval", str(progress_interval),
    ]
    if assume_zero:
        receiver.append("--assume-zero")
    if dest_serial:
        receiver += ["--expect-serial", dest_serial]
    check = script_check_words(sha256, dest_script) if sha256 else []
    return check + [shlex.quote(word) for word in receiver + ["--"] + sender]


def _snapshot_entry(
    source_id, size, bootable, name, volume_type, name_id=None, host=None, encrypted=False
):
    return {
        "source_id": source_id,
        "tmp_volume_id": None,
        "snap_id": None,
        "image_id": None,
        "source_dev": None,
        "size": size,
        "bootable": bool(bootable),
        "name": name,
        "volume_type": volume_type,
        # what the sync's extent tracking reads (SDD 6.4, 28.4): the volume's name_id (its RBD
        # image's name), its Cinder pool and whether it is encrypted
        "name_id": name_id,
        "host": host,
        "encrypted": bool(encrypted),
    }


def _volume_field(volume, name):
    """A Cinder volume's field by its API name, or None (SDD 28.4). openstacksdk 4.x returns a
    Volume resource whose .get() knows its attribute names alone - host, migration_id,
    is_encrypted - and answers None for the API's, while its [] answers both, as a dict does."""
    try:
        return volume[name]
    except KeyError:
        return None


#: the reasons a pass scans a disk in full, each a word of SDD 28.5
EXTENT_OPTIONS = ("off", "check", "read")


def _extent_use(assumed_zero=False):
    """A device's ExtentUse before the pass decided anything (SDD 28.5)."""
    return {
        "mode": "scanned",
        "reason": None,
        "query_s": None,
        "missed": 0,
        "assumed_zero": bool(assumed_zero),
    }


def snapshot_complete(pending):
    """True when every temporary volume exists and is attached."""
    return all(
        entry.get("tmp_volume_id") and entry.get("source_dev")
        for entry in (pending.get("volume_map") or {}).values()
    )


class _WarmVolumeBase(OpenStackVolumeBase):
    """Shared helpers of the snapshot and sync sides."""

    def __init__(self, *args, **kwargs):
        super(_WarmVolumeBase, self).__init__(*args, **kwargs)
        self._progress_lock = threading.Lock()

    def _wait_detached(self, volume_id, side):
        for second in range(self.timeout):
            volume = volume_or_none(self.conn, volume_id)
            if volume is None or not self._volume_still_attached(volume, self._converter()):
                return
            time.sleep(1)
        raise RuntimeError(
            "Timed out waiting to detach volume %s from the %s conversion host!"
            % (volume_id, side)
        )

    def _detach_from_converter(self, volume_ids, side):
        converter = self._converter()
        for volume_id in volume_ids:
            volume = self._get_volume_maybe(volume_id)
            if volume is None or not self._volume_still_attached(volume, converter):
                continue
            self.log.info("Detaching volume %s from the %s conversion host", volume_id, side)
            detach_volume_bounded(self.conn, converter, volume, self.timeout)
            self._wait_detached(volume_id, side)

    def _forget_transfer(self, shell, transfer_uuid):
        """Best effort: stop blocksync processes and remove the script - its private
        directories, and the file an earlier version left (R-02, SDD 6.4)."""
        copies = shlex.quote(blocksync_remote_dir(transfer_uuid)) + ".*"
        # "[s]eamless" matches the processes but not this pkill command line.
        pattern = "[s]eamless-blocksync-" + transfer_uuid
        for command in (
            ["sudo", "pkill", "-f", shlex.quote(pattern)],
            ["sudo", "rm", "-rf", copies],
        ):
            try:
                shell.cmd_val(command)
            except (OSError, subprocess.SubprocessError) as err:
                self.log.warning("Command %s failed on %s: %s", command, shell.address, err)

    def _wait_volume_available(self, volume):
        return self.conn.block_storage.wait_for_status(
            volume, status="available", failures=["error"], wait=self.timeout
        )


class OpenstackWarmSnapshot(_WarmVolumeBase):
    """Point-in-time copies of a running server's disks (source cloud).

    ``create()`` force-snapshots every volume of the server (or snapshots
    the server to an image for image-booted servers with ``boot_disk_copy``),
    creates temporary volumes from them and attaches those to the source
    conversion host. The source server is never stopped or detached.
    ``cleanup()`` detaches and deletes everything ``create()`` made. Every
    resource id is written to the warm state before waiting on it, so an
    interrupted run can always be cleaned up.
    """

    SIDE = "source"

    def __init__(
        self,
        openstack_connection,
        conversion_host_id,
        ssh_key_path,
        ssh_user,
        transfer_uuid,
        ser_server,
        state,
        conversion_host_address=None,
        boot_volume_prefix=None,
        state_file=None,
        log_file=None,
        timeout=DEFAULT_TIMEOUT,
        shell_factory=None,
        ssh_known_hosts=None,
    ):
        super(OpenstackWarmSnapshot, self).__init__(
            openstack_connection,
            conversion_host_id,
            ssh_key_path,
            ssh_user,
            _checked_transfer_uuid(transfer_uuid),
            conversion_host_address=conversion_host_address,
            state_file=state_file,
            log_file=log_file,
            timeout=timeout,
            shell_factory=shell_factory,
            ssh_known_hosts=ssh_known_hosts,
        )
        self.ser_server = ser_server
        self.source_instance_id = ser_server.info()["id"]
        self.state = state
        self.boot_volume_prefix = (
            boot_volume_prefix if boot_volume_prefix is not None else DEFAULT_TMP_PREFIX
        )
        self.volume_map = {}
        self.changed = False

    def create(self):
        """Snapshot the server; returns the volume map (idempotent per uuid)."""
        pending = self.state.pending_snapshot
        if pending is not None:
            if pending.get("transfer_uuid") == self.transfer_uuid and snapshot_complete(pending):
                self.log.info("Reusing the snapshot of transfer %s", self.transfer_uuid)
                self.volume_map = pending["volume_map"]
                return self.volume_map
            self.log.info(
                "Removing the unfinished snapshot of transfer %s", pending.get("transfer_uuid")
            )
            self._cleanup_pending()
        self.changed = True
        self.volume_map = self._discover_volumes()
        self._mark_gone_bases(self.volume_map)
        self.state.server_name = self.ser_server.params().get("name")
        self.state.transfer_uuid = self.transfer_uuid
        self.state.pending_snapshot = {
            "transfer_uuid": self.transfer_uuid,
            # the pass this snapshot is for: its cleanup reads from it whether the pass completed
            "pass": len(self.state.passes) + 1,
            "volume_map": self.volume_map,
        }
        self.state.save()
        for dev in sorted(self.volume_map):
            entry = self.volume_map[dev]
            if entry["source_id"] is None:
                self._copy_server_image(entry)
            else:
                self._copy_volume(entry)
        self._attach_tmp_volumes()
        self.state.save()
        return self.volume_map

    def cleanup(self, keep_base=False):
        """Remove the pending snapshot's resources - with ``keep_base`` a completed pass's
        snapshots stay as the devices' bases (SDD 6.4, 28.4) - and, without ``keep_base``, every
        base's snapshot; False when there was nothing to remove."""
        pending = self.state.pending_snapshot
        if pending is None and (keep_base or not (self.state.extent_bases or self.state.extents_off)):
            return False  # nothing to remove: no snapshot, and the bases stay or do not exist
        self.changed = True
        kept = self._keep_bases(pending) if keep_base and pending is not None else set()
        if pending is not None:
            self._cleanup_pending(kept)
        if not keep_base:
            self._delete_bases()
        return True

    def _mark_gone_bases(self, volume_map):
        """A device whose recorded base snapshot Cinder no longer has ``available`` on the same
        volume gets ``base_gone``: the sync scans it in full (SDD 6.4, 28.5)."""
        for dev, base in sorted(self.state.extent_bases.items()):
            entry = volume_map.get(dev)
            if entry is None:
                continue
            snapshot = self.conn.get_volume_snapshot(base["snapshot_id"])
            if (
                snapshot is None
                or getattr(snapshot, "status", None) != "available"
                or getattr(snapshot, "volume_id", None) != base["source_volume_id"]
            ):
                self.log.warning(
                    "The base snapshot %s of %s is gone or no longer available: the next pass "
                    "scans the disk in full",
                    base["snapshot_id"],
                    dev,
                )
                entry["base_gone"] = True

    def _keep_bases(self, pending):
        """The completed pass's snapshot of each volume disk becomes the device's base, and the
        previous base's snapshot goes (SDD 28.4); a pass that did not complete keeps the bases
        as they were (SDD 28.5). Returns the snapshot ids kept."""
        number = pending.get("pass")
        passes = self.state.passes
        if not passes or passes[-1].get("number") != number:
            self.log.info("Pass %s did not complete: the extent bases stay as they were", number)
            return set()
        use = passes[-1].get("extents") or {}
        kept = set()
        for dev in sorted(pending.get("volume_map") or {}):
            entry = pending["volume_map"][dev]
            recorded = self.state.dest_volumes.get(dev)
            if not entry.get("snap_id") or not entry.get("source_id") or recorded is None:
                continue
            previous = self.state.extent_bases.get(dev)
            self.state.extent_bases[dev] = {
                "snapshot_id": entry["snap_id"],
                "pass": number,
                "source_volume_id": entry["source_id"],
                "size": entry.get("size"),
                "name_id": entry.get("name_id"),
                "dest_volume_id": recorded["dest_id"],
                # read in full unless the pass assumed zeros or read only the listed chunks
                # (a read pass's own interval was never checked); a pass that recorded no
                # extent use is never read from either (SDD 28.5, 6.3)
                "full_read": dev in use
                and use[dev].get("mode") != "read"
                and not use[dev].get("assumed_zero", False),
            }
            kept.add(entry["snap_id"])
            self.state.save()
            if previous is not None and previous["snapshot_id"] != entry["snap_id"]:
                self._delete_base_snapshot(previous["snapshot_id"], dev)
        return kept

    def _delete_base_snapshot(self, snapshot_id, dev):
        self.log.info("Deleting the earlier base snapshot %s of %s", snapshot_id, dev)
        if not self.conn.delete_volume_snapshot(
            name_or_id=snapshot_id, wait=True, timeout=self.timeout
        ):
            self.log.warning("The base snapshot %s of %s was gone already", snapshot_id, dev)

    def _delete_bases(self):
        """Every base's snapshot deleted and the record cleared: the cutover's cleanup after its
        final pass, a rollback's and a cancel's (SDD 6.4, 28.4)."""
        for dev, base in sorted(self.state.extent_bases.items()):
            self._delete_base_snapshot(base["snapshot_id"], dev)
            del self.state.extent_bases[dev]
            self.state.save()
        if self.state.extents_off:
            self.state.extents_off = []
            self.state.save()

    def _description(self):
        return "Seamless Migrate warm transfer %s of server %s" % (
            self.transfer_uuid,
            self.source_instance_id,
        )

    def _discover_volumes(self):
        sourcevm = self._source_vm()
        if sourcevm is None:
            raise RuntimeError("Source server %s not found!" % self.source_instance_id)
        volume_map = {}
        for server_volume in sourcevm.volumes or []:
            volume = self.conn.get_volume_by_id(server_volume["id"])
            dev = self._get_attachment(volume, sourcevm)["device"]
            volume_map[dev] = _snapshot_entry(
                volume["id"],
                volume["size"],
                volume["bootable"],
                volume["name"],
                volume["volume_type"],
                name_id=_volume_field(volume, "os-vol-mig-status-attr:name_id"),
                host=_volume_field(volume, "os-vol-host-attr:host"),
                encrypted=_volume_field(volume, "encrypted"),
            )
        if BOOT_DEVICE not in volume_map:
            if not sourcevm.image:
                raise RuntimeError("No known boot device found for this instance!")
            if self.ser_server.migration_params().get("boot_disk_copy"):
                volume_map[BOOT_DEVICE] = _snapshot_entry(
                    None, None, True, self.boot_volume_prefix + sourcevm.name, None
                )
            else:
                self.log.info("Image-based instance without boot_disk_copy: data volumes only")
        return volume_map

    def _copy_volume(self, entry):
        name = self.boot_volume_prefix + entry["source_id"]
        snapshot = self.conn.create_volume_snapshot(
            volume_id=entry["source_id"],
            force=True,
            wait=False,
            name=name,
            description=self._description(),
        )
        entry["snap_id"] = snapshot.id
        self.state.save()
        self.conn.block_storage.wait_for_status(
            snapshot, status="available", failures=["error"], wait=self.timeout
        )
        volume = self.conn.create_volume(
            size=entry["size"],
            snapshot_id=snapshot.id,
            name=name,
            description=self._description(),
            wait=False,
        )
        entry["tmp_volume_id"] = volume.id
        self.state.save()
        self._wait_volume_available(volume)

    def _copy_server_image(self, entry):
        self.log.info("Image-based instance with boot_disk_copy: snapshotting the server")
        image = self.conn.compute.create_server_image(
            server=self.source_instance_id, name=entry["name"], wait=False
        )
        entry["image_id"] = image.id
        self.state.save()
        self.conn.wait_for_image(image, timeout=self.timeout)
        image = self.conn.get_image_by_id(image.id)
        if image is None or image.status != "active":
            raise RuntimeError("Could not create new image of image-based instance!")
        size = image_volume_size(image, self.conn)
        volume = self.conn.create_volume(
            size=size,
            image=image.id,
            name=entry["name"],
            description=self._description(),
            wait=False,
        )
        entry["size"] = size
        entry["tmp_volume_id"] = volume.id
        self.state.save()
        self._wait_volume_available(volume)

    @use_lock(ATTACH_LOCK_FILE_SOURCE)
    def _attach_tmp_volumes(self):
        def update_source(mapping, dev_path):
            mapping["source_dev"] = dev_path
            self.state.save()
            return mapping

        def volume_id(mapping):
            return mapping["tmp_volume_id"]

        self._attach_volumes(
            self.conn,
            "source",
            (self._converter, self.shell.cmd_out, update_source, volume_id),
        )

    @use_lock(ATTACH_LOCK_FILE_SOURCE)
    def _detach_tmp_volumes(self):
        self._detach_from_converter(
            [self.volume_map[dev].get("tmp_volume_id") for dev in sorted(self.volume_map)],
            "source",
        )

    def _cleanup_pending(self, kept=()):
        """The pending snapshot's resources removed, but the snapshots in ``kept``, the bases."""
        pending = self.state.pending_snapshot
        self.volume_map = pending.get("volume_map") or {}
        stale_uuid = pending.get("transfer_uuid")
        if stale_uuid:
            self._forget_transfer(self.shell, stale_uuid)
        self._detach_tmp_volumes()
        # Volumes first: a snapshot or image with dependent clones (RBD)
        # cannot be deleted.
        for dev in sorted(self.volume_map):
            entry = self.volume_map[dev]
            if entry.get("tmp_volume_id"):
                self.log.info("Deleting temporary volume %s", entry["tmp_volume_id"])
                self.conn.delete_volume(
                    name_or_id=entry["tmp_volume_id"], wait=True, timeout=self.timeout
                )
                entry["tmp_volume_id"] = None
                entry["source_dev"] = None
                self.state.save()
            if entry.get("snap_id") in kept:
                self.log.info("Keeping snapshot %s of %s as its base", entry["snap_id"], dev)
            elif entry.get("snap_id"):
                self.log.info("Deleting temporary snapshot %s", entry["snap_id"])
                self.conn.delete_volume_snapshot(
                    name_or_id=entry["snap_id"], wait=True, timeout=self.timeout
                )
                entry["snap_id"] = None
                self.state.save()
            if entry.get("image_id"):
                self.log.info("Deleting temporary image %s", entry["image_id"])
                self.conn.delete_image(
                    name_or_id=entry["image_id"], wait=True, timeout=self.timeout
                )
                entry["image_id"] = None
                self.state.save()
        self.state.pending_snapshot = None
        self.state.save()


class OpenstackWarmSync(_WarmVolumeBase):
    """One blocksync pass from the pending snapshot to the destination.

    Destination volumes are created on the first pass (with the same
    parameters as the cold path) and reused afterwards; they are attached to
    the destination conversion host only for the duration of a pass.
    """

    SIDE = "destination"

    def __init__(
        self,
        openstack_connection,
        conversion_host_id,
        ssh_key_path,
        ssh_user,
        transfer_uuid,
        ser_server,
        state,
        source_conversion_host_address,
        conversion_host_address=None,
        chunk_size=blocksync.DEFAULT_CHUNK_SIZE,
        workers=blocksync.DEFAULT_WORKERS,
        parallel_disks=DEFAULT_PARALLEL_DISKS,
        assume_zero=False,
        python_interpreter="python3",
        progress_interval=blocksync.DEFAULT_PROGRESS_INTERVAL,
        state_file=None,
        log_file=None,
        timeout=DEFAULT_TIMEOUT,
        shell_factory=None,
        preserve_volume_type=False,
        src_ssh_user=None,
        ssh_known_hosts=None,
        link=None,
        extents="off",
        ceph_conf=None,
        ceph_keyring=None,
        ceph_client="seamless",
        ceph_pools=None,
        extent_query_timeout=extent_query.QUERY_TIMEOUT_S,
    ):
        super(OpenstackWarmSync, self).__init__(
            openstack_connection,
            conversion_host_id,
            ssh_key_path,
            ssh_user,
            _checked_transfer_uuid(transfer_uuid),
            conversion_host_address=conversion_host_address,
            state_file=state_file,
            log_file=log_file,
            timeout=timeout,
            shell_factory=shell_factory,
            preserve_volume_type=preserve_volume_type,
            src_ssh_user=src_ssh_user,
            ssh_known_hosts=ssh_known_hosts,
            link=link,
        )
        self.ser_server = ser_server
        self.state = state
        self.source_conversion_host_address = source_conversion_host_address
        self.chunk_size = int(chunk_size)
        self.workers = int(workers)
        self.parallel_disks = max(1, int(parallel_disks))
        self.assume_zero = assume_zero
        self.python_interpreter = python_interpreter
        self.progress_interval = progress_interval
        self.volume_map = {}
        self._receivers = {}
        self._receivers_lock = threading.Lock()
        self._cancelled = threading.Event()
        # each host's copy of blocksync and its SHA-256, once installed (R-02); through a run's
        # link the source host's is the link's (SDD 26.6)
        self.dest_script = None
        self.source_script = self.link["script"] if self.link else None
        self.script_sha256 = None
        # extent tracking (SDD 6.4, 28.4, 28.5): off, or check (a full pass that counts the
        # changed chunks the extents miss) or read (the final pass over the listed chunks alone)
        if extents not in EXTENT_OPTIONS:
            raise ValueError("extents must be one of %s, got %r" % (", ".join(EXTENT_OPTIONS), extents))
        self.extents = extents
        self.ceph = {
            "conf": ceph_conf,
            "keyring": ceph_keyring,
            "client": ceph_client,
            "pools": dict(ceph_pools or {}),
            "timeout": extent_query_timeout,
        }

    # --- public ----------------------------------------------------------

    def sync(self, pass_kind="auto"):
        """Run one pass; returns the SyncPass dict recorded in the state."""
        kind = next_pass_kind(self.state, pass_kind)
        source_map = self._source_volume_map()
        number = len(self.state.passes) + 1
        started_at = utc_now()
        started = time.monotonic()
        # A pass interrupted earlier may have left volumes attached: detached
        # before any is extended, which Cinder does for an in-use volume only
        # where its microversion and backend allow, and whose wait for
        # `available` an attached volume never ends (Seamless Migrate SDD 6.4,
        # audit A-04).
        self._detach_volumes_from_destination_converter(
            volume_ids=[entry["dest_id"] for entry in self.state.dest_volumes.values()]
        )
        created = self._ensure_dest_volumes(source_map)
        orphaned = sorted(set(self.state.dest_volumes) - set(source_map))
        if orphaned:
            self.log.warning(
                "Destination volumes recorded for %s have no source device in this "
                "pass (the source's disks changed); they stay recorded and unused "
                "until a rollback with delete_dest_volumes",
                ", ".join(orphaned),
            )
        # Never-written blocks may only be assumed zero when a later pass still
        # scans the whole volume: the final pass is the last one, so it reads
        # the destination in full and verifies every chunk.
        assume_zero = bool(self.assume_zero and created and kind != "final")
        if self.assume_zero and created and kind == "final":
            self.log.warning(
                "assume_zero ignored for the final pass: the new destination "
                "volumes of %s are read in full",
                ", ".join(sorted(created)),
            )
        self.volume_map = {}
        for dev in sorted(source_map):
            entry = source_map[dev]
            self.volume_map[dev] = {
                "source_id": entry["source_id"],
                # the volume attached at source_dev, which blocksync checks (SDD 6.2)
                "tmp_volume_id": entry.get("tmp_volume_id"),
                "source_dev": entry["source_dev"],
                "dest_id": self.state.dest_volumes[dev]["dest_id"],
                "dest_dev": None,
                "name": self.state.dest_volumes[dev]["name"],
                "size": self.state.dest_volumes[dev]["size"],
                "bootable": self.state.dest_volumes[dev]["bootable"],
                "assume_zero": bool(assume_zero and dev in created),
                "progress": 0.0,
            }
        uses = self._plan_extents(kind, source_map)
        summaries = []
        error = None
        try:
            self._attach_destination_volumes()
            self._install_blocksync()
            self._prepare_extents(uses, source_map)
            summaries = self._run_receivers()
        except BaseException as err:
            error = err
            raise
        finally:
            self._finish_pass(error)
        for dev, summary in zip(sorted(self.volume_map), summaries):
            if dev in uses and "missed_chunks" in summary:
                uses[dev]["missed"] = int(summary["missed_chunks"] or 0)
                if uses[dev]["missed"] and dev not in self.state.extents_off:
                    # the extents missed a change: tracking is off for the disk (SDD 28.5)
                    self.state.extents_off.append(dev)
        sync_pass = {
            "number": number,
            "kind": kind,
            "started_at": started_at,
            "ended_at": utc_now(),
            "bytes_scanned": sum(int(s["bytes_scanned"]) for s in summaries),
            "bytes_changed": sum(int(s["bytes_changed"]) for s in summaries),
            "bytes_transferred": sum(int(s["bytes_transferred"]) for s in summaries),
            "duration_s": round(time.monotonic() - started, 3),
            "extents": uses,
        }
        self.state.passes.append(sync_pass)
        self.state.transfer_uuid = self.transfer_uuid
        self.state.save()
        return sync_pass

    # --- extent tracking (SDD 28.4, 28.5) ----------------------------------

    def _plan_extents(self, kind, source_map):
        """Each device's ExtentUse before anything ran: the reason it scans in full, else
        checked, or read on a final pass given read after a clean check. {} with extents off."""
        uses = {}
        if self.extents == "off":
            return uses
        for dev in sorted(source_map):
            entry = source_map[dev]
            use = _extent_use(self.volume_map[dev]["assume_zero"])
            reason = self._scan_reason(dev, entry)
            if reason is None and kind == "final" and self.extents == "read":
                if self._clean_check(dev):
                    use["mode"] = "read"
                else:
                    reason = "unchecked"
            if reason is None and use["mode"] == "scanned":
                use["mode"] = "checked"
            use["reason"] = reason
            uses[dev] = use
        return uses

    def _scan_reason(self, dev, entry):
        """Why the pass scans ``dev`` in full, a reason of SDD 28.5, or None when it has a base
        it can diff from."""
        if not entry.get("source_id") or not self.ceph["pools"].get(entry.get("host") or ""):
            return "not_tracked"
        if entry.get("encrypted"):
            return "encrypted"
        if dev in self.state.extents_off:
            return "missed"
        base = self.state.extent_bases.get(dev)
        if base is None:
            return "first_pass" if not self.state.passes else "no_base"
        if entry.get("base_gone"):
            return "base_gone"
        recorded = self.state.dest_volumes.get(dev) or {}
        if (
            base.get("source_volume_id") != entry["source_id"]
            or base.get("dest_volume_id") != recorded.get("dest_id")
        ):
            return "no_base"
        if base.get("size") != entry.get("size") or base.get("name_id") != entry.get("name_id"):
            return "resized"
        if not base.get("full_read"):
            return "assumed_zero"
        return None

    def _clean_check(self, dev):
        """At least one checked pass of ``dev`` ran and none found a miss (SDD 28.5)."""
        checks = [
            (p.get("extents") or {}).get(dev)
            for p in self.state.passes
            if (p.get("extents") or {}).get(dev, {}).get("mode") == "checked"
        ]
        return bool(checks) and all(not c.get("missed") for c in checks)

    def _prepare_extents(self, uses, source_map):
        """The extents of each device that diffs: queried on the source host, written beside the
        sender's script there, named for the sender; a query that failed scans the disk (SDD
        28.5). Tracking never fails the pass; a refused host key does (SDD 6.6)."""
        for dev in sorted(uses):
            use = uses[dev]
            if use["mode"] == "scanned":
                continue
            entry = source_map[dev]
            base = self.state.extent_bases[dev]
            found = extent_query.query_extents(
                self._source_shell(),
                ceph_conf=self.ceph["conf"],
                ceph_keyring=self.ceph["keyring"],
                ceph_client=self.ceph["client"],
                pool=self.ceph["pools"][entry["host"]],
                volume_id=entry["source_id"],
                name_id=entry.get("name_id") or entry["source_id"],
                size_gib=entry["size"],
                base_snapshot_id=base["snapshot_id"],
                snapshot_id=entry["snap_id"],
                timeout=self.ceph["timeout"],
            )
            use["query_s"] = found["query_s"]
            if found["extents"] is None:
                use["mode"], use["reason"] = "scanned", found["reason"]
                continue
            path = "%s/extents-%s.json" % (
                self.source_script.rsplit("/", 1)[0],
                entry["tmp_volume_id"],
            )
            fd, local_path = tempfile.mkstemp(prefix="seamless-extents-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(found["extents"], f)
                status = self._source_shell().scp_to(local_path, path)
            finally:
                os.unlink(local_path)
            if status != 0:
                self.log.warning(
                    "Could not copy the extents of %s to the source conversion host (scp exit "
                    "status %s): the pass scans it in full",
                    dev,
                    status,
                )
                use["mode"], use["reason"] = "scanned", extent_query.QUERY_FAILED
                continue
            self.volume_map[dev]["extents_path"] = path
            self.volume_map[dev]["extents_mode"] = "read" if use["mode"] == "read" else "check"

    def block_device_mapping(self):
        """BDM of the destination volumes of the server's current disks."""
        source_map = (self.state.pending_snapshot or {}).get("volume_map") or self.volume_map
        devices = [dev for dev in source_map if dev in self.state.dest_volumes]
        return build_warm_block_device_mapping(
            {dev: self.state.dest_volumes[dev] for dev in devices}
        )

    # --- volumes -----------------------------------------------------------

    def _source_volume_map(self):
        pending = self.state.pending_snapshot
        if pending is None:
            raise RuntimeError(
                "No pending snapshot for server %s: run import_workload_warm_snapshot "
                "with state=present first." % self.state.server_id
            )
        if pending.get("transfer_uuid") != self.transfer_uuid:
            raise RuntimeError(
                "The pending snapshot belongs to transfer %s, not %s."
                % (pending.get("transfer_uuid"), self.transfer_uuid)
            )
        if not snapshot_complete(pending):
            raise RuntimeError(
                "The pending snapshot of transfer %s is incomplete." % self.transfer_uuid
            )
        return pending["volume_map"]

    def _ensure_dest_volumes(self, source_map):
        created = set()
        for dev in sorted(source_map):
            source = source_map[dev]
            recorded = self.state.dest_volumes.get(dev)
            if recorded is not None:
                volume = self._get_volume_maybe(recorded.get("dest_id"))
                if volume is not None and volume.status == "error":
                    # Cinder failed to create it: it never becomes usable
                    self.log.warning(
                        "Destination volume %s of %s is in error, deleting it and "
                        "creating a new one",
                        volume.id,
                        dev,
                    )
                    self.conn.delete_volume(volume.id, wait=True, timeout=self.timeout)
                elif volume is not None:
                    if volume.status == "creating":
                        # a pass interrupted while Cinder created it
                        volume = self._wait_volume_available(volume)
                    if source["size"] and source["size"] > recorded["size"]:
                        if (getattr(volume, "size", None) or 0) >= source["size"]:
                            # an earlier pass extended it but could not record it (a full disk):
                            # recorded now, never extended again to the size it has, which Cinder
                            # refuses (Seamless Migrate SDD 6.3, review RV29-07)
                            self.state.dest_volumes[dev]["size"] = int(volume.size)
                            self.state.save()
                        else:
                            self._extend_dest_volume(dev, volume, source["size"])
                    if recorded.get("bootable"):
                        # set again: a pass interrupted between the create and the flag
                        # left it unset, and Nova refuses to boot from such a volume
                        self.conn.block_storage.set_volume_bootable_status(volume, True)
                    continue
                else:
                    self.log.warning(
                        "Destination volume %s of %s is gone, creating a new one",
                        recorded.get("dest_id"),
                        dev,
                    )
            self._create_dest_volume(dev, source)
            created.add(dev)
        return created

    def _create_dest_volume(self, dev, source):
        # Same parameters as the cold path, whose boot volume_map entry
        # points at the temporary copy of the boot volume.
        cold_mapping = {
            "name": source["name"],
            "size": source["size"],
            "bootable": source["bootable"],
            "source_id": source["tmp_volume_id"] if dev == BOOT_DEVICE else source["source_id"],
            # the serialized type (mapped by the user in workloads.yml), never the raw
            # source-cloud type recorded by the snapshot
            "volume_type": serialized_volume_type(self.ser_server, volume_id=source["source_id"])
            if source.get("source_id")
            else None,
        }
        params = destination_volume_sdk_params(
            self.conn,
            self.ser_server,
            dev,
            cold_mapping,
            self.timeout,
            preserve_volume_type=self.preserve_volume_type,
        )
        params.pop("wait", None)
        params.pop("timeout", None)
        bootable = params.pop("bootable", None)
        # Record the id before waiting so an interrupted run never leaks or
        # duplicates a destination volume.
        volume = self.conn.create_volume(wait=False, **params)
        self.state.dest_volumes[dev] = {
            "dest_id": volume.id,
            "size": params["size"],
            "bootable": bool(bootable),
            "name": params.get("name"),
        }
        try:
            self.state.save()
        except Exception:
            # no record names the volume (a full disk): it would outlive every
            # rollback (Seamless Migrate SDD 6.3, audit A-05)
            self._delete_unrecorded_volume(volume, self.timeout)
            raise
        volume = self._wait_volume_available(volume)
        if bootable is not None:
            self.conn.block_storage.set_volume_bootable_status(volume, bootable)

    def _extend_dest_volume(self, dev, volume, size):
        self.log.info("Extending destination volume %s of %s to %s GB", volume.id, dev, size)
        self.conn.block_storage.extend_volume(volume, size)
        self._wait_volume_available(volume)
        self.state.dest_volumes[dev]["size"] = size
        self.state.save()

    @use_lock(ATTACH_LOCK_FILE_DESTINATION)
    def _attach_destination_volumes(self):
        def update_dest(mapping, dev_path):
            mapping["dest_dev"] = dev_path
            return mapping

        def volume_id(mapping):
            return mapping["dest_id"]

        self._attach_volumes(
            self.conn,
            "destination",
            (self._converter, self.shell.cmd_out, update_dest, volume_id),
        )

    # --- blocksync -----------------------------------------------------------

    def _source_shell(self):
        """The control plane's shell to the source host - the copy of blocksync and its removal -,
        pinned by its address alone: the module knows no server id for it (SDD 6.6)."""
        return self._shell(self.source_conversion_host_address, self.src_ssh_user, "source")

    def _install_blocksync(self):
        """Copy blocksync into a private directory mktemp makes on each host - on the
        destination host alone through a run's link, whose script the source host runs - and
        note its SHA-256, which each host checks before sudo runs it (R-02, SDD 6.4, 26.6)."""
        source = blocksync_source()
        self.script_sha256 = hashlib.sha256(source.encode("utf-8")).hexdigest()
        fd, local_path = tempfile.mkstemp(prefix="seamless-blocksync-", suffix=".py")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(source)
            shells = [("dest_script", self.shell)]
            if not self.link:
                shells.append(("source_script", self._source_shell()))
            for attribute, shell in shells:
                template = blocksync_remote_dir(self.transfer_uuid) + ".XXXXXXXXXX"
                directory = shell.cmd_out(["mktemp", "-d", shlex.quote(template)]).strip()
                if not directory.startswith(blocksync_remote_dir(self.transfer_uuid) + "."):
                    raise RuntimeError(
                        "mktemp on %s made no directory for blocksync: %r"
                        % (shell.address, directory)
                    )
                script = directory + "/" + BLOCKSYNC_SCRIPT
                rc = shell.scp_to(local_path, script)
                if rc != 0:
                    raise RuntimeError(
                        "Could not copy blocksync to %s (scp exit status %s)"
                        % (shell.address, rc)
                    )
                setattr(self, attribute, script)
        finally:
            os.unlink(local_path)

    def _run_receivers(self):
        devices = sorted(self.volume_map)
        if not devices:
            return []
        parallel = min(self.parallel_disks, len(devices))
        if parallel == 1:
            return [self._sync_device(dev) for dev in devices]
        results = {}
        errors = []
        refused = None
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            futures = {pool.submit(self._sync_device, dev): dev for dev in devices}
            for future in as_completed(futures):
                dev = futures[future]
                try:
                    results[dev] = future.result()
                except Exception as err:  # pylint: disable=broad-except
                    if not errors:
                        self._cancel_receivers()
                    errors.append("%s: %s" % (dev, err))
                    if refused is None and isinstance(err, SshRefused):
                        refused = err
        if refused is not None:
            # a refused link is every disk's: it fails the pass by its own message (SDD 6.6)
            raise refused
        if errors:
            raise RuntimeError("blocksync failed: " + "; ".join(sorted(errors)))
        return [results[dev] for dev in devices]

    def _sync_device(self, dev):
        if self._cancelled.is_set():
            raise RuntimeError("cancelled after another disk failed")
        mapping = self.volume_map[dev]
        # the receiver's hop logs in as the source host's user; it runs as this host's own,
        # the link key's owner (SDD 6.5) - the run's link's, pinned to the source host's key
        # given known_hosts (SDD 26.6)
        source_ssh = link_shell(
            self.source_conversion_host_address,
            self.src_ssh_user,
            self.link,
            known_hosts=self.ssh_known_hosts,
        ).ssh_preamble()
        command = blocksync_receive_command(
            self.transfer_uuid,
            mapping["dest_dev"],
            mapping["source_dev"],
            source_ssh,
            self.ssh_user,
            chunk_size=self.chunk_size,
            workers=self.workers,
            assume_zero=mapping["assume_zero"],
            progress_interval=self.progress_interval,
            python=self.python_interpreter,
            source_serial=mapping.get("tmp_volume_id"),
            dest_serial=mapping.get("dest_id"),
            dest_script=self.dest_script,
            source_script=self.source_script,
            sha256=self.script_sha256,
            source_gate=bool(self.link),
            extents_path=mapping.get("extents_path"),
            extents_mode=mapping.get("extents_mode"),
        )
        self.log.info("Synchronising %s: %s", dev, " ".join(command))
        self._update_progress(dev, 0.0)
        process = self.shell.cmd_sub(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        with self._receivers_lock:
            self._receivers[dev] = process
        stdout = []
        said = []
        reader = threading.Thread(target=lambda: stdout.extend(process.stdout))
        reader.daemon = True
        reader.start()
        try:
            for line in process.stderr:
                progress = parse_blocksync_progress(line)
                if progress is not None:
                    self._update_progress(dev, progress["pct"])
                elif line.strip():
                    said.append(line)
                    self.log.info("blocksync %s: %s", dev, line.rstrip())
            returncode = process.wait()
            reader.join()
        finally:
            with self._receivers_lock:
                self._receivers.pop(dev, None)
        if returncode != 0 and (self.ssh_known_hosts or self.link):
            # the sender's ssh - the link - speaks on the receiver's stderr: the source host
            # refusing it - its login, a forward or its host key - is a refusal, never a failed
            # pass to retry (SDD 6.6, 26.5, 26.6)
            refused = link_host_key_refused(
                "".join(said),
                self.source_conversion_host_address,
                self.src_ssh_user,
                self.ssh_known_hosts,
            )
            if refused is not None:
                raise refused
            reason = refused_link("".join(said), self.source_conversion_host_address)
            if reason is not None:
                raise link_refused(self.source_conversion_host_address, reason)
        summary = parse_blocksync_summary("".join(stdout))
        if returncode != 0 or not summary or summary.get("ok") is not True:
            reason = (summary or {}).get("error") or "no summary was printed"
            raise RuntimeError(
                "blocksync of %s failed (exit status %s): %s" % (dev, returncode, reason)
            )
        self.log.info("blocksync %s summary: %s", dev, summary)
        self._update_progress(dev, 100.0)
        return summary

    def _forget_senders(self):
        """The source host's side of the pass: its senders stopped and its copy removed - or,
        through a run's link, the senders the gate started, its script left to the link's
        removal (SDD 26.6)."""
        if not self.link:
            self._forget_transfer(self._source_shell(), self.transfer_uuid)
            return
        command = ["sudo", "pkill", "-f", shlex.quote(sender_pattern(self.link["script"]))]
        try:
            self._source_shell().cmd_val(command)
        except (OSError, subprocess.SubprocessError) as err:
            self.log.warning("Command %s failed on %s: %s", command, self.source_conversion_host_address, err)

    def _cancel_receivers(self):
        self._cancelled.set()
        with self._receivers_lock:
            processes = list(self._receivers.values())
        for process in processes:
            try:
                process.terminate()
            except OSError:
                pass

    def _update_progress(self, dev_path, progress):
        with self._progress_lock:
            super(OpenstackWarmSync, self)._update_progress(dev_path, progress)

    def _finish_pass(self, error):
        """Stop receivers, remove the script and detach the volumes.

        Failures here are logged; they are raised only if the pass itself
        succeeded, so they never mask the original error.
        """
        steps = (
            self._cancel_receivers,
            lambda: self._forget_transfer(self.shell, self.transfer_uuid),
            self._forget_senders,
            self._detach_volumes_from_destination_converter,
        )
        first_failure = None
        for step in steps:
            try:
                step()
            except Exception as err:  # pylint: disable=broad-except
                self.log.error("Cleanup after the sync pass failed: %s", err)
                if first_failure is None:
                    first_failure = err
        if error is None and first_failure is not None:
            raise first_failure


#: what the state file keeps of a destination volume (SDD 6.3)
RECORDED_VOLUME_KEYS = ("dest_id", "size", "bootable", "name")


def record_destination_server(state_dir, server_id, destination_server_id, server_name=None):
    """Record the destination server created for ``server_id`` (cutover)."""
    state = WarmState.load(state_dir, server_id)
    state.destination_server_id = destination_server_id
    if server_name and not state.server_name:
        state.server_name = server_name
    state.save()
    return state


def record_destination_volumes(state_dir, server_id, volume_map, server_name=None):
    """Record the destination volumes a cold transfer created for ``server_id`` (SDD 6.3): each
    device of ``volume_map`` with a ``dest_id``, with its size, bootable flag and name as the warm
    path records its volumes, keeping what the state file already holds. A cold retry never
    reuses them, so a cold rollback deletes exactly these (SDD 7). Returns whether the file
    changed and the recorded volume ids; a map with no created volume writes nothing."""
    created = dict(
        (dev, dict((key, entry[key]) for key in RECORDED_VOLUME_KEYS if key in entry))
        for dev, entry in (volume_map or {}).items()
        if isinstance(entry, dict) and entry.get("dest_id")
    )
    if not created:
        return False, []
    state = WarmState.load(state_dir, server_id)
    changed = False
    for dev, recorded in sorted(created.items()):
        if state.dest_volumes.get(dev) != recorded:
            state.dest_volumes[dev] = recorded
            changed = True
    if server_name and not state.server_name:
        state.server_name = server_name
        changed = True
    if changed:
        state.save()
    return changed, sorted(entry["dest_id"] for entry in created.values())


class WarmRollback:
    """Destination-side rollback of one workload (SDD 6.5).

    Deletes the destination server recorded in the warm state - or, when
    none is recorded or Nova no longer has the recorded one, the single
    server named like the workload that holds a recorded volume, built from
    them though Nova's answer to its create was lost; with ``match_by_name``
    and no state file at all (a workload migrated before anything was
    recorded for it), the only destination server with exactly the
    workload's name (SDD 6.4) - then the destination ports created through
    Neutron for ``source_port_ids`` - Nova keeps them when it deletes their
    server, and a cutover can fail between creating them and creating the
    server (SDD 6.6). With ``delete_volumes`` it also deletes the
    destination volumes - the recorded ones, or without a state file every
    volume attached to that server - and empties the warm state: the file
    stays, holding no volume, pass or server, as the sign that the
    workload's migration recorded it, and a pending source snapshot's
    record stays so its temporary resources can still be cleaned up (SDD
    6.3).
    """

    def __init__(
        self,
        conn,
        state,
        server_name=None,
        match_by_name=False,
        dst_filters=None,
        timeout=DEFAULT_TIMEOUT,
        conversion_host=None,
        source_port_ids=None,
    ):
        self.conn = conn
        self.state = state
        self.source_port_ids = list(source_port_ids or [])
        self.server_name = server_name or state.server_name
        self.match_by_name = match_by_name
        self.dst_filters = dst_filters or {}
        self.timeout = timeout
        # Name or id of the destination conversion host: the only other
        # server a destination volume is ever detached from.
        self.conversion_host = conversion_host
        self.log = logging.getLogger("osp-osp")

    def run(self, delete_volumes=False):
        result = {
            "changed": False,
            "deleted_server_id": None,
            "deleted_volume_ids": [],
            "kept_volume_ids": [],
            "deleted_port_ids": [],
            "state_cleared": False,
        }
        recorded = self.state.exists()
        volume_ids = [
            self.state.dest_volumes[dev]["dest_id"] for dev in sorted(self.state.dest_volumes)
        ]
        # With a warm state its volumes are the migration's; another volume attached to the
        # destination server (e.g. by an operator after the cutover) is kept (SDD 6.5). Without
        # one (cold) the destination server's attachments are the migration's.
        foreign = []
        destination = self._find_destination_server()
        if destination is not None:
            for attachment in self.conn.compute.volume_attachments(destination):
                if attachment.volume_id in volume_ids:
                    continue
                if recorded:
                    foreign.append(attachment.volume_id)
                else:
                    volume_ids.append(attachment.volume_id)
            self.log.info("Deleting destination server %s", destination.id)
            self.conn.compute.delete_server(destination)
            self.conn.compute.wait_for_delete(destination, wait=self.timeout)
            result["changed"] = True
            result["deleted_server_id"] = destination.id
        if recorded and self.state.destination_server_id is not None:
            self.state.destination_server_id = None
            self.state.save()
        if recorded and destination is not None and (self.state.extent_bases or self.state.extents_off):
            # that server wrote to the volumes: no base holds (SDD 28.5); the source-side
            # cleanup of the rollback role removes the snapshots themselves
            self.log.info(
                "Clearing the extent bases of %s after deleting server %s (snapshots %s)",
                self.state.server_id,
                destination.id,
                ", ".join(b["snapshot_id"] for b in self.state.extent_bases.values()) or "none",
            )
            self.state.extent_bases = {}
            self.state.extents_off = []
            self.state.save()
        result["deleted_port_ids"] = self._delete_ports(result["deleted_server_id"])
        if result["deleted_port_ids"]:
            result["changed"] = True
        if not delete_volumes:
            return result

        result["kept_volume_ids"].extend(foreign)
        for volume_id in volume_ids:
            deleted = self._delete_volume(volume_id)
            if deleted is None:
                result["kept_volume_ids"].append(volume_id)
                continue
            if deleted:
                result["changed"] = True
                result["deleted_volume_ids"].append(volume_id)
            for dev, entry in list(self.state.dest_volumes.items()):
                if entry["dest_id"] == volume_id:
                    del self.state.dest_volumes[dev]
            if recorded:
                self.state.save()
        if recorded:
            if self.state.pending_snapshot is not None:
                self.log.warning(
                    "Keeping the pending snapshot of %s: its source snapshot of transfer %s "
                    "still has to be cleaned up",
                    self.state.server_id,
                    self.state.pending_snapshot.get("transfer_uuid"),
                )
            # emptied, never removed: the file is the sign that the workload's migration recorded
            # it, so no later rollback takes a same-named server it does not record for the
            # migration's (SDD 6.3, 6.4)
            if self.state.dest_volumes or self.state.passes:
                self.state.dest_volumes = {}
                self.state.passes = []
                self.state.save()
                result["changed"] = True
            result["state_cleared"] = True
        return result

    def _delete_ports(self, deleted_server_id):
        """Delete the destination ports created through Neutron for the
        workload's source ports, unbound or bound to the server just deleted;
        a port another server uses is kept (SDD 6.6)."""
        deleted = []
        for source_port_id in self.source_port_ids:
            marker = port_description(source_port_id)
            for port in self.conn.network.ports(description=marker):
                if port.description != marker:
                    continue  # never trust the filter alone before a delete
                if port.device_id and port.device_id != deleted_server_id:
                    self.log.warning(
                        "Keeping destination port %s: server %s uses it", port.id, port.device_id
                    )
                    continue
                self.log.info("Deleting destination port %s", port.id)
                self.conn.network.delete_port(port, ignore_missing=True)
                deleted.append(port.id)
        return deleted

    def _find_destination_server(self):
        if self.state.destination_server_id:
            recorded = self.conn.compute.find_server(
                self.state.destination_server_id, ignore_missing=True
            )
            if recorded is not None:
                return recorded
        if self.state.exists():
            # no server recorded, or the recorded one is gone - deleted since, while a re-run's
            # create whose answer was lost left its id recorded: Nova may have accepted a create
            # whose answer never arrived (SDD 6.4, review RV3-06, RV4-04)
            return self._server_built_from_recorded_volumes()
        if not (self.match_by_name and self.server_name):
            # the name serves only a workload migrated before anything was recorded for it
            return None
        # Nova filters names by regular expression; compare exactly as well.
        candidates = [
            candidate
            for candidate in self.conn.compute.servers(
                name="^%s$" % re.escape(self.server_name), **self.dst_filters
            )
            if candidate.name == self.server_name
        ]
        if len(candidates) > 1:
            raise RuntimeError(
                "Several destination servers are named %s (%s); refusing to guess"
                % (self.server_name, ", ".join(sorted(c.id for c in candidates)))
            )
        return candidates[0] if candidates else None

    def _server_built_from_recorded_volumes(self):
        """The single server named like the workload that holds one of the recorded volumes,
        attached through Nova and not to the destination conversion host: built from them, it is
        the migration's own; a same-named server holding none of them is another one (SDD 6.4)."""
        if not self.server_name:
            return None
        holders = set()
        for entry in self.state.dest_volumes.values():
            volume = volume_or_none(self.conn, entry["dest_id"])
            for attachment in getattr(volume, "attachments", None) or []:
                holder = self.conn.get_server_by_id(attachment["server_id"])
                if holder is None or self._is_conversion_host(holder):
                    continue
                if holder.name == self.server_name:
                    holders.add(holder.id)
        if len(holders) > 1:
            raise RuntimeError(
                "Several destination servers named %s hold the volumes recorded for %s (%s); "
                "refusing to guess"
                % (self.server_name, self.state.server_id, ", ".join(sorted(holders)))
            )
        if not holders:
            return None
        return self.conn.compute.find_server(holders.pop(), ignore_missing=True)

    def _is_conversion_host(self, holder):
        return self.conversion_host is not None and self.conversion_host in (
            holder.id,
            getattr(holder, "name", None),
        )

    def _delete_volume(self, volume_id):
        """True when deleted, False when already gone, None when kept because
        another server than the destination conversion host still uses it."""
        volume = volume_or_none(self.conn, volume_id)
        if volume is None:
            return False
        for second in range(self.timeout):
            volume = volume_or_none(self.conn, volume_id)
            if volume is None:
                return False
            if getattr(volume, "status", None) == "deleting":
                # Cinder deletes it already - the boot volume Nova deletes with its server
                # (delete_on_termination): a second DELETE is refused (SDD 6.4)
                self._wait_gone(volume_id)
                return False
            if not volume.attachments:
                break
            # Attachments left on the destination conversion host after an
            # interrupted pass are removed; those of the deleted destination
            # server go away on their own. Any other holder (a shared volume
            # attached to another server) owns data outside this migration:
            # the volume is kept.
            for attachment in list(volume.attachments):
                holder = self.conn.get_server_by_id(attachment["server_id"])
                if holder is None:
                    continue
                if not self._is_conversion_host(holder):
                    self.log.warning(
                        "Keeping destination volume %s: it is attached to server %s, "
                        "which is not the destination conversion host",
                        volume_id,
                        holder.id,
                    )
                    return None
                self.log.info("Detaching volume %s from %s", volume_id, holder.id)
                detach_volume_bounded(self.conn, holder, volume, self.timeout)
            time.sleep(1)
        else:
            raise RuntimeError("Volume %s is still attached, cannot delete it" % volume_id)
        self.log.info("Deleting destination volume %s", volume_id)
        try:
            self.conn.delete_volume(name_or_id=volume_id, wait=True, timeout=self.timeout)
        except Exception:  # pylint: disable=broad-except
            # Nova may have begun deleting it since the read above: then it is going anyway
            volume = volume_or_none(self.conn, volume_id)
            if volume is None:
                return False
            if getattr(volume, "status", None) != "deleting":
                raise
            self._wait_gone(volume_id)
            return False
        return True

    def _wait_gone(self, volume_id):
        """Wait until a volume Cinder is deleting is gone (SDD 6.4)."""
        for second in range(self.timeout):
            if volume_or_none(self.conn, volume_id) is None:
                return
            time.sleep(1)
        raise RuntimeError(
            "Volume %s is still being deleted after %s s" % (volume_id, self.timeout)
        )
