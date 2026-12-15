import { flushSync } from 'react-dom';
import { EGRESS_OPEN_TCP_PORTS, listPorts, portsOutsideEgress } from '../lib/verificationEgress';
import { UnsavedChangesGuard } from './UnsavedChangesGuard';
import { CircleAlert, TriangleAlert } from 'lucide-react';
import { useEffect, useId, useLayoutEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { useNavigate } from 'react-router-dom';
import { useCreatePlan, useInventory, useMigrationSummaries, usePatchPlan, usePlans, useProviders } from '../api/hooks';
import { useRole } from '../api/session';
import { isDestinationInventory, PLAN_DESCRIPTION_MAX, PLAN_NAME_MAX, type Plan, type PlanCreate, type PlanPatch, type Provider, type ProviderKind, type SelectionPolicy, type Strategy } from '../api/types';
import { MAX_DURATION_S, MAX_SYNC_PASSES, MIN_RATE_BPS } from '../lib/forcedEstimate';
import { declaredProfileOf, destinationGpuFlavors, gpuFlavorRows, gpuKeyRows, vmGpus, type GpuVm } from '../lib/gpu';
import { heldElsewhere, holdersOf } from '../lib/holds';
import { cutoverBody, cutoverProblem, type CutoverDraft } from '../lib/cutover';
import { parseDrafts, toDraft, type ProbeDraft } from '../lib/probes';
import { projectChoices } from '../lib/projectCredentials';
import { providerLabel } from '../lib/providerUse';
import { formatMappings, parseMappings } from '../lib/mappings';
import { hasRole } from '../lib/roles';
import { stable } from '../lib/stable';
import { FAMILY_LABELS, handoverTargets, resolveDestination, splitHost, storageBackends, volumeTypeFamilies } from '../lib/storage';
import { providerStatusMeta, STRATEGY_LABELS, TONE_CLASSES } from '../lib/status';
import { cn } from '../lib/cn';
import { useFocusAfterRender } from '../lib/useFocusAfterRender';
import { Button } from './Button';
import { Checkbox } from './Checkbox';
import { ConfirmDialog } from './ConfirmDialog';
import { ErrorBanner } from './ErrorBanner';
import { SelectField, TextAreaField, TextField } from './Field';
import { GpuMappings, type OfferedGpuFlavors } from './GpuMappings';
import { Modal } from './Modal';
import { NetworkCutoverSection } from './NetworkCutoverSection';
import { ProbeListEditor } from './ProbeListEditor';
import { LoadingBlock } from './Skeleton';
import { TechPreviewBadge } from './TechPreviewBadge';
import { VmTable } from './VmTable';

const GiB = 1024 ** 3;
const MiB = 1024 ** 2;

interface FormState {
  name: string;
  description: string;
  sourceId: string;
  destinationId: string;
  /** The plan's project pair, by project id; '' is the provider's own credential, sent null (SDD §4.2, §27.4). */
  sourceProject: string;
  destinationProject: string;
  vmIds: Set<string>;
  defaultStrategy: Strategy | 'auto';
  /** Per-VM strategy, keyed by the VM's source id (SDD §4.2 strategy_overrides); only selected VMs are sent. */
  overrides: Record<string, Strategy>;
  policy: SelectionPolicy;
  sloMinutes: string;
  requireApproval: boolean;
  /** Maker-checker (SDD §5.4): the cutover's requester never counts as its approver. */
  requireDistinctApprover: boolean;
  autoCutover: boolean;
  windowStart: string;
  windowEnd: string;
  networks: string;
  flavors: string;
  volumeTypes: string;
  linkMiBps: string;
  thresholdGiB: string;
  maxPasses: string;
  /** Keep-warm cadence while a warm migration waits for its cutover (SDD §5.4): at least a minute. */
  keepWarmMinutes: string;
  /** Which of the default resources are pre-staged at the destination (SDD §4.2, §7.2). */
  prestage: string[];
  /** Recreate ports through Neutron with their MAC, every fixed IP and their security groups (SDD §4.2 port_creation_mode). */
  keepPorts: boolean;
  /**
   * The warm passes diff the source cluster's RBD snapshots (SDD §4.2, §28.9): an OpenStack or RHOSO source alone. Null on
   * a new plan until the operator sets the switch: it follows the chosen source's Ceph access and key (§16, §28.11 decision 8).
   */
  extentTracking: boolean | null;
  /** Optional estimator overrides (SDD §9.1): empty = planning default. */
  scanMiBps: string;
  parallelDisks: string;
  /** Guest write rate and aggregate scan cap, MiB/s (SDD §9.1 change_rate_bps, max_aggregate_scan_bps). */
  changeMiBps: string;
  aggregateScanMiBps: string;
  /** Measured step times in seconds (SDD §9.1 shutdown_s, snapshot_s, create_s, boot_s): empty = planning default. */
  stepTimes: Record<StepTimeKey, string>;
  tcpPorts: string;
  windowsTcpPorts: string;
  autoRollback: boolean;
  /** Hours a migration may wait in Completed before it is flagged for finalize (SDD §8.1, ADV-19). */
  finalizeWarningH: string;
  /** Source project -> RHOSO project (SDD §4.3 mappings). */
  projects: string;
  /** Verification (SDD §7.5): where the probes connect, how long they try, what the console must show. */
  probeAddress: 'fixed' | 'floating';
  timeoutMinutes: string;
  consolePatterns: string;
  useAdvisor: boolean;
  /** The application probes of every VM (SDD §7.5, ADV-18); a VM's own are set on its migration page. */
  appProbes: ProbeDraft[];
  /** Storage handover (SDD §7.3): volume type -> RHOSO backend chosen by the operator. */
  handoverEnabled: boolean;
  handoverMap: Record<string, string>;
  /** A VMware GPU key -> the destination GPU flavor its row names (SDD §4.2 `mappings.gpus`, §22.4): never prefilled. */
  gpuMappings: Record<string, string>;
  /** The network cut-over (SDD §4.2, §16, plan task N12b): floating IPs, each point's hooks, DNS targets, pool mappings. */
  cutover: CutoverDraft;
}

/** The step times an operator measures on the first migrations (SDD §16, Performance.md §6.4). */
const STEP_TIMES = [
  { key: 'shutdown_s', field: 'shutdown', label: 'Source shutdown', planning: 60 },
  { key: 'snapshot_s', field: 'snapshot', label: 'Snapshot', planning: 30 },
  { key: 'create_s', field: 'create', label: 'Volume create', planning: 60 },
  { key: 'boot_s', field: 'boot', label: 'Boot', planning: 120 },
] as const;
type StepTimeKey = (typeof STEP_TIMES)[number]['key'];
const NO_STEP_TIMES = Object.fromEntries(STEP_TIMES.map(({ key }) => [key, ''])) as Record<StepTimeKey, string>;

type FieldKey = 'keepWarm' | 'finalizeReminder' | 'projects' | 'timeout' | 'windowsPorts' | 'appProbes' | 'cutover' | 'name' | 'source' | 'destination' | 'vms' | 'slo' | 'window' | 'networks' | 'flavors' | 'volumeTypes' | 'link' | 'threshold' | 'passes' | 'scan' | 'parallel' | 'changeRate' | 'aggregateScan' | 'ports' | 'handover' | (typeof STEP_TIMES)[number]['field'];
type Errors = Partial<Record<FieldKey, string>>;

function initialForm(sourceId = '', vmIds: string[] = [], sourceProject: string | null = null): FormState {
  return {
    name: '',
    description: '',
    sourceId,
    destinationId: '',
    sourceProject: sourceProject ?? '',
    destinationProject: '',
    vmIds: new Set(vmIds),
    defaultStrategy: 'auto',
    overrides: {},
    policy: 'min_downtime',
    sloMinutes: '10',
    requireApproval: true,
    requireDistinctApprover: true,
    autoCutover: false,
    windowStart: '',
    windowEnd: '',
    networks: '',
    flavors: '',
    volumeTypes: '',
    linkMiBps: '125',
    thresholdGiB: '1',
    maxPasses: '5',
    keepWarmMinutes: '15',
    prestage: [...DEFAULT_PRESTAGE],
    keepPorts: false,
    extentTracking: null,
    scanMiBps: '',
    parallelDisks: '',
    changeMiBps: '',
    aggregateScanMiBps: '',
    stepTimes: NO_STEP_TIMES,
    tcpPorts: '22',
    windowsTcpPorts: '3389',
    autoRollback: true,
    // 72 h confirmed by the owner 2026-11-19 (ADV-19) — the owner's open question 14 (the API's default, SDD §4.2)
    finalizeWarningH: '72',
    projects: '',
    probeAddress: DEFAULT_VERIFICATION.probe_address,
    timeoutMinutes: plain(DEFAULT_VERIFICATION.timeout_s / 60),
    consolePatterns: DEFAULT_VERIFICATION.console_success_patterns.join('\n'),
    useAdvisor: DEFAULT_VERIFICATION.use_advisor,
    appProbes: [],
    handoverEnabled: false,
    handoverMap: {},
    gpuMappings: {},
    cutover: { floatingIps: 'auto', hooks: {}, dnsTargets: [], poolMappings: [] },
  };
}

const toLocalInput = (iso: string): string => {
  const d = new Date(iso);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
};
const plain = (n: number): string => String(Number(n.toFixed(3)));
/** A rate in MiB/s as the form shows it: three decimals, and three significant digits under 1 MiB/s - three
 * decimals showed a stored 1-524 B/s as 0, which the form then refused (SDD §9.1, review RV52-D6). */
const plainRate = (bps: number): string => {
  const mib = bps / MiB;
  return String(mib >= 1 || mib <= 0 ? Number(mib.toFixed(3)) : Number(mib.toPrecision(3)));
};

const DEFAULT_VERIFICATION = {
  probe_address: 'fixed' as const,
  console_success_patterns: ['login:', 'Cloud-init v\\. .* finished', 'Reached target .*Multi-User'],
  timeout_s: 600,
  use_advisor: true,
};

/** The resources pre-staged by default, in the order they are created (SDD §4.2, §7.2). */
const DEFAULT_PRESTAGE = ['networks', 'subnets', 'routers', 'router_interfaces', 'security_groups', 'security_group_rules'];
const PRESTAGE_LABEL: Record<string, string> = {
  networks: 'Networks',
  subnets: 'Subnets',
  routers: 'Routers',
  router_interfaces: 'Router interfaces',
  security_groups: 'Security groups',
  security_group_rules: 'Security group rules',
  flavors: 'Flavors',
  keypairs: 'Keypairs',
};
/** Offered as well but off by default, each scoped to the plan (SDD §7.2, §16), with what it does. */
const OPTIONAL_PRESTAGE_NOTE: Record<string, string> = {
  flavors:
    "Off by default. Creates the flavors of the plan's VMs that the destination lacks, with the same size and extra specs, instead of matching the smallest fitting one; a destination flavor is never changed.",
  keypairs:
    "Off by default. Imports the VMs' keypairs the migration user lacks on the destination (name and public key), when the source migration user owns them; otherwise the VM is blocked until the keypair exists.",
};
const OPTIONAL_PRESTAGE = Object.keys(OPTIONAL_PRESTAGE_NOTE);
/** Every resource the form offers, in the order they are created. */
const OFFERED_PRESTAGE = [...DEFAULT_PRESTAGE, ...OPTIONAL_PRESTAGE];
const isOfferedPrestage = (resource: string): boolean => OFFERED_PRESTAGE.includes(resource);

/** Estimator overrides the form does not edit (it edits those of SDD §16); they are kept. */
function withoutFormOverrides(overrides: Record<string, number> | undefined): Record<string, number> {
  const { scan_bps: _scan, parallel_disks: _parallel, change_rate_bps: _change, max_aggregate_scan_bps: _cap, ...rest } = overrides ?? {};
  for (const { key } of STEP_TIMES) delete rest[key];
  return rest;
}

/** The form of an existing plan (edit mode, PATCH /plans/{id}). */
function formFromPlan(plan: Plan): FormState {
  const v = plan.verification;
  return {
    ...initialForm(plan.source_provider_id, plan.vm_ids),
    name: plan.name,
    description: plan.description ?? '',
    destinationId: plan.destination_provider_id,
    sourceProject: plan.source_project ?? '',
    destinationProject: plan.destination_project ?? '',
    defaultStrategy: plan.default_strategy,
    overrides: { ...plan.strategy_overrides },
    policy: plan.selection_policy,
    sloMinutes: plain(plan.downtime_slo_s / 60),
    requireApproval: plan.require_approval,
    requireDistinctApprover: plan.require_distinct_approver,
    autoCutover: plan.auto_cutover,
    windowStart: plan.cutover_window ? toLocalInput(plan.cutover_window.start) : '',
    windowEnd: plan.cutover_window ? toLocalInput(plan.cutover_window.end) : '',
    networks: formatMappings(plan.mappings.networks),
    flavors: formatMappings(plan.mappings.flavors),
    volumeTypes: formatMappings(plan.mappings.volume_types),
    linkMiBps: plainRate(plan.link_bps),
    thresholdGiB: plain(plan.convergence_threshold_bytes / GiB),
    maxPasses: String(plan.max_sync_passes),
    keepWarmMinutes: plain(plan.keep_warm_interval_s / 60),
    prestage: plan.prestage_resources.filter(isOfferedPrestage),
    keepPorts: plan.port_creation_mode === 'neutron',
    extentTracking: plan.extent_tracking ?? false,
    scanMiBps: plan.estimator_overrides.scan_bps ? plainRate(plan.estimator_overrides.scan_bps) : '',
    parallelDisks: plan.estimator_overrides.parallel_disks ? String(plan.estimator_overrides.parallel_disks) : '',
    changeMiBps: plan.estimator_overrides.change_rate_bps ? plainRate(plan.estimator_overrides.change_rate_bps) : '',
    aggregateScanMiBps: plan.estimator_overrides.max_aggregate_scan_bps ? plainRate(plan.estimator_overrides.max_aggregate_scan_bps) : '',
    stepTimes: Object.fromEntries(
      STEP_TIMES.map(({ key }) => [key, plan.estimator_overrides[key] ? plain(plan.estimator_overrides[key]) : '']),
    ) as Record<StepTimeKey, string>,
    tcpPorts: v.tcp_ports.join(', '),
    windowsTcpPorts: (v.windows_tcp_ports ?? []).join(', '),
    autoRollback: v.auto_rollback,
    finalizeWarningH: String(plan.finalize_warning_h),
    projects: formatMappings(plan.mappings.projects),
    probeAddress: v.probe_address,
    timeoutMinutes: plain(v.timeout_s / 60),
    consolePatterns: v.console_success_patterns.join('\n'),
    useAdvisor: v.use_advisor,
    appProbes: v.app_probes.map(toDraft),
    handoverEnabled: plan.handover.enabled,
    handoverMap: { ...plan.handover.backend_map },
    gpuMappings: { ...(plan.mappings.gpus ?? {}) },
    cutover: cutoverOf(plan),
  };
}

/** A plan's network cut-over as the form edits it (SDD §4.2, §16, plan task N12b). */
function cutoverOf(plan: Plan): CutoverDraft {
  const c = plan.network_cutover;
  return {
    floatingIps: c?.floating_ips ?? 'auto',
    hooks: Object.fromEntries(Object.entries(c?.hooks ?? {}).map(([point, names]) => [point, [...(names ?? [])]])),
    dnsTargets: Object.entries(c?.dns_targets ?? {}).map(([vmId, t]) => ({
      vmId,
      kind: t.kind,
      zone: t.zone,
      record: t.record,
      server: t.server ?? '',
      tsigSecret: t.tsig_secret ?? '',
    })),
    poolMappings: Object.entries(c?.lb_pools ?? {}).map(([source, destination]) => ({ source, destination })),
  };
}

/**
 * A new plan's changed-extent tracking until the operator sets the switch (SDD §16, §28.9, §28.11 decision 8): on when the
 * source is an OpenStack or RHOSO provider that declares Ceph access with its key stored, else off - as the API stores a
 * create that omits it.
 */
function extentTrackingDefault(source: Pick<Provider, 'kind' | 'ceph'> | undefined): boolean {
  return Boolean(source && source.kind !== 'vmware' && source.ceph?.key_updated_at);
}

function strategiesFor(kind: ProviderKind | undefined): Strategy[] {
  if (kind === 'vmware') return ['vmware_cold', 'vmware_warm'];
  return ['cold', 'warm', 'storage_handover'];
}

/**
 * The flavor mappings' GPU hint for an OpenStack source (SDD §16, §22.4): each flavor of the selected VMs that asks for a GPU,
 * with its VMs, and the destination's GPU flavors to map it to - a same-named flavor is no mapping.
 */
function flavorMappingsGpuHint(rows: ReadonlyArray<{ flavor: string; vms: ReadonlyArray<{ name: string }> }>, offered: OfferedGpuFlavors): string {
  const named = rows.map((row) => `${row.flavor} (${row.vms.map((vm) => vm.name).join(', ')})`);
  const asks = named.length === 1 ? `${named[0]} asks` : `${named.slice(0, -1).join(', ')} and ${named.at(-1)} ask`;
  const where = offered.destination ? providerLabel(offered.destination) : 'the destination';
  const names = offered.flavors.map((f) => f.name);
  const list = names.length === 0 ? '' : ` - ${names.length === 1 ? names[0] : `${names.slice(0, -1).join(', ')} or ${names.at(-1)}`}`;
  return `${asks} for a GPU: map ${named.length === 1 ? 'it' : 'each'} to a GPU flavor of ${where}${list}. A same-named flavor is no mapping.`;
}

/** `aria-describedby` for a field shown read-only; nothing otherwise, so the field keeps its own hint and error. */
function readOnlyReason(editable: boolean, reasonId: string): { 'aria-describedby'?: string } {
  return editable ? {} : { 'aria-describedby': reasonId };
}

/**
 * A project picker's choices (SDD §16): the provider's own credential's project, then its credentials' projects, and the
 * plan's project when the provider no longer holds a credential for it, marked so - validation refuses it (§27.7).
 */
function projectOptions(provider: Parameters<typeof projectChoices>[0], chosen: string): Array<{ value: string; label: string }> {
  const choices = projectChoices(provider);
  return chosen && !choices.some((c) => c.value === chosen) ? [...choices, { value: chosen, label: `${chosen} (no credential)` }] : choices;
}

function Fieldset({ legend, children }: { legend: string; children: ReactNode }) {
  return (
    <fieldset className="flex min-w-0 flex-col gap-3">
      <legend className="mb-1 text-xs font-semibold uppercase tracking-wide text-muted-foreground">{legend}</legend>
      {children}
    </fieldset>
  );
}

export interface PlanCreateDialogProps {
  open: boolean;
  onClose: () => void;
  initialSourceId?: string;
  initialVmIds?: string[];
  /** The plan's source project the Inventory read the selection with (SDD §16, the owner's decision of 2026-11-01). */
  initialSourceProject?: string | null;
  /** Edit this plan instead of creating one (PATCH /plans/{id}; only the changed fields are sent). */
  plan?: Plan;
  /** Called once the edited plan was saved, so the page can announce it (SDD §16). */
  onSaved?: () => void;
  /** VMs whose failed migration still needs the plan's destination for its rollback (SDD §12). */
  failedVms?: string[];
}

/** Create a draft plan (POST /plans, operator). Validation happens on submit with an error summary. */
export function PlanCreateDialog({ open, onClose, initialSourceId, initialVmIds, initialSourceProject, plan, onSaved, failedVms = [] }: PlanCreateDialogProps) {
  const titleId = useId();
  const id = (key: string) => `plan-create-${key}`;
  const providers = useProviders();
  const create = useCreatePlan();
  const patch = usePatchPlan(plan?.id ?? '');
  const editing = Boolean(plan);
  const saving = editing ? patch : create;
  // SDD §12: a failed migration's rollback acts on the clouds its attempt used
  const destinationLocked = editing && failedVms.length > 0;
  const destinationReason =
    failedVms.length === 1
      ? `The failed migration of ${failedVms[0]} still needs this destination for its rollback: roll it back or cancel it first.`
      : `The failed migrations of ${failedVms.join(', ')} still need this destination for their rollback: roll them back or cancel them first.`;
  const navigate = useNavigate();
  // the approval policy is approver-only (SDD §12): below it the form shows the plan's policy read-only
  const canSetPolicy = hasRole(useRole(), 'approver');
  const [form, setForm] = useState<FormState>(() => (plan ? formFromPlan(plan) : initialForm(initialSourceId, initialVmIds, initialSourceProject)));
  // the verification ports the control plane's egress does not open, as typed (SDD §16, §17, lab finding #20)
  const outsideEgress = portsOutsideEgress(`${form.tcpPorts},${form.windowsTcpPorts}`.split(/[\s,]+/).filter(Boolean).map(Number));
  // the form as it opened: Close asks before it discards changes to it
  const [baseline, setBaseline] = useState('');
  const [discarding, setDiscarding] = useState(false);
  const returnFocusRef = useRef<HTMLElement | null>(null);
  useLayoutEffect(() => {
    if (open) returnFocusRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }, [open]);
  const [errors, setErrors] = useState<Errors>({});
  const summaryRef = useRef<HTMLDivElement>(null);
  const nameRef = useRef<HTMLInputElement>(null);
  const focusAfterRender = useFocusAfterRender();
  // read with the plan's source project's credential, so a tenant's VMs are those offered (SDD §16, §27.4)
  const inventory = useInventory(form.sourceId || undefined, form.sourceProject || null);
  // VMs another plan's migration holds: validation refuses them (SDD §5.4), so say so while choosing - read only while
  // the form is open: the page behind it reads no migration (SDD §16)
  const plans = usePlans();
  // which VMs another plan holds: the migrations as summaries, read while open (SDD §5.4, §16)
  const migrations = useMigrationSummaries({}, { enabled: open });

  // each opening starts the form afresh, one that mounts open too: reset as the dialog renders, not by an effect a render
  // later (react.dev, "Adjusting some state when a prop changes")
  const [shownOpen, setShownOpen] = useState(false);
  if (open !== shownOpen) {
    setShownOpen(open);
    if (open) {
      const initial = plan ? formFromPlan(plan) : initialForm(initialSourceId, initialVmIds, initialSourceProject);
      setBaseline(stable({ ...initial, vmIds: [...initial.vmIds].sort() }));
      setForm(initial);
      setDiscarding(false);
      setErrors({});
    }
  }
  // and the last request's outcome goes: the mutations keep it outside React's state
  const resetCreate = create.reset;
  const resetPatch = patch.reset;
  useEffect(() => {
    if (!open) return;
    resetCreate();
    resetPatch();
  }, [open, resetCreate, resetPatch]);

  const sources = (providers.data ?? []).filter((p) => p.role === 'source');
  const destinations = (providers.data ?? []).filter((p) => p.role === 'destination');
  const source = sources.find((p) => p.id === form.sourceId);
  // the switch as shown and sent: the operator's choice, else the chosen source's default, so it follows a changed
  // source until the operator sets it; never on for a VMware source (SDD §16, §28.9, §28.11 decision 8)
  const extentTrackingOf = (f: FormState): boolean => source?.kind !== 'vmware' && (f.extentTracking ?? extentTrackingDefault(source));
  const extentTracking = extentTrackingOf(form);
  const vms = inventory.data && !isDestinationInventory(inventory.data) ? inventory.data : [];
  // SDD §16: a selected VM the source no longer lists cannot be validated (502): listed with Remove
  const inventoryIds = new Set(vms.map((v) => v.source_id));
  // judged on the inventory the table shows (a stale one after a failed refetch too)
  const gone = inventory.data ? [...form.vmIds].filter((vmId) => !inventoryIds.has(vmId)) : [];
  const removeGone = (vmId: string) => {
    setForm((f) => {
      const next = new Set(f.vmIds);
      next.delete(vmId);
      return { ...f, vmIds: next };
    });
    // the Remove button goes away with the VM: focus moves to the VMs, never to the page (SDD §16)
    document.getElementById(id('vms'))?.focus();
  };
  // per-VM strategy overrides (SDD §16): the VM and strategy of the override being added
  const [pendingVm, setPendingVm] = useState('');
  const [pendingStrategy, setPendingStrategy] = useState('');
  const vmName = (vmId: string): string => vms.find((v) => v.source_id === vmId)?.name ?? vmId;
  const overrideRows = Object.entries(form.overrides).filter(([vmId]) => form.vmIds.has(vmId));
  const overrideCandidates = [...form.vmIds].filter((vmId) => !(vmId in form.overrides)).sort((a, b) => vmName(a).localeCompare(vmName(b)));
  const strategyOptions = strategiesFor(source?.kind).map((s) => ({ value: s, label: STRATEGY_LABELS[s] }));
  const addOverride = () => {
    if (!pendingVm || !pendingStrategy) return;
    setForm((f) => ({ ...f, overrides: { ...f.overrides, [pendingVm]: pendingStrategy as Strategy } }));
    setPendingVm('');
    setPendingStrategy('');
  };
  const removeOverride = (vmId: string) => {
    setForm((f) => ({ ...f, overrides: Object.fromEntries(Object.entries(f.overrides).filter(([key]) => key !== vmId)) }));
    // the row and its Remove button go: focus moves to the section, never to the page (SDD §16)
    document.getElementById(id('overrides'))?.focus();
  };
  const set = <K extends keyof FormState>(key: K, value: FormState[K]) => setForm((f) => ({ ...f, [key]: value }));

  // storage handover (SDD §7.3, §7.3.1): one RHOSO backend per volume type of the selected VMs
  const destination = destinations.find((p) => p.id === form.destinationId);
  const selectedVms = vms.filter((vm) => form.vmIds.has(vm.source_id));
  // the selected VMs with a GPU, read with the profile the source declares for their flavor (SDD §22.2): the GPU mappings
  // show while there is one, and read the destination's GPU flavors from its inventory meanwhile (SDD §16, §22.3)
  const gpuVmsOf = (f: FormState): GpuVm[] =>
    vms.flatMap((vm) => {
      const gpus = f.vmIds.has(vm.source_id) ? vmGpus(vm, declaredProfileOf(vm, source?.gpu_profiles)) : [];
      return gpus.length ? [{ vm, gpus }] : [];
    });
  const gpuVms = gpuVmsOf(form);
  const destinationInventory = useInventory(open && gpuVms.length > 0 && form.destinationId ? form.destinationId : undefined);
  const destinationHeld = destinationInventory.data && isDestinationInventory(destinationInventory.data) ? destinationInventory.data : undefined;
  const offered: OfferedGpuFlavors = {
    destination,
    inventory: destinationHeld,
    flavors: destinationHeld ? destinationGpuFlavors(destinationHeld, destination?.gpu_profiles) : [],
    pending: destinationInventory.isPending,
    error: destinationInventory.error,
    retry: () => void destinationInventory.refetch(),
  };
  // an OpenStack VM's GPU mapping is its flavor's (SDD §22.4): the flavor mappings say which flavors ask for a GPU
  const gpuFlavorHint = source && source.kind !== 'vmware' && gpuVms.length ? flavorMappingsGpuHint(gpuFlavorRows(gpuVms), offered) : undefined;
  const editFlavorMappings = () => {
    (document.getElementById(id('advanced')) as HTMLDetailsElement | null)?.setAttribute('open', '');
    document.getElementById(id('flavors'))?.focus();
  };
  const held = heldElsewhere(form.vmIds, form.sourceId, plan?.id, plans.data ?? [], migrations.data ?? []);
  // the check needs every plan and migration: without them it is unknown, not "none held" (SDD §16)
  const plansUnknown = Boolean(plans.error) && !plans.data;
  const migrationsUnknown = Boolean(migrations.error) && !migrations.data;
  // the plan that holds each VM, named in the VM table before any is picked (SDD §16): the plan being edited never
  // holds its own; unknown, not free, while the plans or migrations fail
  const holders =
    plansUnknown || migrationsUnknown ? null : plans.data && migrations.data ? holdersOf(form.sourceId, plans.data, migrations.data, plan?.id) : undefined;
  const sourceStorage = source ? storageBackends(source.capabilities) : [];
  const destinationStorage = destination ? storageBackends(destination.capabilities) : [];
  const typeFamilies = volumeTypeFamilies(selectedVms, sourceStorage);
  const handoverTypes = [...typeFamilies.keys()];
  const targetsFor = (type: string) => handoverTargets(typeFamilies.get(type) ?? null, destinationStorage);
  const chosenTarget = (type: string, f: FormState = form): string => {
    const targets = targetsFor(type);
    // by own key, as the API's dict: a source's volume type named "constructor" or "__proto__" is a name like any other (review RV24-01)
    return Object.hasOwn(f.handoverMap, type) ? f.handoverMap[type]! : targets.length === 1 ? targets[0]! : '';
  };
  /** Destination pools (or the reasons a volume cannot be handed over) for one volume type. */
  const landing = (type: string, f: FormState = form): { pools: string[]; errors: string[] } => {
    const target = chosenTarget(type, f);
    const families = new Map(sourceStorage.map((b) => [b.pool, b.family]));
    const pools = new Set<string>();
    const problems = new Set<string>();
    if (!target) return { pools: [], errors: [] };
    for (const vm of selectedVms) {
      for (const disk of vm.disks) {
        if (disk.kind !== 'volume' || disk.volume_type !== type || !disk.pool || !families.has(disk.pool)) continue;
        const { host, error } = resolveDestination(families.get(disk.pool)!, splitHost(disk.pool)[1], target, destinationStorage, destination ? providerLabel(destination) : 'the destination');
        if (host) pools.add(host);
        if (error) problems.add(`${vm.name}: ${error}`);
      }
    }
    return { pools: [...pools].sort(), errors: [...problems] };
  };

  const validate = (f: FormState = form): { errors: Errors; body: PlanCreate | null } => {
    const e: Errors = {};
    if (!f.name.trim()) e.name = 'Enter a plan name.';
    if (!f.sourceId) e.source = 'Choose the source provider.';
    if (!f.destinationId) e.destination = 'Choose the destination.';
    if (f.vmIds.size === 0) e.vms = 'Select at least one VM.';
    const slo = Number(f.sloMinutes);
    // a finite number whose seconds are not (1e303 minutes) would go out as null (PR #58 review)
    if (!(slo > 0) || !Number.isFinite(slo * 60)) e.slo = 'Enter the downtime SLO in minutes (more than 0).';
    if (Boolean(f.windowStart) !== Boolean(f.windowEnd)) e.window = 'Set both the window start and end, or neither.';
    else if (f.windowStart && Date.parse(f.windowEnd) <= Date.parse(f.windowStart)) e.window = 'The window must end after it starts.';
    const networks = parseMappings(f.networks);
    const flavors = parseMappings(f.flavors);
    const volumeTypes = parseMappings(f.volumeTypes);
    const projects = parseMappings(f.projects);
    const formatHint = 'Use one "source = destination" pair per line; put a name in double quotes when it contains =, -> or →.';
    if (!networks) e.networks = formatHint;
    if (!flavors) e.flavors = formatHint;
    if (!volumeTypes) e.volumeTypes = formatHint;
    if (!projects) e.projects = formatHint;
    // 0 checks once without polling (SDD §12)
    const timeoutMinutes = f.timeoutMinutes.trim() === '' ? Number.NaN : Number(f.timeoutMinutes);
    if (!(timeoutMinutes >= 0) || !Number.isFinite(timeoutMinutes * 60)) e.timeout = 'Enter the verification timeout in minutes (0 or more).';
    // regular expressions: a pattern keeps its spaces; only blank lines are dropped
    const consolePatterns = f.consolePatterns.split(/\r?\n/).filter((line) => line.trim() !== '');
    const link = Number(f.linkMiBps);
    // like the API (SDD §9.1, review RV51-22): a rate a hair above zero made every estimate infinite
    if (!(link * MiB >= MIN_RATE_BPS) || !Number.isFinite(link * MiB)) e.link = 'Enter the link bandwidth in MiB/s (at least 1 B/s).';
    // the API's bounds (SDD §16): a stricter form would keep a plan stored with such a value from being edited
    const threshold = f.thresholdGiB.trim() === '' ? Number.NaN : Number(f.thresholdGiB);
    if (!(threshold >= 0) || !Number.isFinite(threshold * GiB)) e.threshold = 'Enter the convergence threshold in GiB (0 or more).';
    const passes = Number(f.maxPasses);
    // like the API (SDD §9.1, review RV51-07): the model runs a pass per allowed pass
    if (!Number.isInteger(passes) || passes < 1 || passes > MAX_SYNC_PASSES) e.passes = `Enter a whole number of passes from 1 to ${MAX_SYNC_PASSES}.`;
    // at least a minute: a shorter interval would run delta passes back to back (SDD §5.4)
    const keepWarm = f.keepWarmMinutes.trim() === '' ? Number.NaN : Number(f.keepWarmMinutes);
    if (!(keepWarm >= 1) || !Number.isFinite(keepWarm * 60)) e.keepWarm = 'Enter the keep-warm interval in minutes (1 or more).';
    // whole hours, 1 or more, like the API (SDD §4.2)
    const finalizeWarningH = f.finalizeWarningH.trim() === '' ? Number.NaN : Number(f.finalizeWarningH);
    if (!Number.isInteger(finalizeWarningH) || finalizeWarningH < 1) e.finalizeReminder = 'Enter the finalize reminder in whole hours (1 or more).';
    const overrides: Record<string, number> = {};
    if (f.scanMiBps.trim()) {
      const scan = Number(f.scanMiBps);
      if (!(scan * MiB >= MIN_RATE_BPS) || !Number.isFinite(scan * MiB)) e.scan = 'Enter the scan rate in MiB/s (at least 1 B/s), or leave it empty.';
      else overrides.scan_bps = scan * MiB;
    }
    if (f.parallelDisks.trim()) {
      const parallel = Number(f.parallelDisks);
      if (!Number.isInteger(parallel) || parallel < 1) e.parallel = 'Enter a whole number of disks (1 or more), or leave it empty.';
      else overrides.parallel_disks = parallel;
    }
    // like the API (SDD §9.1): every override is a finite number above 0
    if (f.changeMiBps.trim()) {
      const change = Number(f.changeMiBps);
      if (!(change > 0) || !Number.isFinite(change * MiB)) e.changeRate = 'Enter the guest write rate in MiB/s (more than 0), or leave it empty.';
      else overrides.change_rate_bps = change * MiB;
    }
    if (f.aggregateScanMiBps.trim()) {
      const cap = Number(f.aggregateScanMiBps);
      if (!(cap * MiB >= MIN_RATE_BPS) || !Number.isFinite(cap * MiB)) e.aggregateScan = 'Enter the aggregate scan cap in MiB/s (at least 1 B/s), or leave it empty.';
      else overrides.max_aggregate_scan_bps = cap * MiB;
    }
    for (const { key, field, label } of STEP_TIMES) {
      const text = f.stepTimes[key].trim();
      if (!text) continue;
      const seconds = Number(text);
      if (!(seconds > 0) || !(seconds <= MAX_DURATION_S)) {
        e[field] = `Enter the ${label.toLowerCase()} time in seconds (more than 0, at most ${MAX_DURATION_S}), or leave it empty.`;
      }
      else overrides[key] = seconds;
    }
    const ports = f.tcpPorts.split(/[\s,]+/).filter(Boolean).map(Number);
    if (ports.some((p) => !Number.isInteger(p) || p < 1 || p > 65535)) e.ports = 'Use port numbers from 1 to 65535, separated by commas.';
    const windowsPorts = f.windowsTcpPorts.split(/[\s,]+/).filter(Boolean).map(Number);
    if (windowsPorts.some((p) => !Number.isInteger(p) || p < 1 || p > 65535)) e.windowsPorts = 'Use port numbers from 1 to 65535, separated by commas.';
    // like the API (SDD §12): what it refuses, the first problem at a time
    const appProbes = parseDrafts(f.appProbes);
    if (appProbes.problems.length) e.appProbes = appProbes.problems[0];
    const cutover = cutoverProblem(f.cutover, f.vmIds);
    if (cutover) e.cutover = cutover;
    let backendMap: Record<string, string> = {};
    if (f.handoverEnabled && source?.kind !== 'vmware') {
      const missing = handoverTypes.filter((t) => !chosenTarget(t, f));
      const problems = handoverTypes.flatMap((t) => landing(t, f).errors);
      // a new plan maps every type; an existing one may keep unmapped types (those VMs are not eligible)
      if (missing.length && !plan) e.handover = `Choose a destination backend for ${missing.join(', ')}.`;
      else if (problems.length) e.handover = problems[0];
      // own keys, never an assignment: "__proto__" would set the prototype and drop the mapping (review RV24-01)
      backendMap = Object.fromEntries(handoverTypes.filter((t) => chosenTarget(t, f)).map((t) => [t, chosenTarget(t, f)]));
    }
    if (Object.keys(e).length) return { errors: e, body: null };
    // each GPU key a row shows takes its row's choice, None removing it; a key no selected VM has keeps the plan's
    // mapping, as `mappings` is sent whole (SDD §16, §22.4)
    const gpuRowKeys = new Set(source?.kind === 'vmware' ? gpuKeyRows(gpuVmsOf(f)).rows.map((row) => row.key) : []);
    const gpus = Object.fromEntries([
      ...Object.entries(plan?.mappings.gpus ?? {}).filter(([key]) => !gpuRowKeys.has(key)),
      ...[...gpuRowKeys].flatMap((key) => (Object.hasOwn(f.gpuMappings, key) ? [[key, f.gpuMappings[key]!] as const] : [])),
    ]);
    return {
      errors: e,
      body: {
        name: f.name.trim(),
        description: f.description.trim() || null,
        source_provider_id: f.sourceId,
        destination_provider_id: f.destinationId,
        // the provider's own credential is none; a VMware plan names no project (SDD §27.4, §27.9)
        source_project: source?.kind === 'vmware' ? null : f.sourceProject || null,
        destination_project: source?.kind === 'vmware' ? null : f.destinationProject || null,
        vm_ids: [...f.vmIds],
        default_strategy: f.defaultStrategy,
        // a VM taken out of the plan takes its override with it
        strategy_overrides: Object.fromEntries(Object.entries(f.overrides).filter(([vmId]) => f.vmIds.has(vmId))),
        // a VM's own probes are kept, and go with the VM when it leaves the plan (SDD §7.5)
        probe_overrides: Object.fromEntries(Object.entries(plan?.probe_overrides ?? {}).filter(([vmId]) => f.vmIds.has(vmId))),
        selection_policy: f.policy,
        downtime_slo_s: Math.round(slo * 60),
        require_approval: f.requireApproval,
        require_distinct_approver: f.requireDistinctApprover,
        auto_cutover: f.autoCutover,
        cutover_window: f.windowStart ? { start: new Date(f.windowStart).toISOString(), end: new Date(f.windowEnd).toISOString() } : null,
        // every kind of mapping this form does not show is kept as the plan has it: a PATCH replaces `mappings` whole
        // (SDD §22.4)
        mappings: {
          ...plan?.mappings,
          networks: networks ?? {},
          flavors: flavors ?? {},
          volume_types: volumeTypes ?? {},
          projects: projects ?? {},
          gpus,
        },
        handover: { enabled: f.handoverEnabled && source?.kind !== 'vmware', backend_map: backendMap },
        link_bps: link * MiB,
        convergence_threshold_bytes: Math.round(threshold * GiB),
        max_sync_passes: passes,
        keep_warm_interval_s: Math.round(keepWarm * 60),
        finalize_warning_h: finalizeWarningH,
        // the defaults in their creation order, then what the plan already pre-stages beyond them (kept)
        prestage_resources: [...OFFERED_PRESTAGE.filter((r) => f.prestage.includes(r)), ...(plan?.prestage_resources ?? []).filter((r) => !isOfferedPrestage(r))],
        port_creation_mode: f.keepPorts ? 'neutron' : 'nova',
        // sent explicitly, never left to the API's default; a VMware source has no Ceph cluster: never true for one (SDD §28.9)
        extent_tracking: extentTrackingOf(f),
        estimator_overrides: { ...withoutFormOverrides(plan?.estimator_overrides), ...overrides },
        verification: {
          ...DEFAULT_VERIFICATION,
          ...plan?.verification,
          tcp_ports: ports,
          windows_tcp_ports: windowsPorts,
          auto_rollback: f.autoRollback,
          probe_address: f.probeAddress,
          timeout_s: Math.round(timeoutMinutes * 60),
          console_success_patterns: consolePatterns,
          use_advisor: f.useAdvisor,
          app_probes: appProbes.probes,
        },
        network_cutover: cutoverBody(f.cutover, f.vmIds),
      },
    };
  };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const { errors: found, body } = validate();
    setErrors(found);
    if (!body) {
      focusAfterRender(() => summaryRef.current);
      return;
    }
    if (plan) {
      // only what the operator changed: compare with the body the untouched form produces, so rounding
      // and fields the form does not show never count as changes (and never touch approver-only policy)
      const baseline = (validate(formFromPlan(plan)).body ?? {}) as Record<string, unknown>;
      const changes = Object.fromEntries(Object.entries(body).filter(([key, value]) => stable(value) !== stable(baseline[key])));
      if (Object.keys(changes).length === 0) {
        onClose();
        return;
      }
      patch.mutate(changes as PlanPatch, {
        onSuccess: () => {
          onSaved?.();
          onClose();
        },
      });
      return;
    }
    create.mutate(body, {
      onSuccess: (created) => {
        // Remove the draft blocker before navigating to the successfully created plan.
        flushSync(onClose);
        navigate(`/plans/${created.id}`);
      },
    });
  };

  const errorEntries = Object.entries(errors) as Array<[FieldKey, string]>;
  const targetFor: Record<FieldKey, string> = {
    name: id('name'),
    source: id('source'),
    destination: id('destination'),
    vms: id('vms'),
    slo: id('slo'),
    window: id('window-start'),
    networks: id('networks'),
    flavors: id('flavors'),
    volumeTypes: id('volume-types'),
    projects: id('projects'),
    timeout: id('timeout'),
    link: id('link'),
    threshold: id('threshold'),
    passes: id('passes'),
    keepWarm: id('keep-warm'),
    finalizeReminder: id('finalize-reminder'),
    scan: id('scan'),
    parallel: id('parallel'),
    changeRate: id('changeRate'),
    aggregateScan: id('aggregateScan'),
    shutdown: id('shutdown'),
    snapshot: id('snapshot'),
    create: id('create'),
    boot: id('boot'),
    ports: id('ports'),
    windowsPorts: id('windows-ports'),
    appProbes: id('app-probes'),
    cutover: id('cutover'),
    handover: handoverTypes.length ? id(`handover-${handoverTypes[0]}`) : id('handover'),
  };
  const advancedHasErrors = ['keepWarm', 'finalizeReminder', 'window', 'networks', 'flavors', 'volumeTypes', 'projects', 'timeout', 'link', 'threshold', 'passes', 'scan', 'parallel', 'changeRate', 'aggregateScan', 'shutdown', 'snapshot', 'create', 'boot', 'ports', 'windowsPorts', 'appProbes', 'handover', 'cutover'].some((k) => k in errors);
  const navigationGuard = <UnsavedChangesGuard dirty={open && (saving.isPending || stable({ ...form, vmIds: [...form.vmIds].sort() }) !== baseline)} pending={saving.isPending} />;
  const close = () => {
    if (stable({ ...form, vmIds: [...form.vmIds].sort() }) !== baseline) setDiscarding(true);
    else onClose();
  };
  if (discarding) {
    return (
      <>
        {navigationGuard}
        <ConfirmDialog
          open={open}
          title="Discard unsaved plan changes?"
          description="Your changes have not been saved. Discard them or return to editing."
          confirmLabel="Discard changes"
          cancelLabel="Keep editing"
          tone="danger"
          returnFocusRef={returnFocusRef}
          onConfirm={() => { setDiscarding(false); onClose(); }}
          onCancel={() => setDiscarding(false)}
        />
      </>
    );
  }

  return (
    <Modal open={open} onClose={close} labelledBy={titleId} size="lg" dismissible={!saving.isPending} initialFocusRef={nameRef} returnFocusRef={returnFocusRef}>
      {navigationGuard}
      <form onSubmit={submit} noValidate className="flex min-h-0 flex-col">
        <div className="border-b border-border px-5 py-4">
          <h2 id={titleId} className="text-lg font-semibold text-foreground">
            {plan ? 'Edit plan' : 'New migration plan'}
          </h2>
          <p className="text-sm text-muted-foreground">
            {!plan
              ? 'Creates a draft. Validate it next to get findings and downtime estimates.'
              : plan.status === 'validated'
                ? 'Saving returns the plan to draft: validate it again before starting.'
                : 'Only the settings you change are saved.'}
          </p>
        </div>

        {/* the body scrolls between the title and the actions: they never cover the focused control (SDD §16) */}
        <div className="relative flex min-h-0 flex-col gap-6 overflow-y-auto px-5 py-4">
          {errorEntries.length > 0 && (
            <div ref={summaryRef} tabIndex={-1} role="alert" aria-labelledby={id('summary')} className="rounded-md border border-status-danger/40 bg-status-danger/10 p-3 outline-hidden">
              <p id={id('summary')} className="flex items-center gap-2 font-medium text-foreground">
                <CircleAlert aria-hidden className="size-4 text-status-danger" />
                Fix {errorEntries.length} problem{errorEntries.length === 1 ? '' : 's'} to {plan ? 'save' : 'create'} the plan
              </p>
              <ul className="mt-1 list-disc pl-6 text-sm">
                {errorEntries.map(([key, message]) => (
                  <li key={key}>
                    <a
                      href={`#${targetFor[key]}`}
                      className="inline-block py-1 text-foreground underline underline-offset-4"
                      onClick={(e) => {
                        e.preventDefault();
                        if (advancedHasErrors) (document.getElementById(id('advanced')) as HTMLDetailsElement | null)?.setAttribute('open', '');
                        document.getElementById(targetFor[key])?.focus();
                      }}
                    >
                      {message}
                    </a>
                  </li>
                ))}
              </ul>
            </div>
          )}

          <Fieldset legend="Plan">
            <TextField ref={nameRef} id={id('name')} label="Name" required maxLength={PLAN_NAME_MAX} value={form.name} onChange={(e) => set('name', e.target.value)} error={errors.name} autoComplete="off" />
            <TextAreaField id={id('description')} label="Description" maxLength={PLAN_DESCRIPTION_MAX} value={form.description} onChange={(e) => set('description', e.target.value)} rows={2} />
          </Fieldset>

          <Fieldset legend="Clouds">
            {providers.error && <ErrorBanner error={providers.error} title="Providers are unavailable" onRetry={() => void providers.refetch()} />}
            <div className="grid gap-3 sm:grid-cols-2">
              <SelectField
                id={id('source')}
                label="Source provider"
                required
                value={form.sourceId}
                onChange={(e) => setForm((f) => ({ ...f, sourceId: e.target.value, sourceProject: '', vmIds: new Set(), defaultStrategy: 'auto', overrides: {}, gpuMappings: {} }))}
                disabled={editing}
                hint={editing ? 'The source of an existing plan stays the same; create a new plan for another source.' : undefined}
                error={errors.source}
                options={[
                  { value: '', label: 'Choose a source…' },
                  ...sources.map((p) => ({ value: p.id, label: `${providerLabel(p)} · ${providerStatusMeta(p.status).label}` })),
                ]}
              />
              <SelectField
                id={id('destination')}
                label="Destination provider"
                required
                value={form.destinationId}
                onChange={(e) => setForm((f) => ({ ...f, destinationId: e.target.value, destinationProject: '' }))}
                disabled={destinationLocked}
                hint={destinationLocked ? destinationReason : undefined}
                error={errors.destination}
                options={[
                  { value: '', label: 'Choose a destination…' },
                  ...destinations.map((p) => ({ value: p.id, label: `${providerLabel(p)} · ${providerStatusMeta(p.status).label}` })),
                ]}
              />
            </div>
            {source && source.kind !== 'vmware' && (
              // the plan's project pair, for an OpenStack or RHOSO source alone (SDD §16, §27.4, §27.9)
              <div role="group" aria-labelledby={id('projects-heading')} className="flex min-w-0 flex-col gap-2">
                <h3 id={id('projects-heading')} className="text-sm font-medium text-foreground">
                  Project pair
                </h3>
                <p id={id('projects-hint')} className="text-xs text-muted-foreground">
                  The plan&apos;s steps act in each project with its credential. An admin adds project credentials on the Providers page.
                </p>
                {/* a row each: a project's name with its 32-digit id needs the width (screenshot critique) */}
                <div className="grid gap-3">
                  <SelectField
                    id={id('source-project')}
                    label="Source project"
                    value={form.sourceProject}
                    // another project offers other VMs: the selection and the per-VM strategies go, as for another source
                    onChange={(e) => setForm((f) => ({ ...f, sourceProject: e.target.value, vmIds: new Set(), overrides: {} }))}
                    disabled={destinationLocked}
                    hint={destinationLocked ? destinationReason : undefined}
                    options={projectOptions(source, form.sourceProject)}
                  />
                  <SelectField
                    id={id('destination-project')}
                    label="Destination project"
                    value={form.destinationProject}
                    onChange={(e) => set('destinationProject', e.target.value)}
                    disabled={destinationLocked || !destination}
                    hint={destinationLocked ? destinationReason : !destination ? 'Choose the destination first.' : undefined}
                    options={destination ? projectOptions(destination, form.destinationProject) : [{ value: '', label: "Its own credential's project" }]}
                  />
                </div>
              </div>
            )}
          </Fieldset>

          <fieldset className="flex min-w-0 flex-col gap-2" aria-describedby={errors.vms ? id('vms-error') : undefined}>
            <legend id={id('vms')} tabIndex={-1} className="mb-1 text-xs font-semibold uppercase tracking-wide text-muted-foreground outline-hidden">
              VMs <span aria-hidden className="text-status-danger">*</span>
            </legend>
            {errors.vms && (
              <p id={id('vms-error')} className="field-error">
                <CircleAlert aria-hidden className="size-3.5" />
                {errors.vms}
              </p>
            )}
            {!form.sourceId && <p className="text-sm text-muted-foreground">Choose a source provider to list its VMs.</p>}
            {form.sourceId && inventory.isPending && <LoadingBlock label="Reading the source inventory…" rows={3} />}
            {inventory.error && <ErrorBanner error={inventory.error} title="Cannot read the source inventory" onRetry={() => void inventory.refetch()} />}
            {source && vms.length > 0 && (
              <VmTable
                key={form.sourceId}
                vms={vms}
                providerKind={source.kind}
                selected={form.vmIds}
                onSelectedChange={(next) => set('vmIds', next)}
                caption={`VMs on ${providerLabel(source)}`}
                pageSize={25}
                holders={holders}
              />
            )}
            {form.vmIds.size > 0 && (plansUnknown || migrationsUnknown) && (
              <ErrorBanner
                error={plansUnknown ? plans.error : migrations.error}
                title="Cannot check whether another plan holds the selected VMs"
                onRetry={() => {
                  if (plansUnknown) void plans.refetch();
                  if (migrationsUnknown) void migrations.refetch();
                }}
              />
            )}
            {gone.length > 0 && (
              <div role="group" aria-labelledby={id('gone')} className="flex gap-2 rounded-md border border-status-warning/40 bg-status-warning/10 p-3 text-sm">
                <TriangleAlert aria-hidden className="mt-0.5 size-4 shrink-0 text-status-warning" />
                <div className="min-w-0 flex-1">
                  <p id={id('gone')} className="font-medium text-foreground">
                    {gone.length === 1 ? 'A selected VM is' : `${gone.length} selected VMs are`} no longer in the source: validation cannot
                    reach {gone.length === 1 ? 'it' : 'them'}
                  </p>
                  <ul className="mt-2 flex flex-col gap-1">
                    {gone.map((vmId) => (
                      <li key={vmId} className="flex min-w-0 items-center justify-between gap-2">
                        <code className="min-w-0 break-all text-muted-foreground">{vmId}</code>
                        <Button size="sm" aria-label={`Remove ${vmId} from the plan`} onClick={() => removeGone(vmId)}>
                          Remove
                        </Button>
                      </li>
                    ))}
                  </ul>
                </div>
              </div>
            )}
            {/* a live region already in the form: one inserted together with its text is not reliably read (SDD §16) */}
            <div role="status" aria-labelledby={id('held')} className="empty:-mt-2">
              {held.size > 0 && (
                <div className="flex gap-2 rounded-md border border-status-warning/40 bg-status-warning/10 p-3 text-sm">
                  <TriangleAlert aria-hidden className="mt-0.5 size-4 shrink-0 text-status-warning" />
                  <div className="min-w-0">
                    <p id={id('held')} className="font-medium text-foreground">
                      Another plan holds {held.size === 1 ? 'a selected VM' : `${held.size} selected VMs`}: validation refuses {held.size === 1 ? 'it' : 'them'}
                    </p>
                    <ul className="mt-1 text-muted-foreground">
                      {[...held.values()].flat().map((holder) => (
                        <li key={holder}>{holder}</li>
                      ))}
                    </ul>
                    <p className="mt-1 text-muted-foreground">Finish, roll back or cancel the migration in that plan, or leave the VM out.</p>
                  </div>
                </div>
              )}
            </div>
          </fieldset>

          {source && gpuVms.length > 0 && (
            <GpuMappings
              idFor={id}
              sourceKind={source.kind}
              vms={gpuVms}
              offered={offered}
              mappings={form.gpuMappings}
              onChange={(key, flavor) =>
                // own keys, never an assignment: a key named "__proto__" is a mapping like any other (review RV23-01)
                setForm((f) => ({
                  ...f,
                  gpuMappings: Object.fromEntries([...Object.entries(f.gpuMappings).filter(([k]) => k !== key), ...(flavor ? [[key, flavor] as const] : [])]),
                }))
              }
              flavorMappings={parseMappings(form.flavors)}
              onEditFlavorMappings={editFlavorMappings}
            />
          )}

          <Fieldset legend="Strategy and downtime">
            <div className="grid gap-3 sm:grid-cols-3">
              <SelectField
                id={id('strategy')}
                label="Default strategy"
                value={form.defaultStrategy}
                onChange={(e) => set('defaultStrategy', e.target.value as Strategy | 'auto')}
                hint="Auto picks the eligible strategy per VM."
                options={[{ value: 'auto', label: 'Auto' }, ...strategiesFor(source?.kind).map((s) => ({ value: s, label: STRATEGY_LABELS[s] }))]}
              />
              <SelectField
                id={id('policy')}
                label="Selection policy"
                value={form.policy}
                onChange={(e) => set('policy', e.target.value as SelectionPolicy)}
                options={[
                  { value: 'min_downtime', label: 'Minimum downtime' },
                  { value: 'simplest_meeting_slo', label: 'Simplest meeting the SLO' },
                ]}
              />
              <TextField
                id={id('slo')}
                label="Downtime SLO (minutes)"
                type="number"
                inputMode="decimal"
                min={0}
                step="any"
                required
                value={form.sloMinutes}
                onChange={(e) => set('sloMinutes', e.target.value)}
                error={errors.slo}
              />
            </div>
            <fieldset className="flex min-w-0 flex-col gap-2">
              <legend id={id('overrides')} tabIndex={-1} className="mb-1 text-sm font-medium text-foreground outline-hidden">
                Per-VM strategy
              </legend>
              <p className="field-hint mt-0">
                Overrides the default for one VM. An override that is not eligible for the VM is ignored at validation, and the
                migration says why.
              </p>
              {overrideRows.length > 0 && (
                <ul className="flex flex-col gap-2">
                  {overrideRows.map(([vmId, strategy]) => (
                    <li key={vmId} className="flex flex-wrap items-end gap-2">
                      <SelectField
                        id={id(`override-${vmId}`)}
                        label={`Strategy for ${vmName(vmId)}`}
                        className="min-w-48 flex-1"
                        value={strategy}
                        onChange={(e) => set('overrides', { ...form.overrides, [vmId]: e.target.value as Strategy })}
                        options={strategyOptions}
                      />
                      <Button type="button" variant="ghost" aria-label={`Remove the override for ${vmName(vmId)}`} onClick={() => removeOverride(vmId)}>
                        Remove
                      </Button>
                    </li>
                  ))}
                </ul>
              )}
              <div className="flex flex-wrap items-end gap-2">
                <SelectField
                  id={id('override-vm')}
                  label="VM"
                  className="min-w-48 flex-1"
                  value={pendingVm}
                  onChange={(e) => setPendingVm(e.target.value)}
                  disabled={overrideCandidates.length === 0}
                  options={[
                    { value: '', label: form.vmIds.size === 0 ? 'Select VMs above first' : overrideCandidates.length ? 'Choose a selected VM' : 'Every selected VM has an override' },
                    ...overrideCandidates.map((vmId) => ({ value: vmId, label: vmName(vmId) })),
                  ]}
                />
                <SelectField
                  id={id('override-strategy')}
                  label="Override strategy"
                  className="min-w-48 flex-1"
                  value={pendingStrategy}
                  onChange={(e) => setPendingStrategy(e.target.value)}
                  options={[{ value: '', label: 'Choose a strategy' }, ...strategyOptions]}
                />
                <Button
                  type="button"
                  onClick={addOverride}
                  disabledReason={!pendingVm ? 'Choose a selected VM first.' : !pendingStrategy ? 'Choose the strategy for this VM first.' : null}
                >
                  Add override
                </Button>
              </div>
            </fieldset>
            <div className="grid gap-x-4 sm:grid-cols-2">
              <Checkbox
                checked={form.requireApproval}
                onChange={(v) => set('requireApproval', v)}
                label="Require approval"
                hint="An approver must approve every cutover."
                disabled={!canSetPolicy}
                describedBy={canSetPolicy ? undefined : id('policy-reason')}
              />
              <Checkbox
                checked={form.requireDistinctApprover}
                onChange={(v) => set('requireDistinctApprover', v)}
                label="Require a distinct approver"
                hint={form.requireApproval ? 'The approver who requests a cutover cannot approve it.' : 'Applies when approval is required.'}
                disabled={!canSetPolicy || !form.requireApproval}
                describedBy={canSetPolicy ? undefined : id('policy-reason')}
              />
              <Checkbox
                checked={form.autoCutover}
                onChange={(v) => set('autoCutover', v)}
                label="Automatic cutover"
                hint="Cut over as soon as the gate opens, without a request."
                disabled={!canSetPolicy}
                describedBy={canSetPolicy ? undefined : id('policy-reason')}
              />
            </div>
            {!canSetPolicy && (
              <p id={id('policy-reason')} className="field-hint -mt-2">
                Changing the approval policy requires the approver role.
              </p>
            )}
          </Fieldset>

          <details id={id('advanced')} className="rounded-md border border-border px-3 py-2" open={advancedHasErrors || undefined}>
            <summary className="flex min-h-9 cursor-pointer items-center text-sm font-medium text-foreground">
              {extentTracking
                ? 'Advanced: window, mappings, sync, pre-staging, verification, storage handover, network cut-over and changed-extent tracking'
                : 'Advanced: window, mappings, sync, pre-staging, verification, storage handover and network cut-over'}
            </summary>
            <div className="mt-3 flex flex-col gap-4 pb-2">
              <div className="grid gap-3 sm:grid-cols-2">
                <TextField
                  id={id('window-start')}
                  label="Cutover window start"
                  type="datetime-local"
                  value={form.windowStart}
                  onChange={(e) => set('windowStart', e.target.value)}
                  error={errors.window}
                  hint={canSetPolicy ? 'Local time; leave empty for any time.' : undefined}
                  disabled={!canSetPolicy}
                  {...readOnlyReason(canSetPolicy, id('window-reason'))}
                />
                <TextField
                  id={id('window-end')}
                  label="Cutover window end"
                  type="datetime-local"
                  value={form.windowEnd}
                  onChange={(e) => set('windowEnd', e.target.value)}
                  disabled={!canSetPolicy}
                  {...readOnlyReason(canSetPolicy, id('window-reason'))}
                />
              </div>
              {!canSetPolicy && (
                <p id={id('window-reason')} className="field-hint -mt-2">
                  Changing the cutover window requires the approver role.
                </p>
              )}
              <div className="grid gap-3 sm:grid-cols-2">
                <TextAreaField id={id('networks')} label="Network mappings" rows={3} placeholder="tenant-net = tenant-net-ovn" value={form.networks} onChange={(e) => set('networks', e.target.value)} error={errors.networks} />
                <TextAreaField
                  id={id('flavors')}
                  label="Flavor mappings"
                  aside={gpuFlavorHint ? <TechPreviewBadge /> : undefined}
                  rows={3}
                  placeholder="m1.xlarge = m2.xlarge"
                  value={form.flavors}
                  onChange={(e) => set('flavors', e.target.value)}
                  error={errors.flavors}
                  hint={gpuFlavorHint}
                />
                <TextAreaField id={id('volume-types')} label="Volume type mappings" rows={3} placeholder="tripleo-ceph = ceph-ssd" value={form.volumeTypes} onChange={(e) => set('volumeTypes', e.target.value)} error={errors.volumeTypes} />
                <TextAreaField
                  id={id('projects')}
                  label="Project mappings"
                  rows={3}
                  placeholder="finance = finance-prod"
                  value={form.projects}
                  onChange={(e) => set('projects', e.target.value)}
                  error={errors.projects}
                  hint="Source project = destination project; unmapped projects keep their name."
                />
              </div>
              <div className="grid gap-3 sm:grid-cols-2">
                <TextField id={id('link')} label="Link bandwidth (MiB/s)" type="number" inputMode="decimal" min={0} step="any" value={form.linkMiBps} onChange={(e) => set('linkMiBps', e.target.value)} error={errors.link} />
                <TextField id={id('threshold')} label="Convergence threshold (GiB)" type="number" inputMode="decimal" min={0} step="any" value={form.thresholdGiB} onChange={(e) => set('thresholdGiB', e.target.value)} error={errors.threshold} />
                <TextField id={id('passes')} label="Max sync passes" type="number" inputMode="numeric" min={1} value={form.maxPasses} onChange={(e) => set('maxPasses', e.target.value)} error={errors.passes} />
                <TextField
                  id={id('keep-warm')}
                  label="Keep-warm interval (minutes)"
                  type="number"
                  inputMode="decimal"
                  min={1}
                  step="any"
                  value={form.keepWarmMinutes}
                  onChange={(e) => set('keepWarmMinutes', e.target.value)}
                  error={errors.keepWarm}
                  hint="While a warm migration waits for its cutover, a delta pass runs when the last one is older than this"
                />
              </div>
              <div className="grid gap-3 sm:grid-cols-2">
                <TextField
                  id={id('scan')}
                  label="Scan rate per disk stream (MiB/s, optional)"
                  type="number"
                  inputMode="decimal"
                  min={0}
                  step="any"
                  placeholder="500 (planning default)"
                  value={form.scanMiBps}
                  onChange={(e) => set('scanMiBps', e.target.value)}
                  error={errors.scan}
                  hint="Measured with bench_blocksync on the conversion host flavor; delta passes recalibrate it per VM"
                />
                <TextField
                  id={id('parallel')}
                  label="Disks scanned in parallel (optional)"
                  type="number"
                  inputMode="numeric"
                  min={1}
                  placeholder="4 (planning default)"
                  value={form.parallelDisks}
                  onChange={(e) => set('parallelDisks', e.target.value)}
                  error={errors.parallel}
                />
              </div>
              <div className="grid gap-3 sm:grid-cols-2">
                <TextField
                  id={id('changeRate')}
                  label="Guest write rate (MiB/s, optional)"
                  type="number"
                  inputMode="decimal"
                  min={0}
                  step="any"
                  placeholder="2 (planning default)"
                  value={form.changeMiBps}
                  onChange={(e) => set('changeMiBps', e.target.value)}
                  error={errors.changeRate}
                  hint="How fast the guests change their disks: it decides how many warm passes an estimate needs"
                />
                <TextField
                  id={id('aggregateScan')}
                  label="Aggregate scan cap (MiB/s, optional)"
                  type="number"
                  inputMode="decimal"
                  min={0}
                  step="any"
                  placeholder="Scan rate × disks (planning default)"
                  value={form.aggregateScanMiBps}
                  onChange={(e) => set('aggregateScanMiBps', e.target.value)}
                  error={errors.aggregateScan}
                  hint="The conversion host's storage ceiling for all disk streams together, e.g. about 1190 behind 10 GbE"
                />
              </div>
              <Fieldset legend="Measured step times">
                <p className="-mt-2 text-xs text-muted-foreground">
                  Durations seen on your first migrations replace the planning defaults in every estimate of this plan.
                </p>
                <div className="grid gap-3 sm:grid-cols-2">
                  {STEP_TIMES.map(({ key, field, label, planning }) => (
                    <TextField
                      key={key}
                      id={id(field)}
                      label={`${label} (s, optional)`}
                      type="number"
                      inputMode="decimal"
                      min={0}
                      step="any"
                      placeholder={`${planning} (planning default)`}
                      value={form.stepTimes[key]}
                      onChange={(e) => set('stepTimes', { ...form.stepTimes, [key]: e.target.value })}
                      error={errors[field]}
                    />
                  ))}
                </div>
              </Fieldset>
              <Fieldset legend="Pre-staged at the destination">
                <p id={id('prestage-note')} className="-mt-2 text-xs text-muted-foreground">
                  {source?.kind === 'vmware'
                    ? 'VMware sources pre-stage nothing: the migration kit prepares its own conversion host.'
                    : 'Created on the destination before the first migration, in this order. Without networks, an unmapped network blocks the plan.'}
                </p>
                <div className="grid sm:grid-cols-3">
                  {DEFAULT_PRESTAGE.map((resource) => (
                    <Checkbox
                      key={resource}
                      label={PRESTAGE_LABEL[resource] ?? resource}
                      checked={form.prestage.includes(resource)}
                      disabled={source?.kind === 'vmware'}
                      describedBy={id('prestage-note')}
                      onChange={(on) => set('prestage', on ? [...form.prestage, resource] : form.prestage.filter((r) => r !== resource))}
                    />
                  ))}
                </div>
                {OPTIONAL_PRESTAGE.map((resource) => (
                  <div key={resource}>
                    <Checkbox
                      label={PRESTAGE_LABEL[resource] ?? resource}
                      checked={form.prestage.includes(resource)}
                      disabled={source?.kind === 'vmware'}
                      describedBy={id(`prestage-${resource}-note`)}
                      onChange={(on) => set('prestage', on ? [...form.prestage, resource] : form.prestage.filter((r) => r !== resource))}
                    />
                    <p id={id(`prestage-${resource}-note`)} className="pl-7 text-xs text-muted-foreground">
                      {OPTIONAL_PRESTAGE_NOTE[resource]}
                    </p>
                  </div>
                ))}
                {plan && plan.prestage_resources.some((r) => !isOfferedPrestage(r)) && (
                  <p className="text-xs text-muted-foreground">
                    Also pre-staged: {plan.prestage_resources.filter((r) => !isOfferedPrestage(r)).join(', ')} (set through the API; kept).
                  </p>
                )}
              </Fieldset>
              <Fieldset legend="Ports">
                <div>
                  <Checkbox
                    label="Keep MAC addresses and every fixed IP"
                    checked={form.keepPorts}
                    disabled={source?.kind === 'vmware'}
                    describedBy={id('ports-note')}
                    onChange={(on) => set('keepPorts', on)}
                  />
                  <p id={id('ports-note')} className="pl-7 text-xs text-muted-foreground">
                    {source?.kind === 'vmware'
                      ? 'VMware sources ignore this: the migration kit recreates the NICs.'
                      : 'Off by default. Cold, warm and storage handover migrations recreate each port through Neutron with its MAC address, all its fixed IPs and its security groups, instead of one fixed IP and a new MAC. The ports then outlive their server: delete them with it.'}
                  </p>
                </div>
              </Fieldset>
              {source?.kind !== 'vmware' && (
                <Fieldset legend="Changed-extent tracking">
                  <div>
                    <Checkbox
                      label="Track changed extents on the source Ceph cluster"
                      checked={extentTracking}
                      describedBy={id('extents-note')}
                      onChange={(on) => set('extentTracking', on)}
                    />
                    <p id={id('extents-note')} className="pl-7 text-xs text-muted-foreground">
                      On by default when the source provider's Ceph access and key are stored. The warm passes diff Cinder's pass snapshots with rbd diff on the source cluster, and the final pass copies only what changed, so the
                      downtime loses its scan. Needs the source provider's Ceph access and key; a disk that cannot use extents scans in full, as today.
                    </p>
                  </div>
                </Fieldset>
              )}
              <div className="grid gap-3 sm:grid-cols-2">
                <TextField id={id('ports')} label="Verification TCP ports" value={form.tcpPorts} onChange={(e) => set('tcpPorts', e.target.value)} error={errors.ports} hint="Linux and other guests. Comma separated, e.g. 22, 443." />
                <TextField
                  id={id('windows-ports')}
                  label="Windows verification TCP ports"
                  value={form.windowsTcpPorts}
                  onChange={(e) => set('windowsTcpPorts', e.target.value)}
                  error={errors.windowsPorts}
                  hint="RDP 3389 or WinRM 5985. Windows guests skip the console check."
                />
                {outsideEgress.length > 0 && (
                  <p className={cn('text-xs sm:col-span-2', TONE_CLASSES.warning.text)}>
                    On Kubernetes and OpenShift the control plane's NetworkPolicy opens TCP {listPorts(EGRESS_OPEN_TCP_PORTS)} for the verification: TCP{' '}
                    {listPorts(outsideEgress)}{' '}
                    {outsideEgress.length === 1
                      ? 'needs an egress rule of its own, or its check times out and fails the verification.'
                      : 'need an egress rule of their own, or their checks time out and fail the verification.'}
                  </p>
                )}
                <Checkbox checked={form.autoRollback} onChange={(v) => set('autoRollback', v)} label="Roll back automatically" hint="When verification fails after the source was stopped." />
                <TextField
                  id={id('finalize-reminder')}
                  label="Finalize reminder (hours)"
                  type="number"
                  inputMode="numeric"
                  min={1}
                  step={1}
                  value={form.finalizeWarningH}
                  onChange={(e) => set('finalizeWarningH', e.target.value)}
                  error={errors.finalizeReminder}
                  hint="A verified VM waiting longer than this for finalize is flagged: finalize it or roll it back."
                />
              </div>
              <ProbeListEditor
                id={id('app-probes')}
                legend="Application probes of every VM"
                drafts={form.appProbes}
                onChange={(drafts) => set('appProbes', drafts)}
                hint="Checked after the boot: a refused port or a wrong HTTP status fails the verification, an address the control plane cannot reach asks for review. A VM's own probes, set on its migration page, replace these."
                error={errors.appProbes}
              />
              <div className="grid gap-3 sm:grid-cols-2">
                <SelectField
                  id={id('probe')}
                  label="Probe address"
                  value={form.probeAddress}
                  onChange={(e) => set('probeAddress', e.target.value as FormState['probeAddress'])}
                  hint="Where the TCP probes connect on the destination server."
                  options={[
                    { value: 'fixed', label: 'Fixed IP' },
                    { value: 'floating', label: 'Floating IP' },
                  ]}
                />
                <TextField
                  id={id('timeout')}
                  label="Verification timeout (minutes)"
                  type="number"
                  inputMode="decimal"
                  min={0}
                  step="any"
                  value={form.timeoutMinutes}
                  onChange={(e) => set('timeoutMinutes', e.target.value)}
                  error={errors.timeout}
                  hint="How long the checks keep trying; 0 checks once."
                />
                <TextAreaField
                  id={id('console')}
                  label="Console success patterns"
                  rows={3}
                  value={form.consolePatterns}
                  onChange={(e) => set('consolePatterns', e.target.value)}
                  hint="One regular expression per line; a Linux guest passes when one matches its last 200 console lines."
                />
                <Checkbox
                  checked={form.useAdvisor}
                  onChange={(v) => set('useAdvisor', v)}
                  label="Advisor reviews the verification"
                  hint="The advisor may flag a passed verification for a human; it never changes the result."
                />
              </div>
              {source?.kind !== 'vmware' && (
                <Fieldset legend="Storage handover">
                  <input id={id('handover')} type="hidden" />
                  <Checkbox
                    checked={form.handoverEnabled}
                    onChange={(v) => set('handoverEnabled', v)}
                    label="Hand volumes over without copying"
                    hint="The destination takes over the volumes where they are (Cinder unmanage and manage). Both clouds need admin rights and must reach the same Ceph pool or NetApp ONTAP SVM."
                  />
                  {form.handoverEnabled &&
                    (handoverTypes.length === 0 ? (
                      <p className="text-sm text-muted-foreground">Select VMs with Cinder volumes to map their volume types.</p>
                    ) : (
                      <div className="grid gap-3 sm:grid-cols-2">
                        {handoverTypes.map((type, index) => {
                          const family = typeFamilies.get(type) ?? null;
                          const targets = targetsFor(type);
                          const where = landing(type);
                          const hint = where.pools.length
                            ? `Lands on ${where.pools.join(', ')}`
                            : editing && !chosenTarget(type)
                              ? 'Not mapped: VMs with this volume type are not eligible for storage handover.'
                            : targets.length === 0
                              ? 'The destination reports no compatible backend.'
                              : family === 'netapp_nfs' || family === 'netapp_block'
                                ? 'The export or FlexVol is matched per volume.'
                                : undefined;
                          return (
                            <SelectField
                              key={type}
                              id={id(`handover-${type}`)}
                              label={`${type}${family ? ` on ${FAMILY_LABELS[family]}` : ''}`}
                              value={chosenTarget(type)}
                              onChange={(e) => set('handoverMap', { ...form.handoverMap, [type]: e.target.value })}
                              options={[{ value: '', label: 'Choose a destination backend' }, ...targets.map((t) => ({ value: t, label: t }))]}
                              hint={hint}
                              error={index === 0 ? errors.handover : undefined}
                            />
                          );
                        })}
                      </div>
                    ))}
                </Fieldset>
              )}
              <NetworkCutoverSection
                id={id('cutover')}
                value={form.cutover}
                onChange={(cutover) => set('cutover', cutover)}
                vms={selectedVms}
                error={errors.cutover}
              />
            </div>
          </details>

          {saving.error && <ErrorBanner error={saving.error} title={plan ? 'The plan was not saved' : 'The plan was not created'} reveal />}
        </div>

        <div className="flex flex-col-reverse gap-2 border-t border-border bg-card px-5 py-3 sm:flex-row sm:justify-end">
          <Button size="lg" onClick={close} disabledReason={saving.isPending ? 'Wait for the request to finish.' : null}>
            Cancel
          </Button>
          <Button size="lg" type="submit" variant="primary" loading={saving.isPending}>
            {plan ? 'Save changes' : `Create plan${form.vmIds.size ? ` with ${form.vmIds.size} VM${form.vmIds.size === 1 ? '' : 's'}` : ''}`}
          </Button>
        </div>
      </form>
    </Modal>
  );
}
