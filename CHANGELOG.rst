.. Modified by the Seamless Migrate project, 2026.

Changelog
=========

This project follows a simple changelog to satisfy collection metadata validation.

1.0.2
-----

- Maintenance updates for CI, linting, and sanity checks.

1.0.3
-----

- Change openstacksdk version in AEE to 4.5.0 to stop github CI from failing

1.0.4
-----

- Remove mention to OCP in the readme
- Revert make file change for submodule
- Add pylint, create bindep in root repo and remove useless dep in galaxy.yml
- Remove community.general dependency
- Cert checks
- update checksum to usedforsecurity=false

1.0.5
-----

- Add documentation for stringFilter module
- Add galaxy ignore file and fix links in the README
- Move import on top the module

1.1.0
-----

- The rescues of ``import_workloads`` and of ``import_workloads_warm``'s pre-copy and cutover report a module that
  crashed by the error it escaped with, its traceback's last line, in place of ``MODULE FAILURE: No start of json char
  found`` (``MODULE FAILURE: keystoneauth1.exceptions.connection.ConnectFailure: ...``), and nothing else of the
  traceback (Seamless Migrate SDD 7.2, lab finding 49). Before, the cold stop's ``server_action``, whose wait met a
  connection dropped while nova-api was blocked, failed the import with no cause, and the cutover was not retried.
- The modules that connect through ``os_auth.get_connection`` fail with a cloud's error that escapes them -
  openstacksdk's, keystoneauth's, requests' or urllib3's - by its class and its words, through
  ``os_auth.fail_readably``: ``ConnectFailure: Unable to establish connection to ...: ('Connection aborted.',
  RemoteDisconnected('Remote end closed connection without response'))`` (Seamless Migrate SDD 7.2, lab finding
  47). Before, such an error escaped as a traceback: RHOSO 18.0's route closed a pre-staging's security group rule
  request without a response, and the module failed with ``MODULE FAILURE: No start of json char found``, the cause
  cut off at urllib3. An error raised before the module connected escapes as before.
- Every module that connects through ``os_auth.get_connection`` signs in before its first call, and a sign-in
  that fails fails the module with the cloud's name and Keystone's status - ``the sign-in to cloud 'dst'
  failed: HTTP 401 Unauthorized - Keystone refused its credential (expired, deleted, revoked or wrong)`` -, or
  the failure's kind (``ConnectFailure``, ``ConnectTimeout``) for a Keystone it could not reach (Seamless
  Migrate SDD 7.1, lab finding 41). A connection signed in at its first call, and Keystone's refusal escaped as
  a traceback: an application credential that expired in the middle of a warm pass made ``auth_info`` and the
  pass's modules fail with ``MODULE FAILURE: No start of json char found``, the reason cut off. The token
  serves the module's later calls, so it signs in no more often than before.
