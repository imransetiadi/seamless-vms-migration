import type { Finding, Strategy } from './types';

/**
 * The API's finding catalog (planning/preflight.py CATALOG, SDD §9.3): each code's severity, the strategies it concerns and
 * its default remediation. A finding may give its own remediation or severity, as the API's finding() allows. The offline
 * mock's pre-flight reads it; seamless/tests/fixtures/finding_catalog.json holds it and the API's to one copy.
 */
/** The GPU rows of §9.3 (SDD §22.5): what the advisor's evidence leaves out, as nothing about GPUs reaches Jev in 0.3.0
 * (§14.4, §22.12) - the API's GPU_CODES. */
export const GPU_CODES: ReadonlySet<string> = new Set([
  'VM_VGPU',
  'VM_PCI_PASSTHROUGH',
  'MAP_GPU_FLAVOR',
  'MAP_GPU_DOWNSIZED',
  'DST_GPU_CAPACITY_INSUFFICIENT',
  'DST_GPU_CAPACITY_UNKNOWN',
  'GUEST_GPU_DRIVER',
  'GUEST_GPU_LICENSE',
]);

/** The network findings §16 names - §9.3's rows of plan tasks N2, N6, N7 and N9, and §23.7's pool split -: a findings
 * list shows the network cut-over's Technology Preview badge beside each (SDD §16, §23.9). */
export const NETWORK_CODES: ReadonlySet<string> = new Set([
  'SRC_VM_HEAT_STACK',
  'SRC_VM_AUTOSCALED',
  'SRC_VM_HEAT_UNKNOWN',
  'SRC_VM_LB_MEMBER',
  'SRC_VM_LB_UNKNOWN',
  'SRC_PORT_ADDRESS_PAIRS',
  'MAP_FIP_ADDRESS_CHANGE',
  'DST_DNS_INTEGRATION_MISSING',
  'NET_PREFIX_SPLIT',
  'NET_LB_POOL_SPLIT',
  'DST_FIP_ADDRESS_UNAVAILABLE',
  'NET_DNS_TTL_LONG',
  'MAP_LB_POOL_INCOMPATIBLE',
]);

/** The findings of changed-extent tracking (SDD §28.9): each carries the Technology Preview badge (SDD §16, plan task CE10). */
export const EXTENT_CODES: ReadonlySet<string> = new Set(['CEPH_ACCESS_MISSING', 'EXTENT_TRACKING_PARTIAL', 'EXTENT_TRACKING_MISSED']);

/** The credential findings (SDD §9.3, §27.7): each is about one project credential the plan uses, which its message names with
 * its provider - so a plan's findings list groups them by message, one entry per project (SDD §16, plan task TC6). */
export const CREDENTIAL_CODES: ReadonlySet<string> = new Set(['PROJECT_CREDENTIAL_EXPIRING', 'PROJECT_CREDENTIAL_UNRESTRICTED', 'PROJECT_CREDENTIAL_ROLE_MISSING']);