- ``import_network`` takes ``overlay_provider_attributes`` and the ``import_networks`` role
  ``os_migrate_networks_overlay_provider_attributes`` (default: true, upstream's behaviour): with false, an
  overlay network (geneve, vxlan, gre) is imported without its type, physical network, segmentation ID and
  segments, so the destination allocates it a segment of its own (Seamless Migrate SDD 7.2, lab finding #21).
  An admin credential exports them and Neutron lets an admin alone set them, so a project credential's import
  of such an export was refused (403); a segment of one cloud means nothing in another. A flat or VLAN
  network keeps them.
- ``import_workload_transfer_volumes`` maps the boot volume with ``delete_on_termination: false``, as every
  other volume and the warm cutover's (Seamless Migrate SDD 6.3, lab finding #16): deleting a cold-migrated
  server deleted the VM's boot disk with it. A rollback deletes the volumes the cold import recorded itself.
- ``import_routers`` puts a router's gateway on the destination's external network of the source's name when
  the source's project does not own it there (Seamless Migrate SDD 7.2, lab finding #10): the network the
  reference names in its own project, as before, else the only external network of that name the credential
  sees. Which project owns an external network is each cloud's own choice - ``service`` on a Kolla cloud,
  ``admin`` on RHOSO - so a Kolla router failed to import into RHOSO with ``ResourceNotFound``. A reference
  whose project the destination lacks now names no resource there (``ResourceNotFound`` when required, else
  none) instead of failing with a ``TypeError``.
- The router interface roles take their own routers filter, ``os_migrate_router_interfaces_filter`` (default:
  ``os_migrate_routers_filter``), and ``import_router_interfaces`` imports only the interfaces on a network of
  ``os_migrate_router_interfaces_networks_filter`` (default: any) (Seamless Migrate SDD 7.2, lab finding #13).
  Seamless Migrate's pre-staging uses them to give a router the destination already holds by name its
  interfaces on the networks it pre-staged, and no interface on a subnet the destination had: before, such a
  router got none, the pre-staged subnet reached no external network, and the VM's floating IP failed after
  its source stopped.
- ``import_router_interface`` adds an interface on its subnet's gateway address by subnet, as ``openstack
  router add subnet`` does, and any other interface's port keeps only its own addresses once the router has it
  (Seamless Migrate SDD 7.2, lab finding #39). Before, it created every interface's port first: on a network
  with a SLAAC or DHCPv6-stateless IPv6 subnet, Neutron added that subnet's address to the IPv4 interface's
  port and refused the IPv6 gateway on a port of its own (HTTP 400), so a dual-stack router failed to import.
  An interface's existing port is updated with its addresses alone: the update sent ``network_id`` too, which
  Neutron refuses (HTTP 400, "Cannot update read-only attribute"), so a retry never converged.
- ``import_workload_dst_check`` refuses, before the source stops, a floating IP that Neutron could not
  associate with its port (Seamless Migrate SDD 6.6): Neutron associates a floating IP only through a
  router that has an interface on the subnet of the port's fixed IP and its gateway on the floating IP's
  network (``get_router_for_floatingip``), for a new floating IP (``floating_ip_mode`` ``new``, or ``auto``
  without a detached one) and an attached one (``existing``, or ``auto`` with one) alike. The check looks
  that router up as Neutron does, for any project's router, so a router whose gateway is on an admin's
  external network counts. It refuses only what the credential sees whole: an admin's token, or the
  credential's own network, and every router of those interfaces. Before, an unrouted subnet failed the
  import with Neutron's ``ExternalGatewayForFloatingIPNotFound`` after Nova created the server, the source
  stopped. A warm pass reports it as a warning and in its ``cutover_refusals``.
- A failed cold import says why (Seamless Migrate SDD 6.6, lab finding 14): the ``import_workloads``
  rescue's last error now names the task that failed and that task's own message, as in "Failed to
  import vm1. Task 'Create destination instance' failed: ...". Before, the run's last error line -
  which Seamless Migrate keeps as the migration's error and its event - said only "Failed to import
  vm1.", and a Neutron 404 on a floating IP had to be found in the destination's Neutron logs. The
  rescue reads the failure in its first task, before any cleanup, and keeps only the message, never
  the result, which may hold what the module was given: on one line, past 300 characters cut in its
  middle.
- ``import_workload_create_instance`` reports a destination server that failed (Seamless Migrate SDD 6.3, 7.2):
  a server Nova put in ERROR, or found so as recorded, fails the module with its id and Nova's fault
  ("No valid host was found."), and a create the destination refuses with the refusal. Before, openstacksdk's
  error left the module without a result, and a cutover read only "MODULE FAILURE: No start of json char
  found". A server Nova accepted stays recorded in the warm state for the rollback.
- The cold transfer's ``virt-sparsify`` is bounded (Seamless Migrate SDD 6.6, lab finding 12). On a nested
  conversion host its appliance read 4 MB in ten minutes while the stopped source waited. It now runs on the
  destination conversion host under ``timeout -k 30``: 120 s plus 10 s per GiB of the volume. The module's own
  wait gives up 90 s after that and kills its ssh. When the sparsify runs past its bound or fails in any other
  way, every process on that host whose command line names the overlay is killed first, the libguestfs
  appliance's qemu among them. Then the overlay is removed and the whole device copied, and the log says why.
  ``LIBGUESTFS_BACKEND=direct`` is now set on the conversion host's command line. ssh never carried the module's
  environment there, so on the RHEL family libguestfs used libvirt, and the appliance was not virt-sparsify's
  child.
- ``conversion_host`` keeps to its side's project (Seamless Migrate SDD 7.2, 27.6): the deploy and delete
  playbooks pass the prelude's ``os_migrate_{src,dst}_project_id`` as ``os_migrate_conversion_project_id``,
  which the role names as the ``project`` of its network, subnet, router, security group and rule tasks;
  the router, the server and the floating IP's ``nat_destination`` take the network by id, and the server
  its security group by id. Neutron shows an admin every project's resources, so once a plan with a
  project credential had deployed its conversion host, an admin's deploy failed with "More than one
  Network exists with the name 'os_migrate_conv'". Empty, no project is named, as upstream.
- ``conversion_host_content`` installs ``ceph-common`` on the source conversion host of a plan that tracks extents (``os_migrate_conversion_host_ceph_client``; Seamless Migrate SDD 6.5, 21.6, plan task CE5), from the Red Hat Ceph Tools repository on RHEL, the CentOS Storage SIG on the rest of the RHEL family and Ubuntu's archive.
- Warm passes track a Ceph volume's changed extents (Seamless Migrate SDD 28, plan task CE4): ``import_workload_warm_snapshot`` keeps a completed pass's snapshot as the disk's base with ``keep_base``, ``import_workload_warm_sync`` takes ``extents`` (``off``, ``check``, ``read``), the run's Ceph files, user, pools and query timeout, records each disk's mode and reason in the pass, and the link's gate admits the sender's extents file beside its script; the role's ``os_migrate_warm_extents_precopy`` and ``os_migrate_warm_extents_final`` turn it on. The extent query (``plugins/module_utils/extents.py``, plan task CE3) lists what changed since the base with ``rbd diff`` from the base's snapshot (``--from-snap``, ``--whole-object``) on the source conversion host, sorted and merged; the run's ``ceph.conf`` and keyring go into a fresh 0700 directory there for each query and are removed after it. A query that fails or times out is the reason ``query_failed``, never a failed pass: that disk is scanned in full. The warm role's rollback - which a cancel's cleanup runs too - deletes the bases a tracked migration keeps between passes, not only a pending snapshot, so no snapshot stays on the source volumes (SDD 6.4, 28.4); a base kept from a ``read`` pass is recorded as not read in full, so the next pass scans that disk (``assumed_zero``, SDD 28.5). The sync reads a source volume's Cinder pool (``os-vol-host-attr:host``), ``name_id`` and ``encrypted`` by their API names from openstacksdk 4.x's ``Volume`` resource too, whose ``.get()`` answers ``None`` for them: before, every disk of a real cloud scanned as ``not_tracked`` and an encrypted volume was not recognised (SDD 28.4).
- Warm migration of OpenStack workloads (Seamless Migrate, to RHOSO 18.0): the
  disks of a running server are copied in snapshot pre-copy passes and only the
  final chunk delta is transferred after it is stopped.
- Add ``blocksync`` (``plugins/module_utils/blocksync.py``), a stdlib-only
  BLAKE2b chunk delta-sync engine with a verified manifest digest per pass, and
  ``tests/perf/bench_blocksync.py``.
- Add the modules ``import_workload_warm_snapshot``,
  ``import_workload_warm_sync`` and ``import_workload_rollback``, the role
  ``import_workloads_warm`` and the playbooks ``import_workloads_precopy.yml``,
  ``import_workloads_cutover.yml`` and ``rollback_workloads.yml``.
- ``import_workload_create_instance`` can record the new server in the warm
  state (``warm_state_dir``) and then never creates it twice.
- ``import_from_hypervisor`` exports disks read-only, bound to
  ``os_migrate_nbdkit_bind_address`` (default ``127.0.0.1``) with
  ``--shared=1``, quotes paths, keeps logs and PID files in a private directory
  and stops a previous export only through its PID file. With
  ``os_migrate_nbdkit_protocol: tcp``, set ``os_migrate_nbdkit_bind_address``
  to the hypervisor's migration-network IP (the role refuses the loopback
  default); exports started by 1.0.5 must be stopped by hand once.
- The cold path's nbdkit export of source volumes is read-only.
- ``blocksync`` recognises all-zero chunks with a byte count before hashing them
  (about 2.5× faster on never-written regions of thin volumes; chunks with data
  are unaffected).
- The source of the conversion hosts' security group rules is configurable
  (``os_migrate_conversion_secgroup_remote_ip_prefix``).
- ``os_migrate_workloads_preserve_volume_type`` (default ``false``) makes the
  cold path and ``import_workload_warm_sync`` create destination volumes with
  the serialized ``volume_type`` instead of the destination default type.
- Progress files are replaced atomically; destination volume parameters are
  shared by the cold and warm paths.
- Remove the unused ``sshpass`` from bindep.
- Resource files are now written with ``os_migrate_version: 1.1.0``: re-export
  data exported with 1.0.5.
- Warm migration (``import_workloads_warm``, ``blocksync``): ``assume_zero``
  is never applied to a final pass; a rollback with
  ``os_migrate_rollback_delete_dest_volumes`` keeps a destination volume that
  is still attached to a server other than the destination conversion host
  (``kept_volume_ids``, new ``conversion_host`` option of
  ``import_workload_rollback``); a cutover re-run fails instead of skipping a
  recorded destination server that is in ``ERROR`` or gone; recorded
  destination volumes without a source device are reported.
- ``import_workload_warm_sync`` reuses a recorded destination volume safely: a
  bootable one is marked bootable again (a pass interrupted between the create
  and the flag left it non-bootable, and every cutover then failed after the
  source was stopped), one still ``creating`` is waited for, and one in
  ``error`` is deleted and created again.
- ``import_workload_prelim`` names the progress and log files after the VM
  through ``filesystem.workload_file_stem`` (``%``, ``/`` and NUL written
  ``%25``, ``%2F``, ``%00``): a VM name such as ``../x`` or ``/etc/x`` no
  longer makes the modules write outside ``workload_logs``. Other names keep
  their file names.
- Attach locks on the conversion hosts name their owner as
  ``{migrator hostname}:{pid}``; before it waits, a module removes a lock whose
  owner ran on its own host and is gone (a module killed by a cancel or a
  timeout), instead of treating every owner as alive. A lock of another host,
  or one written by an earlier version, is left alone.
- ``import_workload_prelim`` treats the VM name as a literal when it looks for
  a destination server of the same name (``re.escape``, then only an equal
  name counts): ``web.01`` was skipped as already migrated because of an
  unrelated ``web-01``, and a name such as ``app(`` failed.
- The conversion-host SSH runs with ``ServerAliveInterval=15`` and
  ``ServerAliveCountMax=4``: a silent network partition fails a pass after
  about a minute instead of keeping the source stopped for about two hours.
- A warm cutover re-run finishes the recorded destination server instead of
  only reporting it: ``import_workload_create_instance`` waits for it to be
  ``ACTIVE`` and adds the floating IPs it lacks (a first attempt may have
  failed after Nova created the server). Floating IP creation keeps one
  already on the server's port for that fixed address, never a second.
- ``port_creation_mode: neutron`` recreates each port with its MAC, every fixed
  IP and its security groups. The export records each port's
  ``security_group_refs`` and ``is_port_security_enabled``, and the port is
  created with them and with the description ``os-migrate:{source port id}``,
  never with ``binding_profile`` (admin-only, host-specific). A re-run uses
  again the unbound port an earlier attempt created, and refuses any other port
  with the MAC or a port exported without its security groups (Nova applies a
  server's security groups only to the ports it creates). The default ``nova``
  mode is unchanged, and data exported before stays valid.
  ``import_workload_rollback`` deletes those ports
  (``deleted_port_ids``), also when the cutover failed before the server
  existed. Nova keeps such ports when their server is deleted later.
- A fixed IP reference without ``subnet_ref`` names only its address: Nova
  gets it as ``fixed_ip`` and Neutron as ``{ip_address}``, and Neutron picks
  the subnet of the port's network that holds it. Seamless Migrate writes such
  references for a per-VM NIC override (a VM's port moved to another network
  or given other addresses). Exported references keep their ``subnet_ref``.
- ``import_workload_dst_check`` checks the ports and floating IPs before the
  source stops. It looks up what each port of the workload needs, the way the
  import will after the stop: the port's network and every fixed IP's subnet
  reference. A ``%auth%`` reference searches only the credential's own project,
  so a shared network that another project owns, or a name that two of the
  project's networks carry, is reported. Each fixed IP must also be one that
  Neutron's IPAM takes on the port:

  - a host address of its subnet, or of a subnet of the network when only the
    address is given (not an IPv4 network address, nor a broadcast address
    below a /31, nor an IPv6 subnet's first address for a port Nova creates);
  - on a SLAAC or DHCPv6-stateless subnet, only the EUI-64 address of the kept
    MAC with ``port_creation_mode: neutron``, and no explicit address through
    Nova, which gives the port a new MAC.

  The floating IP the import would attach or create is looked up too.
- ``import_workload_dst_check`` also refuses, before the source stops, an
  address of a port that another port of the destination network holds
  (Neutron's ``IpAddressAlreadyAllocated``), and with
  ``port_creation_mode: neutron`` another port with its MAC on the network.
  The unbound port an earlier attempt created is the one exception, since
  the import uses it again.
- ``import_workload_dst_check`` also refuses, before the source stops, a port
  on a network that another project owns where the credential may not put it.
  Such a network must be shared with the credential's project or external: an
  admin sees every project's networks, and a port on another tenant's private
  network would put the server there. The credential's token must also carry
  a role the destination's policy profile counts. Neutron's policy
  (``create_port:fixed_ips:ip_address``, ``create_port:mac_address``,
  ``create_port:port_security_enabled``) lets only those roles, or the
  network's own project, choose a port's address, MAC or port security:
  ``admin`` or ``advsvc`` under the legacy rules (2023.1), ``admin`` or
  ``service`` under the secure-RBAC defaults (from 2023.2), and ``admin``
  alone when the profile is unknown. That refusal advises checking the
  provider, so its series is detected, or declaring its policy profile or
  series: a check is allowed while a plan runs. The profile is the server's
  ``_migration_params.policy_profile``, which Seamless Migrate writes before
  each run; an export without it reads ``legacy``, and a value the check
  does not know counts ``admin`` alone. The import chooses them for every
  port: Nova creates the port with the user's token and its fixed IP, and
  ``port_creation_mode: neutron`` sends the MAC, every address and the
  port-security flag.
- A port recreated through Neutron is created without its addresses on SLAAC
  or DHCPv6-stateless subnets. Neutron 2023.1 allocates such a subnet's EUI-64
  address of the MAC on every port it creates, also when the address is sent,
  and a second allocation of one address fails (``IpAddressAlreadyAllocated``)
  after the source has stopped. With the MAC kept Neutron derives the same
  address, which ``import_workload_dst_check`` makes sure of. An explicit,
  possibly empty, list keeps Neutron from adding an address of any other
  subnet. Using again the port an earlier attempt created no longer counts the
  addresses Neutron added on those subnets.
- An IPv6 subnet's first address is no longer refused for a port Nova creates:
  Nova creates its ports with no owner, and Neutron's ``check_subnet_ip`` takes
  that address for a port without one.
- ``import_workload_dst_check`` refuses a port without exactly one fixed IP
  when the ports are recreated through Nova (``port_creation_mode: nova``).
  Nova creates each port with one address, and the import refused any other
  count only after the source had stopped. A port whose addresses changed
  after validation is now refused while the source still runs.
- ``import_workload_dst_check`` looks up a port's own security groups when the
  ports are recreated through Neutron (``port_creation_mode: neutron``), as
  ``create_or_update`` will. A group the destination lacks, or has several
  of, used to fail the import only after the source had stopped.
- ``import_workload_dst_check`` refuses an external network that is not shared,
  the credential's own included, unless its token has the ``admin`` role. Nova
  attaches such a network to a server, as a requested network or through a
  port, only for admins (2023.1 ``network:attach_external_network``), and
  ``advsvc`` does not count; the import failed after the source had stopped.
- With ``port_creation_mode: neutron``, a re-run uses again an earlier
  attempt's unbound port only when it is in the credential's project. An admin
  credential sees every project's ports, and Nova attaches no port of another
  project to a server (``PortNotUsable``). Such a port with the MAC is now
  refused, by ``import_workload_dst_check`` before the source stops and by
  ``create_or_update`` before Nova is asked for the server. Before, the import
  failed only after the source had stopped.
- ``import_workload_dst_check`` refuses, before the source stops, a port
  exported without ``security_group_refs`` when the ports are recreated
  through Neutron (``port_creation_mode: neutron``). Such an export predates
  that field. ``create_or_update`` refuses the port rather than give it the
  project's default group, and that refusal came only after the source had
  stopped. Export the workload again. A port with an empty list, such as one
  with port security off, is not affected.
- ``import_workload_dst_check`` takes ``network_as_warnings`` (default
  ``false``), and the warm pre-copy role sets it before each pre-copy or sync
  pass. A pass makes no port or floating IP, so their problems are now
  warnings in its log, which say the cutover will refuse them, and only the
  server's own prerequisites (flavor, image, security groups, key pair) fail
  it. Before, such a problem failed a pass that may copy a disk for hours,
  although it could be fixed while the copy ran. The cutover's check still
  refuses it before the source stops.
- ``import_from_hypervisor`` never lets qemu guess a disk's format. It takes
  each disk's format from the instance's ``disk.info``, where Nova records it,
  and passes it to ``qemu-img info -f`` and ``qemu-nbd --format``. Before, the
  format came from ``qemu-img info`` without ``-f``: a raw disk whose first
  block the guest had written as a qcow2 header was exported as qcow2, and
  ``qemu-nbd``, run with sudo, followed the backing file that header named,
  reading a file of the hypervisor into the destination volume. The role stops
  before any export when ``disk.info`` is missing or unreadable, or records no
  single plain format for a disk. It no longer exports the config drive
  (``disk.config``): Nova gives the destination server its own. Disks are
  picked by file name only: an instances path containing ``disk``, any
  character, then ``info`` no longer hides every disk.
- ``import_from_hypervisor`` refuses a disk ``qemu-img info`` sizes at zero
  bytes - an empty or unparsable image -, as it refuses one whose size it
  cannot read: it was recorded with size 0 and the run failed later, at the
  volume create (after os-migrate 33aca993e4).
- ``import_from_hypervisor`` refuses two disks of one run on one hypervisor
  that would share an export port - two workloads with the default base port,
  each disk taking it plus its index. The second stopped the first's export
  through the PID file named by that port, and the first VM's recorded ``nbd``
  URI, which names no export, then served the second VM's disk: the import
  copied it into the first VM's volume without an error. All of a workload's
  ports are judged before its first export - against this run's exports and
  an earlier run's live export of another disk alike -, so a refused workload
  exports nothing, and a later disk refused or failing on its own (a disk
  sized at zero bytes or unreadable, a port another listener holds, an export
  that does not start) stops the workload's exports no record names before
  the run fails; a previous export is stopped only when it serves the same
  disk, so a rerun never stops an earlier run's export of another VM. Give
  each workload on one hypervisor its own ``_migration_params.nbdkit_port``
  (after os-migrate f1d254cb8b, whose run-wide counter this fork does not
  take).
- The cold import (``import_workloads``) records its workload for a rollback,
  in the state file the warm path keeps: each volume its transfer creates, as
  soon as Cinder created it and before its data is copied
  (``import_workload_transfer_volumes`` with the new option
  ``warm_state_dir``), so a transfer that fails or is cut short leaves the
  record of every volume it created, and the server, as soon as Nova accepts
  it (``import_workload_create_instance`` with ``warm_state_dir``). A rollback with
  ``os_migrate_rollback_delete_dest_volumes`` then deletes exactly those
  volumes and keeps any other volume attached to the server. Before, a cold
  rollback found the server by name and left its data volumes behind,
  unrecorded: a cold retry creates new volumes, so they were never used or
  deleted again. A workload imported before keeps the old behaviour.
- ``rollback_workloads.yml`` takes ``os_migrate_rollback_start_source``
  (default ``true``): ``false`` leaves the source server as it is. Seamless
  Migrate uses it before a cold cutover of a migration an earlier warm
  pre-copy left data for, to remove those volumes and the warm state without
  starting a source a retry may keep stopped.
- ``import_workload_rollback`` waits for a destination volume Cinder is
  already deleting, such as the boot volume Nova deletes together with its
  server (``delete_on_termination``), instead of deleting it a second time,
  which Cinder refuses: a cold rollback no longer fails before it starts the
  source.
- ``import_workload_rollback`` takes ``delete_ports`` (default ``true``), and
  ``rollback_workloads.yml`` ``os_migrate_rollback_delete_ports``: ``false``
  deletes no destination port. Seamless Migrate's cleanup after a cancel
  uses it, as it made no port and an unbound one keyed to the VM's source
  port may belong to another migration of the same VM.
- ``import_workload_rollback`` with ``match_by_name`` looks a server up by
  name only when the workload has no state file at all; a state file that
  records no server means Nova never accepted one, so a same-named server
  is another one and is kept.
- A volume transfer that fails before its port forwarding starts (no free
  port on the destination conversion host, an SSH error) reports its own
  error. Before, its teardown read the PID of a forwarding process that did
  not exist, so it ended in ``AttributeError`` and skipped releasing the
  ports it had claimed, which then stayed claimed on the conversion host.
- A rollback with ``os_migrate_rollback_delete_dest_volumes`` empties the
  workload's warm state record instead of removing the file
  (``import_workload_rollback`` returns ``state_cleared`` in place of
  ``state_deleted``). The file is the sign that the workload's migration
  recorded it: a later rollback with ``os_migrate_rollback_match_by_name``
  then never takes a same-named server, such as another workload's, for the
  workload's. Before, a cleanup before a re-run removed the file and the next
  rollback matched any server by its name.
- ``import_workload_rollback`` finds the destination server Nova accepted
  while its answer was lost by the recorded volumes the server holds, when
  the workload's record names no server or one Nova no longer has (an
  operator deleted the recorded server and retried). The single server named
  like the workload that holds one of them, attached through Nova and not to
  the destination conversion host, is the workload's and is deleted. Before,
  it kept running beside the restarted source. A same-named server holding
  none of them is kept, also with ``os_migrate_rollback_match_by_name``, and
  two such servers are an error.
- The volume transfers create each destination volume without waiting, hand
  it to the record (the cold import's ``warm_state_dir``) as soon as Cinder
  accepted it, then wait for it and set its bootable flag. A volume Cinder
  puts in ``error`` is recorded too, and a rollback deletes it with its
  quota. A volume whose record cannot be written is deleted once Cinder
  settled it, before the transfer fails. Before, a failure while the SDK
  waited for the volume lost its id.
- A cold re-run's transfer removes the volume an earlier attempt recorded for
  each device before it creates any volume: the cold path never reuses a
  volume, so an earlier attempt's data volume, left detached when its server
  was deleted, no longer drops out of the record unremoved. A volume only the
  destination conversion host holds (a transfer cut short) is detached from
  it, under the host's attach lock, and deleted. A volume another server
  holds (a server renamed rather than deleted) is that server's and only
  leaves the record. Each deleted volume is waited for until Cinder no longer
  has it, within the transfer's timeout; one Cinder is already deleting, such
  as the boot volume Nova deletes with its server, is not deleted a second
  time, and one that began going while the transfer deleted it - Cinder
  refusing that delete - is waited for the same way. A volume the transfer
  cannot detach or delete otherwise, one that leaves
  ``deleting`` without going, or one still there at the timeout, fails the
  transfer before it creates a volume, with the record unchanged. Before, a
  re-run failed on every retry, with the source stopped, when it sent a
  second delete to such a boot volume, and a stop during the removal could
  leave a volume it had just created unrecorded.
- A volume Cinder no longer has reads as gone with the openstacksdk 4.x the
  collection runs on, whose ``get_volume_by_id`` raises ``NotFoundException``
  for a missing volume instead of returning ``None`` as its docstring says.
  Before, every check for a gone volume raised instead. A cold rollback then
  failed once Nova had deleted the boot volume with its server, before
  starting the source; a warm pass failed on a recorded volume that was
  gone instead of creating a new one; and a cold re-run failed on an
  earlier attempt's boot volume. The unit tests' fake cloud now raises the
  same way.
- The collection artifact leaves out the Seamless Migrate control plane,
  dashboard and deployment around the collection (``seamless/``,
  ``dashboard/``, ``deploy/``, the agent configuration and the product's
  ``RELEASING.md``), and everything the
  checkout's ``.gitignore`` files name, at the depths they name it.
  ``ansible-galaxy collection build`` packs files from disk rather than from
  git, so a tarball built at the repository root (``make build``,
  ``scripts/publish.sh``) could carry local secrets: the cloud credentials
  ``make generate-auth-files`` writes to ``tests/auth_tenant.yml``,
  ``clouds.yml`` files, ``secrets/``, ``.env`` files and the track checkouts
  under ``.worktrees/``. ``galaxy.yml``'s ``build_ignore`` now mirrors the
  ``.gitignore`` patterns, and a unit test derives a sample from every
  pattern. Never publish a tarball built before this change.
- Every detach of a volume from a server ends within the module's
  ``timeout``: the source VM's data volumes, the conversion hosts, the warm
  passes and the rollback. openstacksdk 4.21's ``detach_volume`` with
  ``wait=True`` ignores its ``timeout`` and waits without bound for the
  volume to be ``available``, so a detach that never ended hung the module,
  holding the conversion host's attach lock in a locked section. A detach
  now asks Nova without waiting, then polls the volume until it no longer
  lists that server's attachment and, unless another server still holds
  it, until Cinder shows it ``available``. A volume that goes to ``error``
  raises, and a detach still not done at the timeout fails with ``Timed out
  after N s waiting to detach volume V from server S``.
- A cold export that fails puts back what it took.
  ``import_workload_export_volumes`` fails with its volume map, which records
  each port as soon as it is claimed, so the role's rescue runs
  ``import_workload_src_cleanup``: it stops the transfer's NBD exports and
  frees those ports. Before it fails, the export attaches the data volumes
  it detached, and no server holds, back to the source VM through the API
  alone, as a conversion host still unreachable stops the cleanup, then
  deletes the root copy no server holds, and its snapshot or image, the same
  way; never the source VM's own boot volume. Before,
  the export failed without the map, nothing was put back, and the rollback
  started the source VM without the data volumes the export had detached. The
  source cleanup
  takes such a partial map: it detaches each volume this transfer attached to
  the conversion host - marked before the export asked Nova to attach it, once
  openstacksdk's own checks passed, whether or not its device was recorded or
  the attach's answer was lost; when the attach call fails, the export, still
  holding the attach lock, waits up to two minutes while Cinder shows the volume
  ``reserved`` or ``attaching`` and keeps the mark only if Cinder then lists the
  conversion
  host or the attach is still under way; never a shared multi-attach volume
  another migration's export attached - re-attaches the data volumes, and
  removes the
  root copy, its snapshot or the image only
  when the export made them, never the VM's own boot volume. The export
  creates the root snapshot, the root copy and the image without
  openstacksdk's own wait, which raises with the resource made, records
  each at once, then waits for it within the module's timeout: a snapshot
  or copy that went to ``error``, or an image still saving, was left
  behind, and a copy left so failed the rescue. The cleanup re-attaches the
  data volumes first and tries every step: a root copy Cinder will not
  delete no longer keeps the data volumes off the source VM, and the cleanup
  fails at the end with ``Source cleanup incomplete: ...`` naming each step
  it could not do. The failure's map carries no volume or VM names, which the
  cleanup never reads: Ansible prints the failed result, and Seamless Migrate
  retried a stuck detach of a volume whose name held "timeout". The source
  cleanup puts the volumes back before it frees the transfer's ports, logs a
  release that fails, and takes no port lock for a map that records no port:
  a port lock another migrator holds made it give up before the handback, and
  the rollback started the source VM without its data volumes. It frees them
  only if one ssh check then reaches the conversion host, as a failed transfer
  does: a host that went down during the handback had the release wait another
  15 minutes for its port lock, the source VM stopped meanwhile.
- The warm sync has blocksync check each device it opens. ``blocksync send``
  and ``receive`` take ``--expect-serial ID`` and fail with exit 3, before
  they read or write a byte, when the virtio serial of the device they opened
  names another volume. The warm sync passes the temporary volume's id to the
  sender and the destination volume's id to the receiver. The kernel gives a
  freed ``/dev/vdX`` path to the next disk attached, so a path another volume
  took after the attach was read, or written into. The check reads the opened
  descriptor's own device, so nothing can take the path in between. A device
  without a serial (a regular file, a disk not virtio-blk) is used as given.
- After an attach call that succeeded, the wait for the volume's device path,
  which holds the conversion host's attach lock, fails at once when Cinder
  shows the volume ``available`` again or in ``error`` with no attachment:
  nova-compute rolled the attach back. One still ``reserved`` or
  ``attaching`` gives up after ten minutes, ample for a slow Nova. The wait
  spent the module's whole timeout, 30 minutes by default, while every other
  migration on that host queued behind the lock. An attach rolled back so
  leaves no mark for the source cleanup. The transfer's attach to the
  destination conversion host waits the same way. This wait and the settle
  wait after a failed call measure their minutes, however slowly Cinder
  answers: they counted polls, each a Cinder GET as well as a second, so a
  loaded Cinder stretched the ten minutes to thirty.
- The cold export checks each disk's identity before it serves it, and the
  cold transfer each destination volume's before qemu-img or nbdcopy writes
  it. The check reads the disk's virtio serial, the volume id Nova gives it
  cut to 20 characters, and fails if the serial names another volume, or if a
  virtio-blk disk (``vdX``) no longer has a serial file, having left the
  conversion host; the NBD server, qemu-img or nbdcopy is given the disk's
  by-id link. The kernel gives a freed ``/dev/vdX`` path to the next disk
  attached, so a volume taken off the host could have the export serve
  another VM's disk, or the transfer write over one, without an error. A disk
  with no serial file (not virtio-blk) is used by its path, unchecked. ssh
  failing at the check of the by-id link gives up with ``SSH timeout: ...``,
  which Seamless Migrate retries, as it does ssh failing at the serial read:
  the error quoted no ssh command line, so one blip there failed the
  migration as permanent. A destination disk that fails the check fails the
  transfer by its own message, as the export reports its own, so Seamless
  Migrate fails it as permanent: the transfer let the error escape, and
  Ansible printed its cause, the serial read's ssh command line with its
  ConnectTimeout, which Seamless Migrate retried - two more whole cold copies
  with the source VM stopped. Every command a conversion host runs that fails
  by itself - a positive exit status - now says only its program and exit
  status (``nbdkit on the conversion host exited with status 1``), never ssh's
  command line, so the export's NBD server failing to start stays permanent
  too, and the module's debug log holds the full command; ssh's own failure
  (exit 255), and ssh killed by a signal on the host that runs it (a negative
  status), keep their command line, which Seamless Migrate retries - and every
  check that tells ssh's failure from the command's reads both alike: the disk
  identity check, the check after a copy, the port map's read and
  initialisation (which now gives up as "SSH timeout" as the read does), the
  outage windows, and the cold export's probes for its NBD server (``which
  qemu-nbd``, ``which nbdkit``, nbdkit's file plugin), which read ssh's failure
  as a missing tool: the export picked the other tool on a guess, or failed as
  permanent with "No supported NBD export tool available!". After
  nbdcopy exits, whatever its exit, the
  transfer checks that the path it wrote is still a block device: nbdcopy
  opens its destination again with ``O_CREAT`` when the first open fails, so
  a volume that left the host before that open had its disk copied into a
  regular file nbdcopy created in ``/dev``. Where ``/dev`` had room the
  transfer reported success with the volume never written; on RHEL 9's 4 MiB
  ``/dev`` nbdcopy failed with an error that named nothing and left the file.
  The regular file is removed - udev 252 (RHEL 9) will not make the volume's
  link over one - and the transfer fails, saying whether the file was
  removed, could not be removed (ssh failing at the removal is said as
  such) or could not be checked, and naming nbdcopy's exit when the volume
  left without a file. Ssh failing at the check gives up as ``SSH timeout:
  ...`` after a finished copy or one ssh broke; after nbdcopy failed on its
  own the transfer keeps that failure, permanent, and says the path could
  not be checked. A volume taken away after the export started is not
  caught: nbdkit resolves the path it serves, the disk's by-id link
  included, once, at its start.
- A wait for a conversion host's attach or port lock gives up once ssh to the
  host has failed for 15 minutes without a break, with ``Lock timeout:
  conversion host ADDRESS unreachable over SSH for N s, waiting for LOCK``,
  which Seamless Migrate retries as transient. It tried up to 1800 times, each
  try up to the 10 s connect timeout, about 5.5 hours, while a cold cutover's
  source stayed stopped. The window rides out a conversion host reboot or a
  network blip, and the step then completes. One failed connection, or a lock
  another migration holds, starts the window again. The source cleanup's own
  SSH check rides out the same window, then fails with ``SSH timeout:
  conversion host ADDRESS unreachable over SSH for N s, waiting for the source
  cleanup``: a reboot that starts outside a lock wait, mid-export or
  mid-transfer, left volumes on the conversion host that only the cleanup gives
  back, and a cleanup that failed at once let the rollback start the source VM
  without them. The other modules' checks still fail at once. The export's
  wait for its NBD exports, and the transfer's waits for the forwarded exports
  and an nbdkit socket, give up the same way after the window (``SSH timeout:
  ...``), where they tried ``timeout`` times, about 5.5 hours by default. So does
  the probe for a free port, which read ssh's 255 as a port in use and walked
  every ephemeral port, about 45 hours; it tries the same port again once a
  second while ssh fails, so an ssh that fails at once, a refused connection
  or a dropped route, ends in the same give-up, not in ``No free ports on
  conversion host!``. A failed transfer releases its ports only if one ssh
  check then reaches the conversion host, where a second wait for the port
  lock of a host it cannot reach held the source another 15 minutes and
  replaced its error; a release that fails is logged, never raised over the
  transfer's error; and one that claimed no port, its first wait for the port
  lock having given up, releases none rather than wait that lock again. A
  give-up reads ``Lock timeout`` or ``SSH timeout`` only: the wait that would
  give up with any other prefix, which Seamless Migrate would not retry, fails
  as it starts, and so does setting such a prefix later, or giving one past
  the setter: the give-up checks its prefix again as it is built.
- The warm state file (``workload_warm/{server}.json``) is synced to disk, its
  directory after the rename too, so the rename outlives a crash: a rollback
  reads there which destination volumes and server to delete. A filesystem
  that cannot sync a directory still gets the file.
- The roles' loops over workloads (``import_workloads``,
  ``import_workloads_warm``, ``export_workloads``, ``import_from_hypervisor``)
  label each item with its id only. Ansible printed the whole workload, or
  its name, on each include and result line, and Seamless Migrate classifies
  a failure as transient by the playbook output: a workload whose name or
  boot image properties (Nova's ``os_shutdown_timeout``) held "timeout" made
  a failure meant to be permanent, such as a stuck detach, be retried. The
  lines now read ``(item=<id>)``.
- A read of the conversion host's port map that fails under the port lock
  ends the transfer with its own error: ssh's failure as ``SSH timeout: ...``,
  the give-up Seamless Migrate retries, any other as ``Unable to read the port
  map``. It ended in a Python ``UnboundLocalError`` before.
- ``import_from_hypervisor`` checks the export port with ``ss`` (iproute2)
  instead of ``netstat``, which RHEL 9 compute nodes do not install by
  default: there every export timed out "waiting for port".
- ``os_migrate_nbdkit_timeout`` and ``os_migrate_nbdkit_ip_allow`` are gone
  from ``import_from_hypervisor``: nothing read them, so ``ip_allow`` promised
  a restriction the export never had. ``os_migrate_nbdkit_bind_address`` is
  the control over who can reach an export.
- ``rollback_workloads.yml`` with the role's catch-all workload filter
  (``regex: .*``, every workload of the data dir) is refused unless
  ``os_migrate_rollback_all: true``; an exact filter rolls back one workload.
- ``import_from_hypervisor`` sizes a destination volume from qemu-img's exact
  byte count, rounded up to GiB; it read the GiB figure with a regex and fell
  back to 0, which Cinder refuses.
- ``update_workload_nbdkit_uris`` takes typed ``nbdkit_disks`` suboptions, so
  ``port`` and ``size`` stay integers on ansible-core before 2.19 (where
  ``"{{ x | int }}"`` renders to a string).
- A warm pre-copy pass records what the cutover will refuse
  (``import_workload_dst_check``'s ``cutover_refusals``) beside the workload's
  warm state as ``<server id>.refusals.json`` (mode 0600), replaced on every
  pass and empty once the problems are fixed.
- ``conversion_host_content`` sets up a conversion host by its OS: RHEL
  with its subscription tasks; CentOS Stream 9 and 10, Rocky Linux 9 and
  AlmaLinux 9 with EPEL (before, only an ``ansible_distribution`` of CentOS
  ran these tasks, and a Rocky or AlmaLinux host installed nothing); Ubuntu
  24.04 LTS or later with apt and fresh package lists (``qemu-utils``,
  ``nbdkit``, ``libnbd-bin``, ``libguestfs-tools``). The defaults' variable
  ``os_migrate_conversion_host_content_tasks`` names the task file. Any
  other OS fails the role with a message naming it, where it used to install
  nothing and the transfer then failed for want of nbdkit. An Ubuntu cloud
  image logs in as ``ubuntu``, not ``cloud-user``.
- Each conversion host logs in as its own user:
  ``os_migrate_src_conversion_host_ssh_user`` and
  ``os_migrate_dst_conversion_host_ssh_user`` (both default to
  ``os_migrate_conversion_host_ssh_user``) reach the source and the
  destination host - the deployed hosts' inventory, the export, the source
  cleanup, the warm snapshot and rollback on one side, the transfer, the
  failure cleanup and the warm sync on the other. The transfer modules and
  ``import_workload_warm_sync`` take ``src_ssh_user`` (default ``ssh_user``)
  for the destination host's hop to the source host, so a RHEL source host
  (``cloud-user``) works with an Ubuntu destination host (``ubuntu``).
- Every stop and start of a source server waits first until Nova runs no stop
  or start of it: the warm cutover's stop, the cold import's stop
  (``os_migrate_workload_stop_before_migration``) and the rollback's start.
  Nova keeps a server ``ACTIVE``, with the task state ``powering-off``, until
  the guest is down - and ``SHUTOFF``, with ``powering-on``, until it runs -
  and refuses a stop or a start meanwhile, while ``server_action`` decides by
  the status alone. So a rollback after a stop that was cut off (a timeout, a
  503 during its wait) started nothing and the source ended ``SHUTOFF``, a
  re-run's stop was refused with 409, and a rollback retried while its first
  start still ran was refused with 409. The wait reads the server every
  ``os_migrate_source_stop_poll_s`` seconds (default 5), at most
  ``os_migrate_timeout``, and once more at the latest after
  ``os_migrate_timeout`` when the poll interval is longer: a stop or start
  that still runs then fails the play, where a wait of no retry used to start
  nothing and report success. Each role names it ``Wait until no stop or start
  of the source server runs``.
- A volume made from a server snapshot - the warm ``boot_disk_copy`` pass and
  the cold export of an image-booted server - is as large as Cinder needs for
  the image: the image file rounded up to whole GiB, its virtual disk (a qcow2
  snapshot holds a larger disk than its file) and its ``min_disk``, at least
  1 GiB. A file of 2.5 GiB with ``min_disk`` 0 (a flavor with a 0 GiB root
  disk) asked for 2 GiB, and Cinder refused it on every pass. Where Glance
  records no virtual size (before Victoria), a ``qcow2`` snapshot's is read
  from the file's own header, the first bytes of a streamed download.
- A warm pass whose record of a new destination volume cannot be written (a
  full disk) deletes that volume, once Cinder settled it, before it fails, as
  the cold transfer does. Before, no record named the volume, so no rollback
  ever deleted it and the guest's data stayed in the tenant. A volume an
  earlier pass extended to the source's grown size but could not record is
  recorded at the size Cinder reports, rather than extended again to the size
  it has, which Cinder refused on every later pass.
- A warm pass first detaches from the destination conversion host the
  recorded destination volumes a pass interrupted earlier left attached, then
  extends one whose source volume grew. Before, the extend ran first: where
  Cinder refuses to extend an ``in-use`` volume (its microversion or backend do
  not allow it), every later pass failed the same way until an operator
  detached the volume by hand; where it extends one, the pass waited until its
  timeout for the volume to read ``available``, which an attached volume never
  does.
- A warm cutover's re-run finishes the destination server its warm state
  records through ``import_workload_create_instance``'s new ``finish_only``
  option, with which the module never creates a server: a recorded server
  that vanished after the role looked it up fails the re-run, which names the
  rollback. Before, the module fell through to a create with an empty block
  device mapping - a server without the synchronised volumes, an image-booted
  VM booting from its image - and recorded it as the destination. Without
  ``finish_only`` (the first create, the cold import) a recorded server that
  is gone is still replaced by the one the call creates.
- A cold import whose transfer failed cleans the destination volumes the
  transfer created: ``import_workload_dst_failure_cleanup`` takes the
  workload's record (new ``warm_state_dir``; ``volume_map`` now optional) when
  the transfer returned no map, and the role's rescue runs it whenever the
  transfer ran. Before, the rescue skipped it when the transfer itself failed,
  and the volumes stayed attached to the destination conversion host. Its SSH
  check at the start no longer fails it: a conversion host it cannot reach
  keeps the volumes it holds for the rollback, and those no server holds are
  deleted through the API. The cleanup is best effort and never fails: a
  detach or a deletion that fails leaves that volume, logged and named in the
  result (``volumes_left``), and the cleanup goes on with the next one - but a
  wait that gives up ends its phase, as each later volume would wait it out
  again: a lock wait that gives up (the conversion host lost, or the lock
  another conversion holds throughout, now ``LockUnavailable``) or a detach
  Nova does not end in time (``DetachStuck``) ends the detaches, and a
  deletion Cinder does not finish in time ends the deletions - no name of
  the collection reads as a timeout, as ansible-core before 2.19 prints an
  escaped error's frames, which Seamless Migrate would read as transient
  (the predicate is ``gave_up_waiting``); one that cannot
  start (its conversion host gone, a record not the workload's) says so in its
  result. The rescue runs it before the source cleanup, so a source cleanup
  that fails no longer keeps it from running, and a failed transfer is
  reported and classified by its own failure, not the cleanup's.
- ``import_workload_create_instance`` returns ``floating_ips``: what became of
  each floating IP of the server - its source address, its fixed IP, the
  outcome (``kept`` already on the port, ``attached`` a detached one of the
  address, ``created`` a new one, ``skipped`` under ``floating_ip_mode: skip``)
  and the address the destination's floating IP has, so an ``auto`` import
  tells whether the address was kept or a new one taken. A re-run that
  finishes a recorded server returns it too.
- The ``json_query`` filter's jmespath requirement is 1.1.0 or later
  (``requirements.txt`` and the execution environment's
  ``aee/requirements.txt``).
- openstacksdk comes from PyPI again, 4.22.0 or later (``requirements.txt``
  and ``aee/requirements.txt``): 4.21.0 was the first upstream release with
  the re-entrant alias fix (bug 2046838) that the os-migrate fork's 4.5.1 tag
  carried, so no requirement installs from a git URL any more (Security.md
  SEC-09). openstacksdk 4.21.0 needs Python 3.11 or later.
- python-openstackclient is 10.5.0 or later and PyYAML 6.0.3 or later
  (``requirements.txt``); the execution environment pins PyYAML 6.0.3
  (``aee/requirements.txt``).
- ``deploy_conversion_hosts.yml`` takes ``os_migrate_src_conversion_keypair_state``
  and ``os_migrate_dst_conversion_keypair_state`` (default ``present``), which
  the ``conversion_host`` role's keypair task takes as
  ``os_migrate_conversion_keypair_state``: ``replace`` replaces a keypair of
  the name that holds another public key, where ``present`` fails with "Key
  name os_migrate_conv present but key hash not the same as offered".
- New ``rekey_conversion_hosts.yml``: for each side named by
  ``os_migrate_src_conversion_rekey_private_path`` or
  ``os_migrate_dst_conversion_rekey_private_path`` (the private key that
  side's conversion host accepts today), it finds the host by name as the
  deploy does, logs in with that key and appends the public key of
  ``os_migrate_conversion_keypair_private_path`` to its SSH user's
  ``authorized_keys``, keeping the old line; a host that is gone is skipped.
  Seamless Migrate runs it right before ``deploy_conversion_hosts.yml``, with
  ``replace`` for those sides, so a conversion host an earlier plan's key
  deployed takes the installation's one conversion key without being
  recreated (Seamless Migrate SDD 7.2, issue #112).
- ``conv_host_inventory.yml`` gives a conversion host
  ``os_migrate_conversion_host_inventory_private_path`` as its key when set,
  else ``os_migrate_conversion_keypair_private_path``: extra vars outrank an
  include's vars, so a playbook that logs in with another key than the extra
  var names it under this name.
- Pinned conversion host keys (Seamless Migrate SDD 6.4-6.6, plan task ST3):
  every module that reaches a conversion host over SSH takes
  ``ssh_known_hosts``, a known_hosts file that pins the hosts' keys under
  their inventory names, ``os_migrate_conv_src`` and ``os_migrate_conv_dst``;
  the roles pass ``os_migrate_conversion_host_known_hosts`` as it. With it,
  ssh and scp check the host's key with ``StrictHostKeyChecking=yes`` against
  that file alone (``HostKeyAlias``, the pinned keys' ``HostKeyAlgorithms``,
  an RSA key's as ``rsa-sha2-512,rsa-sha2-256``), and ``conv_host_inventory.yml``
  gives Ansible the same options in ``ansible_ssh_common_args`` with
  ``ansible_ssh_host_key_checking: true``, without the extra arguments'
  ``StrictHostKeyChecking=no``. A refused key - or a link the source host
  refuses - fails the module at once with "host key refused: ..." or "link
  refused by the source conversion host (...): ...", never as an outage waited
  out for 15 minutes. Unset or empty, everything is as before.
- The injected host key (Seamless Migrate SDD 6.5, plan task ST4): with
  ``os_migrate_conversion_host_key_private_path`` - each side's
  ``os_migrate_src_conversion_host_key_private_path`` and
  ``os_migrate_dst_conversion_host_key_private_path`` in
  ``deploy_conversion_hosts.yml`` -, the private half of an ed25519 key pair,
  the ``conversion_host`` role creates its conversion host with cloud-init's
  ``ssh_keys`` (``ed25519_private``, ``ed25519_public``) and
  ``ssh_deletekeys: true`` as the server's ``userdata``. The role looks the
  host up first: a server it finds gets no user data, nor does any without the
  variable, as before. The lookup and the server task run with ``no_log``. After
  each server task the role writes ``conversion/hosts.json`` in the data
  directory: the servers it created and those it found, each with its side's
  inventory name and its Nova server id, and no key material.
  ``os_conversion_host_info`` names a conversion host without an address by
  its name and id alone, never by the server's whole record, which holds that
  user data.
- A run's own conversion host link (Seamless Migrate SDD 6.2, 6.4-6.6, 26.6,
  plan task ST6): with ``os_migrate_conversion_link_per_run``, each cold
  import, warm pre-copy and warm cutover makes its own link from the
  destination conversion host to the source conversion host with the new
  ``conversion_host_link`` module and removes it when it ends, also after a
  failure. Its ed25519 key is made on the destination host and never leaves
  it; the source user's ``authorized_keys`` holds it under ``restrict``, a
  forced command that runs blocksync's new ``gate``, the address the source
  host saw for the destination host's probe as ``from=``, an ``expiry-time``
  (``os_migrate_conversion_link_expiry_s``, 7 days by default) and, for a cold
  run, ``permitopen="127.0.0.1:<port>"`` for its exports alone. The gate
  answers the probe and runs the warm sync's ``send`` of the run's temporary
  volumes without a shell; it refuses anything else. The cutovers set the
  link up and probe it before they stop the source. A new link first removes
  the workload's earlier entries, every expired one and the static link of
  ``deploy_conversion_hosts.yml`` (the ``CONVERSION LINK KEY`` block, and the
  destination's ``~/.ssh/id_rsa`` when it holds the plan's link key). The
  cold forward names ``127.0.0.1``; ``import_workload_transfer_volumes`` and
  ``import_workload_warm_sync`` take the ``link``, and given
  ``ssh_known_hosts`` check the source host's key against the link's pin on
  the destination host; a key the source host presents there that the pin
  does not hold fails the cold forward and the warm sync at once with the
  ``host key refused`` message of the probe (SDD 26.5), never a wait to the
  timeout with the source stopped. ``conversion_host_content`` then sets sshd's
  ``AllowTcpForwarding`` (``local`` on the source host, ``no`` on the
  destination host) and ``PermitTunnel no``. Without the variable, every role
  and module behaves as before.
- The warm sync's copies of blocksync (Seamless Migrate SDD 6.4, R-02): each
  goes into a private directory ``mktemp -d`` makes,
  ``/tmp/seamless-blocksync-<transfer uuid>.XXXXXXXXXX/blocksync.py``, and its
  SHA-256 is checked before ``sudo python3`` runs it, on both hosts; the
  cleanup removes the directories and the single file earlier versions left.
- blocksync protocol v2 and the extent check (Seamless Migrate SDD 6.2, 28.5,
  plan task CE2): ``send --extents FILE --extents-mode read|check`` takes the
  JSON ``[offset, length]`` pairs that changed since the base pass and lists
  each chunk they touch. ``read`` speaks protocol v2: the HELLO lists those
  chunks, both sides read and digest them alone, every frame must be for a
  listed chunk, and the end frame's manifest covers each listed chunk's index
  and digest; ``bytes_scanned`` counts the listed chunks, and
  ``--assume-zero`` is refused with it. ``check`` stays protocol v1 and scans
  in full, and the summary adds ``extent_chunks`` and ``missed_chunks``, the
  changed chunks the extents did not list. The receiver accepts versions 1
  and 2. A malformed, negative, empty or out-of-range extent exits 2.
- A conversion host's floating IP without an address (Seamless Migrate SDD
  6.5, 7.2): the ``conversion_host`` role's ``create_fip.yml`` passes
  ``os_migrate_conversion_floating_ip_reuse`` (default ``true``) as the
  ``floating_ip`` module's ``reuse``, and ``deploy_conversion_hosts.yml``
  takes each side's ``os_migrate_src_conversion_floating_ip_reuse`` and
  ``os_migrate_dst_conversion_floating_ip_reuse`` (default ``true``).
  ``true`` keeps upstream's behaviour: a host without a floating IP takes one
  its project holds detached when there is one. ``false`` creates a new
  floating IP, never one the project holds detached, such as a tenant's own
  or an address reserved for a later migration; Seamless Migrate sets it for
  a conversion host it deploys in a plan's project. A host that holds a
  floating IP keeps it, and ``os_migrate_conversion_floating_ip_address`` is
  attached as before.
- Flavors at compute microversion 2.102 (Seamless Migrate SDD 10.1, 21.7):
  Nova 2.102 removes ``rxtx_factor`` from flavor responses and refuses it in a
  create request (400), and openstacksdk 4.25 negotiates 2.102. The ``flavor``
  module now leaves ``rxtx_factor`` out of the create request when the
  negotiated compute microversion is 2.102 or later, and warns when the
  exported flavor carried a value other than the default ``1.0``, which the
  destination cannot keep; an update no longer compares ``rxtx_factor`` when
  the destination does not report it. Below 2.102 the module behaves as
  before.
- openstacksdk 4.26 (Seamless Migrate SDD 21.7): ``requirements.txt`` and
  ``aee/requirements.txt`` accept ``>=4.22.0,!=4.23.0,<4.27.0``. openstacksdk
  4.26 sends flavor calls at compute microversion 2.61 at most (4.25: 2.102),
  so with it the ``flavor`` module keeps ``rxtx_factor`` as below 2.102.
- Conversion hosts without a static link (Seamless Migrate SDD 7.2, 26.6):
  ``deploy_conversion_hosts.yml``'s first play now adds both conversion hosts
  to the inventory (``conv_hosts_inventory.yml``) and waits for their sshd
  whatever ``os_migrate_link_conversion_hosts`` says; the ``conversion_host``
  role's ``link_prepare.yml`` keeps only the static link's key. With the link
  off, as a Seamless Migrate pre-staging deploys the hosts, every later play
  matched no host: ``conversion_host_content`` never installed qemu-utils,
  nbdkit or libnbd-bin nor set sshd for the run's own link, and the first
  cutover failed as "Failed to import". With the link on, nothing changes.
- A cold export cut off mid-transfer is given back (Seamless Migrate SDD 6.6, 7.2, lab finding #31):
  ``import_workload_export_volumes`` and ``import_workload_src_cleanup`` take ``exports_file``, an
  owner-only record beside the workload's state file of what the export took from the source - the
  transfer, the source server, the conversion host and the volume map without names - written as each
  step happens and removed once the source cleanup gave everything back. The new
  ``playbooks/cleanup_source_exports.yml`` gives back what each record names: the NBD exports stopped,
  the volumes detached from the conversion host and attached back to the source VM, the root copy and its
  snapshot removed. Before, a control plane killed mid-copy left the exports running and the data volume
  on the conversion host, and a rollback started the source VM without its data disk.
- The conversion host link stops the processes that name a link directory before it removes it
  (Seamless Migrate SDD 26.6, lab finding #32): the cold transfer's forward (``ssh -N -T -L`` with the
  link's key and pin) and a warm sync's ssh, which a control plane killed mid-run left running on the
  destination conversion host, re-parented to init, their keepalives holding the session on the source
  host open. ``state: absent`` and the removal of a workload's earlier and expired runs do it on both
  hosts.
- A cold copy removes its sparsify overlay once the volume was copied from it (Seamless Migrate SDD 6.6,
  lab finding #33): ``/tmp/<device>-<transfer id>.qcow2`` on the destination conversion host, root's, which
  holds what virt-sparsify wrote of the guest's file systems. Before, only a failed sparsify removed it, and
  every completed copy left one. A removal that fails is a warning naming it, as the volume is copied by then.