export const FINDING_CATALOG: Readonly<Record<string, { severity: Finding['severity']; strategies: Strategy[]; remediation: string }>> = {
  SRC_VM_ERROR_STATE: {
    severity: 'blocker',
    strategies: [],
    remediation: 'Repair or reset the source VM (running or stopped), then re-validate.',
  },
  SRC_VM_TRANSITIONAL_STATE: {
    severity: 'blocker',
    strategies: [],
    remediation: 'Wait until the Nova task finishes and the VM is ACTIVE or SHUTOFF, then re-validate.',
  },
  SRC_VM_VOLUME_DETACHED: {
    severity: 'blocker',
    strategies: [],
    remediation: "Attach the volume(s) to the source VM again, then re-validate: an earlier cutover attempt's export may have left them detached, and the migration never drops a disk the VM had at a cutover attempt. To migrate the VM without one, cancel the migration and plan the VM anew.",
  },
  SRC_VM_DUPLICATE_NAME: {
    severity: 'blocker',
    strategies: [],
    remediation: 'Rename one of the VMs (os-migrate selects workloads by name) or migrate them in separate plans.',
  },
  SRC_VM_NAME_UNUSABLE: {
    severity: 'blocker',
    strategies: [],
    remediation: "Rename the VM in vCenter so that its name holds a Latin letter or a digit, then re-validate: the migration kit names the VM's server, ports and volumes after it.",
  },
  SRC_VM_MULTIATTACH: {
    severity: 'warning',
    strategies: ['warm', 'storage_handover'],
    remediation: 'Detach the shared volume before cutover or migrate the VM cold.',
  },
  SRC_VM_EPHEMERAL_ROOT: {
    severity: 'info',
    strategies: ['warm'],
    remediation: 'The image-booted root disk is pre-copied through server snapshots (boot_disk_copy), which makes passes slower.',
  },
  // the source's Heat stacks and Octavia pools (SDD §9.3, §10, plan task N2)
  SRC_VM_HEAT_STACK: {
    severity: 'warning',
    strategies: [],
    remediation: 'Seamless moves the server, not its stack: run no stack update at the source until the VM is finalized - an update may recreate the server - and follow the runbook for Heat stacks for the stack\'s other resources.',
  },
  SRC_VM_AUTOSCALED: {
    severity: 'blocker',
    strategies: [],
    remediation: 'Suspend the group\'s scaling at the source - its scaling policies\' alarms - as the runbook for Heat stacks says, then acknowledge the finding for the VM in the plan (acknowledged_findings) and re-validate.',
  },
  SRC_VM_HEAT_UNKNOWN: {
    severity: 'warning',
    strategies: [],
    remediation: 'Give the source credential a role Heat\'s policy lets list the project\'s stacks and their resources, or check with the runbook for Heat stacks whether the VM belongs to a stack or an autoscaling group: an autoscaling group may replace the server once the cutover stops it.',
  },
  SRC_VM_LB_MEMBER: {
    severity: 'warning',
    strategies: [],
    remediation: 'Move the membership as the runbook for Octavia load balancers says: drain the source member before the cutover, and add the migrated server to a pool at the destination once it is verified.',
  },
  MAP_LB_POOL_INCOMPATIBLE: {
    severity: 'warning',
    strategies: [],
    remediation: 'Map the source pool to a pool of a load balancer whose provider serves what the pool uses - an amphora one for HTTP, TLS termination or session persistence -, or accept that the clients reach the VM through an L4 pool after the cutover.',
  },
  SRC_VM_LB_UNKNOWN: {
    severity: 'warning',
    strategies: [],
    remediation: 'Give the source credential a role Octavia\'s policy lets list the project\'s pools and their members, or check the VM\'s memberships yourself with the runbook for Octavia load balancers.',
  },
  SRC_PORT_ADDRESS_PAIRS: {
    severity: 'warning',
    strategies: [],
    remediation: 'Add the address pairs to the migrated server\'s ports at the destination once it is created (openstack port set --allowed-address), and check that the peers sharing an address - a keepalived pair\'s other member - reach it there.',
  },
  MAP_NETWORK_MISSING: {
    severity: 'blocker',
    strategies: [],
    remediation: 'Add a network mapping or create a same-named network on the destination.',
  },
  MAP_NETWORK_PRESTAGED: {
    severity: 'info',
    strategies: [],
    remediation: 'Nothing to do: pre-staging creates the network on the destination with the same name. Add a network mapping to use an existing destination network instead.',
  },
  MAP_FLAVOR_PRESTAGED: {
    severity: 'info',
    strategies: [],
    remediation: 'Nothing to do: pre-staging creates the flavor on the destination with the same name, size and extra specs. Add a flavor mapping to use an existing destination flavor instead.',
  },
  DST_KEYPAIR_MISSING: {
    severity: 'blocker',
    strategies: [],
    remediation: "Create the keypair (its public key) for the destination's migration user, or pre-stage keypairs when the source migration user owns it.",
  },
  MAP_KEYPAIR_PRESTAGED: {
    severity: 'info',
    strategies: [],
    remediation: "Nothing to do: pre-staging imports the keypair (name and public key) for the destination's migration user.",
  },
  DST_KEYPAIR_KEY_MISMATCH: {
    severity: 'blocker',
    strategies: [],
    remediation: "Give the destination's migration user the source's key under that name: delete its keypair of that name and pre-stage keypairs, or create it again with the source's public key. A user of its own for each project credential keeps two tenants' keypairs of one name apart (Operations.md).",
  },
  MAP_FLAVOR_MISSING: {
    severity: 'blocker',
    strategies: [],
    remediation: 'Add a flavor mapping or create a destination flavor with enough vCPUs, RAM and root disk.',
  },
  MAP_FLAVOR_AUTO: {
    severity: 'info',
    strategies: [],
    remediation: 'Add an explicit flavor mapping to override the automatically matched flavor.',
  },
  MAP_VOLUME_TYPE_MISSING: {
    severity: 'warning',
    strategies: [],
    remediation: 'Add a volume type mapping; otherwise the destination default volume type is used.',
  },
  DST_QUOTA_INSUFFICIENT: {
    severity: 'blocker',
    strategies: [],
    remediation: 'Raise the destination project quotas or split the plan.',
  },
  SRC_QUOTA_INSUFFICIENT: {
    severity: 'warning',
    strategies: ['cold', 'warm'],
    remediation: "Raise the volume, snapshot and gigabyte quotas of the source credential's project (openstack quota set --volumes, --snapshots, --gigabytes), or migrate fewer VMs at a time: each pass snapshots the VM's volumes there and creates a temporary volume of each.",
  },
  DST_PROJECT_MISSING: {
    severity: 'blocker',
    strategies: [],
    remediation: "Map the VM's project to a project the destination lists (plan.mappings.projects): for a plan with a destination project, to the project its destination_project names, where its VMs land - or name in destination_project the project the VMs go to.",
  },
  PROJECT_CREDENTIAL_EXPIRING: {
    severity: 'warning',
    strategies: [],
    remediation: "Have an admin write a new application credential for the project before this one expires - one that outlives the plan's cutover window, or never expires - (PUT /providers/{id}/projects/{project_id}/credentials), then check the provider: a step that runs after the expiry fails, a rollback included.",
  },
  PROJECT_CREDENTIAL_UNRESTRICTED: {
    severity: 'warning',
    strategies: [],
    remediation: 'Have an admin write a restricted application credential for the project in its place - Keystone creates one restricted unless asked otherwise - and delete the unrestricted one in Keystone: a restricted credential creates no application credential and no trust, so a stolen run directory gives no lasting access.',
  },
  PROJECT_CREDENTIAL_ROLE_MISSING: {
    severity: 'blocker',
    strategies: [],
    remediation: "Give the credential's user the role on the project in Keystone - member for the plan's steps, load-balancer_member for a plan that maps Octavia pools -, create a new application credential, which holds the roles its user has when it is created, and write it for the project; then check the provider and validate the plan again.",
  },
  NET_MTU_SHRINK: {
    severity: 'warning',
    strategies: [],
    remediation: 'Lower the guest MTU or map to a destination network with a larger MTU (ML2/OVN Geneve networks typically use 1442).',
  },
  NET_SRIOV_PORT: {
    severity: 'warning',
    strategies: [],
    remediation: 'SR-IOV/macvtap ports need an equivalent physnet on the destination; map the network accordingly.',
  },
  NET_PORT_IPS: {
    severity: 'warning',
    strategies: [],
    remediation: 'Turn on "Keep MAC addresses and every fixed IP" in the plan (port_creation_mode "neutron"), give each such port exactly one fixed IP before the cutover, or migrate the VM by storage handover when its ports have at most one address each.',
  },
  NET_PREFIX_SPLIT: {
    severity: 'warning',
    strategies: [],
    remediation: 'Put the VMs of each announced network into one wave, or have the network\'s prefix routed by hand while its waves are cut over.',
  },
  NET_LB_POOL_SPLIT: {
    severity: 'warning',
    strategies: [],
    remediation: "Put each pool's members into one wave: give them one app tag and plan the waves again, as VMs that share an app tag stay together. Or accept that between its waves the pool serves from both clouds: its members already cut over are drained from the source pool and join the destination pool once verified - by the member helper for a pool the plan maps, else as the runbook for Octavia load balancers says.",
  },
  MAP_NETWORK_AMBIGUOUS: {
    severity: 'blocker',
    strategies: [],
    remediation: "Send the NIC to a name one destination network carries: one of the credential's project, or the only one of that name - map its network to such a name, or rename one of the networks.",
  },
  NET_ADDRESS_REFUSED: {
    severity: 'blocker',
    strategies: [],
    remediation: 'Give the NIC an address its destination network takes: map its network to one whose subnets hold it, or set the address in a NIC override; for a SLAAC address keep the MAC (port_creation_mode "neutron").',
  },
  NET_PORT_NOT_PERMITTED: {
    severity: 'blocker',
    strategies: [],
    remediation: "Send the NIC to a network of the credential's project: map its network to one, or set a NIC override on the VM's migration page. Another project's shared network takes it once the destination credential has the role its policy profile counts: service under secure-RBAC, advsvc under the legacy rules. An external network that is not shared needs the admin role: Nova attaches it for no other.",
  },
  MAP_NIC_OVERRIDE_INVALID: {
    severity: 'blocker',
    strategies: [],
    remediation: "Fix the VM's network overrides on its migration page: an existing destination network, addresses inside its subnets, each given once in the plan. VMware VMs take none.",
  },
  MAP_NIC_OVERRIDE: {
    severity: 'info',
    strategies: [],
    remediation: 'Nothing to do: each NIC goes where its override says.',
  },
  MAP_FIP_ADDRESS_CHANGE: {
    severity: 'warning',
    strategies: ['cold', 'warm'],
    remediation: 'To keep an address, have the destination credential\'s project hold a floating IP of that address, with no port, before the cutover (an admin can create one with a given address on the external network); else update the clients, allowlists and DNS records of the old address after it.',
  },
  DST_FIP_ADDRESS_UNAVAILABLE: {
    severity: 'blocker',
    strategies: [],
    remediation: 'Keep only addresses the destination can hold: an address of a subnet of its external network, free there or held detached by the destination credential\'s project, a token with a role that may choose a floating IP\'s address, and the quota for them - or let the plan take new addresses (network_cutover.floating_ips "auto").',
  },
  NET_DNS_TTL_LONG: {
    severity: 'warning',
    strategies: [],
    remediation: 'Lower the record\'s TTL below the plan\'s downtime SLO well before the window - a pre_stop hook may do it - or accept that clients keep the old address until the TTL runs out.',
  },
  VM_PCI_PASSTHROUGH: {
    severity: 'blocker',
    strategies: [],
    remediation: 'Map the VM\'s passthrough device in its plan to a GPU flavor of the destination: a GPU mapping of its PCI ids (VMware) or a flavor mapping (OpenStack). A device without ids cannot be mapped.',
  },
  VM_VGPU: {
    severity: 'blocker',
    strategies: [],
    remediation: 'Map the VM\'s vGPU in its plan to a GPU flavor of the destination: a GPU mapping of its profile (VMware) or a flavor mapping (OpenStack).',
  },
  MAP_GPU_FLAVOR: {
    severity: 'info',
    strategies: [],
    remediation: 'Check the GPU flavor\'s size and GPU before the cutover: GPU migration is a Technology Preview.',
  },
  MAP_GPU_DOWNSIZED: {
    severity: 'warning',
    strategies: [],
    remediation: 'Map the VM to a GPU flavor of the destination that gives at least the GPU it has, or confirm that its workload fits the smaller one.',
  },
  DST_GPU_CAPACITY_INSUFFICIENT: {
    severity: 'blocker',
    strategies: [],
    remediation: 'Free GPU capacity in the destination, or move some of the plan\'s GPU VMs to a later plan or to another GPU flavor\'s pool, then re-validate.',
  },
  DST_GPU_CAPACITY_UNKNOWN: {
    severity: 'warning',
    strategies: [],
    remediation: 'Give the destination credential a role Placement lets read its allocation candidates (admin by default), or check the destination\'s GPU capacity yourself; a PCI alias\'s devices are configured in nova.conf.',
  },
  GUEST_GPU_DRIVER: {
    severity: 'warning',
    strategies: [],
    remediation: 'Install the NVIDIA driver the destination needs in the guest - a vGPU guest driver its vGPU manager supports, or the data center driver for a passed-through GPU - and test it after the cutover.',
  },
  GUEST_GPU_LICENSE: {
    severity: 'info',
    strategies: [],
    remediation: 'Make the NVIDIA License System (a CLS instance or an on-premises DLS instance) reachable from the VM\'s destination network, and check the guest\'s license after the cutover.',
  },
  VOL_ENCRYPTED: {
    severity: 'warning',
    strategies: [],
    remediation: 'The Barbican key must be re-created on the destination before the volume can be attached.',
  },
  GUEST_OS_LEGACY: {
    severity: 'warning',
    strategies: [],
    remediation: 'Out of vendor support: it still migrates; test the application on the destination, check the virtio drivers and plan a longer verification.',
  },
  GUEST_OS_UNKNOWN: {
    severity: 'info',
    strategies: [],
    remediation: 'Set the os_distro and os_version image properties (OpenStack) or run VMware Tools so the guest can be identified; verification uses the Linux profile meanwhile.',
  },
  GUEST_CONVERSION_UNVERIFIED: {
    severity: 'warning',
    strategies: ['vmware_cold', 'vmware_warm'],
    remediation: 'virt-v2v converts this guest but Red Hat does not support the conversion: run a test conversion of a copy first.',
  },
  GUEST_CONVERSION_UNSUPPORTED: {
    severity: 'warning',
    strategies: ['vmware_cold', 'vmware_warm'],
    remediation: 'The RHEL 9 conversion host has no drivers for this guest: install the virtio storage and network drivers from an older virtio-win release inside the guest and test the conversion, or migrate the VM another way.',
  },
  VMW_CBT_DISABLED: {
    severity: 'warning',
    strategies: ['vmware_warm'],
    remediation: 'Enable Changed Block Tracking on the VM or accept a cold migration.',
  },
  VMW_INDEPENDENT_DISK: {
    severity: 'warning',
    strategies: ['vmware_warm'],
    remediation: 'Independent disks are excluded from snapshots; change the disk mode or migrate cold.',
  },
  VMW_SNAPSHOTS_PRESENT: {
    severity: 'warning',
    strategies: [],
    remediation: 'Consolidate or delete the VM snapshots before migrating.',
  },
  VMW_TOOLS_MISSING: {
    severity: 'info',
    strategies: [],
    remediation: 'Install or start VMware Tools for graceful shutdown and IP discovery.',
  },
  DST_CAPABILITY_MISSING: {
    severity: 'blocker',
    strategies: [],
    remediation: "Use a destination whose APIs provide the capability (SDD §21.4); upgrading the destination's services raises their maxima.",
  },
  DST_RELEASE_OUTSIDE_SUPPORT: {
    severity: 'warning',
    strategies: [],
    remediation: "Prefer a Tier 1 series for production (SDD §21.1); declare the destination's series on the provider when its APIs cannot tell it, and run the destination lab matrix (QASuite §7.1) before relying on it.",
  },
  DST_DNS_INTEGRATION_MISSING: {
    severity: 'warning',
    strategies: [],
    remediation: 'Enable Neutron\'s DNS integration at the destination (an extension driver with Designate as its external DNS driver) and create the domain\'s zone for the destination credential\'s project, or publish the migrated VM\'s names in DNS yourself after the cutover.',
  },
  CONV_HOST_MISSING: {
    severity: 'warning',
    strategies: ['cold', 'warm', 'vmware_cold', 'vmware_warm'],
    remediation: 'Configure a conversion host on the provider.',
  },
  CONV_HOST_KEY_UNKNOWN: {
    severity: 'blocker',
    strategies: ['cold', 'warm', 'vmware_cold', 'vmware_warm'],
    remediation: "For the provider's own conversion host: declare its public keys on the provider (conversion_host.ssh_host_keys), read out of band, or, while it has no pin, let the provider check pin them from its console; one Seamless manages can also be deleted and pre-staged again, which creates it with an injected key. For a project's host, which the provider's declared keys do not reach: let the plan's pre-staging create it in that project and pin it with an injected key - delete a replaced one first -, or, while it has no pin, let a run pin it from its console with that project's credential.",
  },
  CONV_HOST_KEYS_UNCHECKED: {
    severity: 'warning',
    strategies: ['cold', 'warm', 'vmware_cold', 'vmware_warm'],
    remediation: 'Set SEAMLESS_ANSIBLE_HOST_KEY_CHECKING to true: each conversion host then needs declared keys or a pin, which a host Seamless creates gets injected and the provider check reads from the console of one it finds.',
  },
  HANDOVER_BACKEND_UNMAPPED: {
    severity: 'info',
    strategies: ['storage_handover'],
    remediation: 'Map the volume type to a Cinder backend of the destination in handover.backend_map.',
  },
  APP_PROBE_MISSING: {
    severity: 'warning',
    strategies: [],
    remediation: 'Add an application probe for its service to the plan, for every VM or for this one (probe_overrides), or use the suggested probe on the plan page.',
  },
  VERIFY_PORT_BLOCKED: {
    severity: 'warning',
    strategies: [],
    remediation: "Open the port to the migrated VMs with an egress rule of the deployment's own (on Kubernetes and OpenShift, its NetworkPolicy) and add it to SEAMLESS_VERIFY_EGRESS_PORTS, or remove the check from the plan.",
  },
  VERIFY_FLOATING_IP_MISSING: {
    severity: 'warning',
    strategies: [],
    remediation: 'Probe the fixed address instead (verification.probe_address "fixed") where the control plane reaches it, or associate a floating IP with the VM at the source and validate again, or remove the checks on the floating address from the plan.',
  },
  CEPH_ACCESS_MISSING: {
    severity: 'warning',
    strategies: ['warm'],
    remediation:
      'Give the source provider its Ceph access (ceph: fsid, monitors, client) and its key (PUT /providers/{id}/ceph-key), and run its check so that an rbd pool of that fsid is known; or turn extent_tracking off. Every pass scans in full until then.',
  },
  EXTENT_TRACKING_PARTIAL: {
    severity: 'info',
    strategies: ['warm'],
    remediation:
      'Nothing stops the migration: the named disks scan in full on every pass, the others use their extents. A tracked disk is an unencrypted Cinder RBD volume of the source\'s cluster whose host the source credential can read.',
  },
  EXTENT_TRACKING_MISSED: {
    severity: 'warning',
    strategies: ['warm'],
    remediation:
      'Check the Ceph releases of the source\'s compute nodes and cluster for the fast-diff fixes (Ceph #61616: Pacific 16.2.14, Quincy 17.2.7, Reef 18.1.2); the disk scans in full for the rest of the migration.',
  },
};
