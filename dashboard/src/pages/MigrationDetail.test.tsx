import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Route, Routes, useNavigate } from 'react-router-dom';
import { describe, expect, it } from 'vitest';
import { queryKeys } from '../api/hooks';
import type { MockServer } from '../api/mock';
import type { DestinationInventory, Migration, Plan, PlanCreate } from '../api/types';
import { STRATEGY_LABELS, TONE_CLASSES } from '../lib/status';
import { createTestClient, createTestServer, renderWithApp } from '../test/utils';
import MigrationDetail from './MigrationDetail';

function renderMigration(id: string) {
  return renderWithApp(<MigrationDetail />, { route: `/migrations/${id}`, path: '/migrations/:migrationId', token: 'viewer' });
}

/** The migration of a new plan of `vmId`, validated: its findings are the mock's pre-flight's, as the API's (SDD §22.5). */
async function validatedMigration(server: MockServer, plan: Partial<PlanCreate> & Pick<PlanCreate, 'source_provider_id' | 'vm_ids'>): Promise<Migration> {
  const client = createTestClient(server, 'admin');
  const created = await client.post<Plan>('/plans', { name: 'GPU plan', destination_provider_id: 'rhoso-prod', ...plan });
  await client.post(`/plans/${created.id}/validate`);
  return server.migrations.find((m) => m.plan_id === created.id)!;
}

/** The VMware source's MIG-backed vGPU VM, its key mapped to the destination's MIG flavor (SDD §22.4, §22.10). */
/**
 * A VM of a plan into RHOSO 18.0 whose network a person may still change: the draft lab plan's master. The analytics
 * plan, whose storage handover RHOSO refuses, goes into DC3 since lab finding #29 (SDD §6.6).
 */
function rhosoMigration(server: MockServer): Migration {
  const m = server.migrations.find((x) => x.id === 'mig-c3d5e7f980')!;
  expect(server.plans.find((p) => p.id === m.plan_id)!.destination_provider_id).toBe('rhoso-prod');
  return m;
}

function migVm(server: MockServer): Promise<Migration> {
  return validatedMigration(server, {
    source_provider_id: 'vcenter-hq',
    vm_ids: ['vm-5008'],
    default_strategy: 'vmware_cold',
    mappings: { networks: { 'VM Network ERP': 'erp-net' }, flavors: {}, volume_types: {}, projects: {}, gpus: { 'grid_a100-3-20c': 'g1.a100-3-20c' } },
  });
}

describe('MigrationDetail', () => {
  it("shows the GPU panel with the VM's GPUs, its GPU flavor and the mapping that chose it", async () => {
    const server = createTestServer();
    const m = await migVm(server);
    const { unmount } = renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const panel = await screen.findByRole('region', { name: /^GPU/ });
    const row = (term: string) => within(panel).getByText(term, { selector: 'dt' }).nextElementSibling as HTMLElement;
    expect(row('GPUs')).toHaveTextContent('vGPU grid_a100-3-20c');
    // the plan names it, never a match (SDD §22.4): a VMware VM by its GPU key's mapping
    await waitFor(() => expect(row('GPU flavor')).toHaveTextContent('g1.a100-3-20c, by the GPU mapping grid_a100-3-20c → g1.a100-3-20c'));
    // the profile its destination declares for it (SDD §22.3)
    expect(row('Declared profiles')).toHaveTextContent('g1.a100-3-20c gives A100-3-20C, declared by RHOSO 18.0 — Production');
    // the validation applied the mapping and found room; no verification yet
    expect(row('Capacity')).toHaveTextContent('The validation found room for its GPU flavor.');
    expect(row('GPU checks')).toHaveTextContent('Not verified yet: the verification checks its GPU flavor and allocation after the cutover.');
    unmount();

    // an OpenStack VM's GPU comes with its flavor: its flavor mapping chose it
    const ml = await validatedMigration(server, {
      source_provider_id: 'rhosp17-dc1',
      vm_ids: ['os-1a03'],
      mappings: { networks: {}, flavors: { 'g1.vgpu': 'g1.a100-4c' }, volume_types: {}, projects: {} },
    });
    renderWithApp(<MigrationDetail />, { route: `/migrations/${ml.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const osPanel = await screen.findByRole('region', { name: /^GPU/ });
    const osRow = (term: string) => within(osPanel).getByText(term, { selector: 'dt' }).nextElementSibling as HTMLElement;
    expect(osRow('GPUs')).toHaveTextContent('vGPU · VGPU, CUSTOM_NVIDIA_A100_4C');
    await waitFor(() => expect(osRow('GPU flavor')).toHaveTextContent('g1.a100-4c, by the flavor mapping g1.vgpu → g1.a100-4c'));
  });

  it("shows the capacity findings and the last verification's GPU checks in the GPU panel, and why no mapping applies (SDD §16, §22.8)", async () => {
    const server = createTestServer();
    const m = await migVm(server);
    m.findings.push({
      code: 'DST_GPU_CAPACITY_UNKNOWN',
      severity: 'warning',
      message: 'The GPU capacity of RHOSO 18.0 — Production cannot be read: the read failed (HTTP 503).',
      remediation: null,
      strategies: [],
    });
    m.verification = {
      at: '2026-10-08T12:00:00Z',
      passed: true,
      checks: [
        { name: 'server_active', ok: true, detail: 'status ACTIVE' },
        { name: 'gpu_flavor', ok: true, detail: "flavor 'g1.a100-3-20c' asks for VGPU 1" },
        { name: 'gpu_allocation', ok: true, detail: 'Placement allocation read skipped (HTTP 403)', skipped: true },
      ],
      probes: [],
      warnings: [],
    };
    const { unmount } = renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const panel = await screen.findByRole('region', { name: /^GPU/ });
    const row = (term: string) => within(panel).getByText(term, { selector: 'dt' }).nextElementSibling as HTMLElement;
    expect(row('Capacity')).toHaveTextContent('Warning');
    expect(row('Capacity')).toHaveTextContent('The GPU capacity of RHOSO 18.0 — Production cannot be read: the read failed (HTTP 503).');
    const checks = within(row('GPU checks')).getAllByRole('listitem');
    expect(checks.map((li) => li.textContent)).toEqual([
      "gpu_flavor: passed flavor 'g1.a100-3-20c' asks for VGPU 1",
      'gpu_allocation: skipped Placement allocation read skipped (HTTP 403)',
    ]);
    unmount();
    // a plan that maps no flavor for its key: why none applies, and nothing to check yet
    const plan = server.plans.find((p) => p.id === m.plan_id)!;
    plan.mappings = { ...plan.mappings, gpus: {} };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const unmapped = await screen.findByRole('region', { name: /^GPU/ });
    await waitFor(() =>
      expect(within(unmapped).getByText('GPU flavor', { selector: 'dt' }).nextElementSibling).toHaveTextContent('None: no GPU mapping names grid_a100-3-20c.'),
    );
  });

  it('announces a wait for GPU capacity once when it begins and once when it ends', async () => {
    const server = createTestServer();
    const m = await migVm(server);
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server, live: true });
    const panel = await screen.findByRole('region', { name: /^GPU/ });
    await waitFor(() => expect(server.subscriberCount).toBeGreaterThan(0));
    const region = screen.getByTestId('gpu-wait-announcement');
    // what the region said, each change of its text once
    const said: string[] = [];
    const observer = new MutationObserver(() => {
      const text = region.textContent ?? '';
      if (text && text !== said.at(-1)) said.push(text);
    });
    observer.observe(region, { childList: true, characterData: true, subtree: true });
    const event = (data: Record<string, unknown>) =>
      server.emit({ kind: 'migration.gpu_wait', plan_id: m.plan_id, migration_id: m.id, actor: 'orchestrator', message: `${m.vm.name}: GPU wait`, data });
    const pool = 'VGPU CUSTOM_NVIDIA_A100_3_20C';
    const wait = {
      since: new Date(Date.now() - 5_000).toISOString(),
      checked_at: new Date(Date.now() - 5_000).toISOString(),
      pool,
      needed: 1,
      free: 0,
      reason: "VGPU CUSTOM_NVIDIA_A100_3_20C of RHOSO 18.0 — Production has 0 units free, and flavor 'g1.a100-3-20c' needs 1",
    };
    m.gpu_wait = wait;
    event({ waiting: true, pool, needed: 1, free: 0 });
    expect(await within(panel).findByText(/^Waiting for GPU capacity: 0 free of 1 in VGPU CUSTOM_NVIDIA_A100_3_20C, checked/)).toHaveTextContent(
      /checked .+\. The source VM keeps running\.$/,
    );
    expect(within(panel).getByText(wait.reason)).toBeInTheDocument();
    await waitFor(() => expect(said).toEqual(['dc2-ml-02 waits for GPU capacity: 0 free of 1 in VGPU CUSTOM_NVIDIA_A100_3_20C. The source VM keeps running.']));
    // a later read only updates it: nothing is said again
    m.gpu_wait = { ...wait, checked_at: new Date().toISOString(), free: 1, needed: 2 };
    server.emit({ kind: 'migration.action', plan_id: m.plan_id, migration_id: m.id, actor: 'rina', message: `${m.vm.name}: noted`, data: {} });
    expect(await within(panel).findByText(/^Waiting for GPU capacity: 1 free of 2 in/)).toBeInTheDocument();
    expect(said).toHaveLength(1);
    // the read that finds room ends it, said once more
    m.gpu_wait = null;
    event({ waiting: false, pool, needed: 1, free: 2 });
    await waitFor(() => expect(said).toEqual([said[0], 'dc2-ml-02 no longer waits for GPU capacity.']));
    expect(within(panel).queryByText(/^Waiting for GPU capacity/)).not.toBeInTheDocument();
    observer.disconnect();
  });

  it('says a VM without a GPU of its own found room once its validation ran without a capacity finding (SDD §16, G12 review)', async () => {
    const server = createTestServer();
    // a flavor mapping sends a VM without a GPU to the vGPU flavor: no MAP_GPU_FLAVOR, and room at its validation
    const m = await validatedMigration(server, {
      source_provider_id: 'rhosp17-dc1',
      vm_ids: ['os-0b21'],
      mappings: { networks: {}, flavors: { 'm1.medium': 'g1.a100-4c' }, volume_types: {}, projects: {} },
    });
    expect(m.findings.map((f) => f.code)).not.toContain('MAP_GPU_FLAVOR');
    // its verification checked the flavor's GPU, which shows the panel
    m.verification = { at: '2026-10-08T12:00:00Z', passed: true, checks: [{ name: 'gpu_flavor', ok: true, detail: "flavor 'g1.a100-4c' asks for VGPU 1" }], probes: [], warnings: [] };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const panel = await screen.findByRole('region', { name: /^GPU/ });
    const row = (term: string) => within(panel).getByText(term, { selector: 'dt' }).nextElementSibling as HTMLElement;
    expect(row('GPUs')).toHaveTextContent('None of its own');
    await waitFor(() => expect(row('GPU flavor')).toHaveTextContent('g1.a100-4c, by the flavor mapping m1.medium → g1.a100-4c'));
    expect(row('Capacity')).toHaveTextContent('The validation found room for its GPU flavor.');
  });

  it('announces nothing for a wait already set when its page opened, nor for a later read of it (SDD §16)', async () => {
    const server = createTestServer();
    const m = await migVm(server);
    m.gpu_wait = {
      since: new Date(Date.now() - 60_000).toISOString(),
      checked_at: new Date(Date.now() - 10_000).toISOString(),
      pool: 'VGPU CUSTOM_NVIDIA_A100_3_20C',
      needed: 1,
      free: 0,
      reason: "VGPU CUSTOM_NVIDIA_A100_3_20C of RHOSO 18.0 — Production has 0 units free, and flavor 'g1.a100-3-20c' needs 1",
    };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server, live: true });
    const panel = await screen.findByRole('region', { name: /^GPU/ });
    // the wait shows, and the region already on the page says nothing of it
    expect(await within(panel).findByText(/^Waiting for GPU capacity: 0 free of 1 in/)).toBeInTheDocument();
    const region = screen.getByTestId('gpu-wait-announcement');
    expect(region).toBeEmptyDOMElement();
    // a later read updates it: still nothing to say
    await waitFor(() => expect(server.subscriberCount).toBeGreaterThan(0));
    m.gpu_wait = { ...m.gpu_wait, checked_at: new Date().toISOString(), free: 1, needed: 2 };
    server.emit({ kind: 'migration.action', plan_id: m.plan_id, migration_id: m.id, actor: 'rina', message: `${m.vm.name}: noted`, data: {} });
    expect(await within(panel).findByText(/^Waiting for GPU capacity: 1 free of 2 in/)).toBeInTheDocument();
    expect(region).toBeEmptyDOMElement();
  });

  it('labels the GPU panel Technology Preview', async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = await migVm(server);
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const panel = await screen.findByRole('region', { name: /^GPU/ });
    // in words beside its icon, a focusable term whose detail a tap shows (SDD §16, §22.11)
    await user.click(within(panel).getByRole('button', { name: 'Technology Preview' }));
    expect(screen.getByRole('tooltip')).toHaveTextContent('Technology Preview, validated in simulation: GPU migration has not yet run on GPU hosts.');
    // a VM without a GPU, a GPU finding, a wait or a GPU check shows no GPU panel
    const { unmount } = renderMigration('mig-3c1a0f9e21');
    await screen.findByRole('heading', { level: 1, name: 'web-01' });
    expect(screen.getAllByRole('region', { name: /^GPU/ })).toHaveLength(1);
    unmount();
  });

  it("shows a retried migration's storage handover ineligible, with the reason, while an earlier attempt holds its volumes (SDD §12, §9.2, §16)", async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-b2c4d6e872')!;
    expect(m.estimates.find((e) => e.strategy === 'storage_handover')!.eligible).toBe(true);
    // a warm attempt rolled back with its pass - its volumes kept for the next attempt -, then a Retry
    m.strategy = 'warm';
    m.phase = 'rolled_back';
    m.approvals = [];
    m.cutover_requested = false;
    m.sync_passes = [
      { number: 1, kind: 'full', started_at: '2026-10-08T09:00:00Z', ended_at: '2026-10-08T09:30:00Z', bytes_scanned: 1, bytes_changed: 1, bytes_transferred: 1, duration_s: 1800 },
    ];
    await createTestClient(server, 'operator').post(`/migrations/${m.id}/retry`, {});
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const use = await screen.findByRole('button', { name: `Use ${STRATEGY_LABELS.storage_handover}` });
    expect(use).toHaveAttribute('aria-disabled', 'true');
    const row = use.closest('tr')!;
    expect(within(row).getByText(/an earlier attempt keeps its destination volumes for a retry/)).toBeInTheDocument();
  });

  it('says when a requested cutover may start outside the cutover window (SDD §16)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-5d7e2b4a12')!;
    // an approval too, so the request shows in the list of approvals
    m.approvals = [{ actor: 'approver-1', at: '2026-10-08T11:50:00Z', comment: 'go after the backup' }];
    m.cutover_requested = true;
    m.force_window = true;
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    expect(await screen.findByText('Cutover requested')).toBeInTheDocument();
    expect(screen.getByText('An approver allowed it to start outside the cutover window.')).toBeInTheDocument();
    expect(screen.getByText('Approved by approver-1')).toBeInTheDocument();
  });

  it('warns what the cutover will refuse before the source stops, each problem listed, while the passes find it (SDD §7.2, §16)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.phase === 'awaiting_cutover' && x.strategy === 'warm');
    const other = server.migrations.find((x) => x.phase === 'completed');
    if (!m || !other) throw new Error('fixture: a warm migration awaiting cutover and a completed one');
    const problems = [
      "the NIC 00:50:56:00:00:01 of web-01 on 'app-net': port port-old holds its MAC 00:50:56:00:00:01",
      "Destination prerequisites not met: floating IP 203.0.113.7 on network 'ext' does not resolve",
    ];
    m.cutover_refusals = problems;
    other.cutover_refusals = [];
    const { unmount } = renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const note = await screen.findByRole('note', { name: 'Cutover will refuse' });
    expect(note).toHaveTextContent('The cutover will refuse this before the source stops.');
    for (const problem of problems) expect(within(note).getByText(problem)).toBeInTheDocument();
    unmount();
    renderWithApp(<MigrationDetail />, { route: `/migrations/${other.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    expect(await screen.findByRole('heading', { level: 1 })).toBeInTheDocument();
    expect(screen.queryByRole('note', { name: 'Cutover will refuse' })).toBeNull();
  });

  it('names the credential that holds a cutover at the gate', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.phase === 'awaiting_cutover' && x.strategy === 'warm');
    if (!m) throw new Error('fixture: a warm migration awaiting cutover');
    const plan = server.plans.find((p) => p.id === m.plan_id)!;
    const source = server.providers.find((p) => p.id === plan.source_provider_id)!;
    const destination = server.providers.find((p) => p.id === plan.destination_provider_id)!;
    // made-up Keystone projects and the API's records of their application credentials (SDD §4.2, §10, §27.4)
    const a = '6c1f0e2a9b8d47c3a5e4f1d2c3b4a596';
    const c = 'd4e5f6a7b8c94d0e8f1a2b3c4d5e6f70';
    const hour = 3_600_000;
    const at = (ms: number) => new Date(Date.now() + ms).toISOString();
    const check = (name: string, expires: string | null, checked: string) => ({
      status: 'ok',
      message: null,
      project_name: name,
      domain: 'Default',
      user_id: `user-${name}`,
      roles: ['member'],
      restricted: true,
      expires_at: expires,
      checked_at: checked,
    });
    const secrets = { a: `provider-${source.id}.project-0123456789abcdef`, c: `provider-${destination.id}.project-fedcba9876543210` };
    plan.source_project = a;
    plan.destination_project = c;
    source.project_credentials = { [a]: { secret: secrets.a, updated_at: at(-48 * hour) } };
    source.capabilities = { ...source.capabilities, projects: { [a]: check('tenant-a', null, at(-24 * hour)) } };
    destination.project_credentials = { [c]: { secret: secrets.c, updated_at: at(-48 * hour) } };
    destination.capabilities = { ...destination.capabilities, projects: { [c]: check('tenant-c', at(3 * hour), at(-24 * hour)) } };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server, live: true });
    const held = () => screen.findByRole('note', { name: 'Cutover held by a credential' });
    // what a write or a check of a provider announces: the page reads the providers again (SDD §4.3, §16)
    const checked = (provider: typeof source) =>
      server.emit({ kind: 'provider.checked', plan_id: null, migration_id: null, actor: 'admin', message: `provider ${provider.id}: ok`, data: { provider_id: provider.id, status: 'ok' } });

    // the destination's credential expires in 3 hours: it holds the cutover, named with its provider and side
    let note = await held();
    expect(note).toHaveTextContent('A credential holds the cutover.');
    expect(note).toHaveTextContent('The source VM keeps running meanwhile.');
    let items = within(note).getAllByRole('listitem');
    expect(items).toHaveLength(1);
    expect(items[0]).toHaveTextContent(`Project tenant-c (${c}) at ${destination.name}, the plan's destination project: expires at`);
    expect(items[0]).toHaveTextContent(/, within 24 hours\. An admin writes a new credential for the project, then checks the provider\.$/);
    for (const secret of Object.values(secrets)) expect(note).not.toHaveTextContent(secret);
    await waitFor(() => expect(server.subscriberCount).toBeGreaterThan(0));

    // the source's credential written since its last check is named too, the source's first, until a check reads it
    source.project_credentials = { [a]: { secret: secrets.a, updated_at: at(-hour) } };
    checked(source);
    await waitFor(async () => expect(within(await held()).getAllByRole('listitem')).toHaveLength(2));
    items = within(await held()).getAllByRole('listitem');
    expect(items.map((li) => li.textContent?.split(':')[0])).toEqual([
      `Project tenant-a (${a}) at ${source.name}, the plan's source project`,
      `Project tenant-c (${c}) at ${destination.name}, the plan's destination project`,
    ]);
    expect(items[0]).toHaveTextContent(/written at .+, after its last check\. Check the provider: the cutover starts once a check reads it\.$/);

    // a check that cannot read it holds it still - an expiry not read never stands for none -, and the destination's
    // new expiry, 25 hours on, holds it no more
    source.capabilities = {
      ...source.capabilities,
      projects: { [a]: { ...check('tenant-a', null, at(0)), status: 'error', message: 'the sign-in failed: HTTP 401', project_name: null } },
    };
    destination.capabilities = { ...destination.capabilities, projects: { [c]: check('tenant-c', at(25 * hour), at(0)) } };
    checked(source);
    await waitFor(async () => expect(within(await held()).getAllByRole('listitem')).toHaveLength(1));
    note = await held();
    expect(within(note).getByRole('listitem')).toHaveTextContent(
      `Project ${a} at ${source.name}, the plan's source project: its last check failed: the sign-in failed: HTTP 401. Check the provider: the cutover starts once a check reads it.`,
    );

    // the check that reads it: nothing holds the cutover any more
    source.capabilities = { ...source.capabilities, projects: { [a]: check('tenant-a', null, at(0)) } };
    checked(source);
    await waitFor(() => expect(screen.queryByRole('note', { name: 'Cutover held by a credential' })).toBeNull());

    // a migration that cut over is past its gate: a credential that expires soon holds nothing there
    source.capabilities = { ...source.capabilities, projects: { [a]: check('tenant-a', at(hour), at(0)) } };
    checked(source);
    expect(await held()).toHaveTextContent(`Project tenant-a (${a}) at ${source.name}`);
    m.phase = 'completed';
    server.emit({ kind: 'migration.phase', plan_id: m.plan_id, migration_id: m.id, actor: 'orchestrator', message: `${m.vm.name}: completed`, data: { from: 'verifying', to: 'completed' } });
    await waitFor(() => expect(screen.queryByRole('note', { name: 'Cutover held by a credential' })).toBeNull());
  });

  it('names the strategy of each earlier attempt beside the attempts count (SDD §4.2, §14.4)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-5d7e2b4a12')!;
    m.attempts = 2;
    m.attempt_strategies = ['warm', 'cold'];
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const term = await screen.findByText('Attempts');
    const value = term.nextElementSibling as HTMLElement;
    expect(value).toHaveTextContent('2');
    expect(value).toHaveTextContent(`earlier: ${STRATEGY_LABELS.warm}, then ${STRATEGY_LABELS.cold}`);
  });

  it('shows the attempts count alone when nothing was retried', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-5d7e2b4a12')!;
    m.attempts = 0;
    m.attempt_strategies = [];
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const term = await screen.findByText('Attempts');
    expect((term.nextElementSibling as HTMLElement).textContent).toBe('0');
  });

  it('shows a cutover request in a plan that needs no approval (SDD §16)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-5d7e2b4a12')!;
    server.plans.find((p) => p.id === m.plan_id)!.require_approval = false;
    m.approvals = [];
    m.cutover_requested = true;
    m.force_window = false;
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    expect(await screen.findByText('This plan does not require a cutover approval.')).toBeInTheDocument();
    expect(screen.getByText('Cutover requested')).toBeInTheDocument();
    expect(screen.queryByText(/outside the cutover window/i)).not.toBeInTheDocument();
  });

  it('names the guest OS and the verification profile a Windows guest gets (SDD §7.5, §9.5)', async () => {
    renderMigration('mig-5d7e2b4a13');
    const vm = await screen.findByRole('region', { name: /^vm$/i });
    const os = within(vm).getByRole('definition', { name: /guest os/i });
    expect(os).toHaveTextContent('Windows Server 2019');
    await waitFor(() => expect(os).toHaveTextContent(/verified on tcp 3389, without the console check/i));
  });

  it('does not say pre-flight passed before it ran (SDD §16)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.phase === 'ready')!;
    m.findings = [];
    m.phase = 'pending';
    m.phase_history = [{ from_phase: null, to_phase: 'pending', at: '2026-10-08T11:00:00Z', reason: 'migration created', actor: 'sari' }];
    const { unmount } = renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    let findings = await screen.findByRole('region', { name: /^findings$/i });
    expect(findings).toHaveTextContent(/no findings yet — pre-flight runs when the plan is validated/i);
    unmount();

    m.phase = 'validating';
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    findings = await screen.findByRole('region', { name: /^findings$/i });
    expect(findings).toHaveTextContent(/no findings yet — pre-flight is running/i);
    expect(findings).not.toHaveTextContent(/pre-flight passed/i);
  });

  it('says on the convergence chart how many passes a long wait dropped (SDD §5.4, §16)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.phase === 'awaiting_cutover' && x.strategy === 'warm');
    const plan = server.plans.find((p) => p.id === m?.plan_id);
    if (!m || !plan) throw new Error('fixture: a warm migration awaiting cutover');
    const delta = m.sync_passes.at(-1)!;
    const kept = Array.from({ length: plan.max_sync_passes - 1 }, (_, i) => ({ ...delta, number: i + 2 }));
    const latest = Array.from({ length: 20 }, (_, i) => ({ ...delta, number: plan.max_sync_passes + 31 + i }));
    m.sync_passes = [...m.sync_passes.slice(0, 1), ...kept, ...latest];
    m.sync_bytes_dropped = 30 * 2 ** 30;
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const chart = await screen.findByRole('region', { name: /sync-pass convergence/i });
    await waitFor(() =>
      expect(chart).toHaveTextContent(
        `Passes ${plan.max_sync_passes + 1}–${plan.max_sync_passes + 30} are no longer listed: the history keeps the first ${plan.max_sync_passes} passes and the latest 20. The 30.0 GiB they transferred still counts toward the total.`,
      ),
    );
  });

  it('shows the transferred bytes and the disk used bytes as two figures, never one over the other (SDD §4.2, §16)', async () => {
    const GiB = 2 ** 30;
    const server = createTestServer();
    const m = server.migrations.find((x) => x.phase === 'awaiting_cutover' && x.strategy === 'warm');
    if (!m) throw new Error('fixture: a warm migration awaiting cutover');
    // every delta pass adds: a warm migration transfers more than its disk holds
    m.bytes_total = 110 * GiB;
    m.bytes_transferred = 112 * GiB;
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const progress = await screen.findByRole('region', { name: /^progress$/i });
    expect(within(progress).getByRole('definition', { name: /^transferred$/i })).toHaveTextContent(/^112 GiB$/);
    expect(within(progress).getByRole('definition', { name: /^disk used$/i })).toHaveTextContent(/^110 GiB$/);
    expect(progress).not.toHaveTextContent('112 GiB / 110 GiB');
  });

  it('names the running step from the phase when the API lists only passes that ended (SDD §4.2, §16)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.phase === 'syncing' && x.strategy === 'warm');
    if (!m) throw new Error('fixture: a warm migration syncing');
    m.sync_passes = m.sync_passes.filter((p) => p.ended_at !== null);
    const next = Math.max(...m.sync_passes.map((p) => p.number)) + 1;
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const progress = await screen.findByRole('region', { name: /^progress$/i });
    expect(within(progress).getByRole('definition', { name: /^current step$/i })).toHaveTextContent(`#${next} delta`);
    const chart = screen.getByRole('region', { name: /sync-pass convergence/i });
    expect(chart).toHaveTextContent(`Pass ${next} (delta) is running.`);
  });

  it('keeps Cutover unavailable while its plan loads: the window and approval policy are not known yet (SDD §16)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.phase === 'awaiting_cutover' && x.strategy === 'warm');
    if (!m) throw new Error('fixture: a warm migration awaiting cutover');
    m.cutover_requested = false;
    // the plan's answer waits until the test lets it through
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    const wrapFetch = (fetchImpl: typeof fetch): typeof fetch => async (input, init) => {
      if (String(input).endsWith(`/plans/${m.plan_id}`)) await held;
      return fetchImpl(input, init);
    };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'approver', server, wrapFetch });
    const cutover = await screen.findByRole('button', { name: /^cut over$/i });
    expect(cutover).toHaveAttribute('aria-disabled', 'true');
    expect(cutover).toHaveAccessibleDescription(/the plan is loading/i);
    release();
    await waitFor(() => expect(screen.getByRole('button', { name: /^cut over$/i })).not.toHaveAttribute('aria-disabled'));
  });

  it('says when its plan cannot be loaded and keeps Cutover unavailable until it can (SDD §16)', async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = server.migrations.find((x) => x.phase === 'awaiting_cutover' && x.strategy === 'warm');
    if (!m) throw new Error('fixture: a warm migration awaiting cutover');
    m.cutover_requested = false;
    const index = server.plans.findIndex((p) => p.id === m.plan_id);
    const [plan] = server.plans.splice(index, 1);
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'approver', server });
    expect(await screen.findByRole('alert')).toHaveTextContent(/the plan of this migration is unavailable/i);
    const cutover = screen.getByRole('button', { name: /^cut over$/i });
    expect(cutover).toHaveAttribute('aria-disabled', 'true');
    expect(cutover).toHaveAccessibleDescription(/the plan could not be loaded/i);

    // once the plan loads again, Cutover is available
    server.plans.splice(index, 0, plan!);
    await user.click(within(screen.getByRole('alert')).getByRole('button', { name: /retry/i }));
    await waitFor(() => expect(screen.getByRole('button', { name: /^cut over$/i })).not.toHaveAttribute('aria-disabled'));
    expect(screen.queryByText(/the plan of this migration is unavailable/i)).not.toBeInTheDocument();
  });

  it('warns that the source VM is still stopped after a retried cutover (SDD §5.2)', async () => {
    const server = createTestServer();
    const retried = server.migrations.find((m) => m.id === 'mig-e5f7a9b1a0');
    if (!retried?.downtime_started_at || retried.downtime_ended_at) throw new Error('fixture: failed with the source stopped');
    retried.phase = 'ready';
    retried.error = null;
    renderWithApp(<MigrationDetail />, { route: `/migrations/${retried.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/source VM is still stopped/i);
    expect(alert).toHaveTextContent(/downtime clock keeps running/i);
  });

  it('asks before a strategy change clears the approvals and the cutover request (SDD §5.4, §16)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.estimates.filter((e) => e.eligible).length >= 2)!;
    m.phase = 'ready';
    m.approvals = [{ actor: 'sari', at: '2026-10-08T11:00:00Z', comment: null }];
    m.cutover_requested = true;
    const other = m.estimates.find((e) => e.eligible && e.strategy !== m.strategy)!.strategy;
    const user = userEvent.setup({ delay: null });
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });

    await user.click(await screen.findByRole('button', { name: `Use ${STRATEGY_LABELS[other]}` }));
    const dialog = await screen.findByRole('alertdialog', { name: /change the strategy/i });
    expect(dialog).toHaveTextContent(/clears 1 approval and the cutover request/i);
    await user.click(within(dialog).getByRole('button', { name: /^change and clear$/i }));
    await waitFor(() => expect(m.strategy).toBe(other));
    expect(m.approvals).toEqual([]);
    expect(m.cutover_requested).toBe(false);
  });

  it('counts the approvals on the server when another strategy is chosen, not the migration loaded before them (SDD §5.4)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.estimates.filter((e) => e.eligible).length >= 2)!;
    m.phase = 'ready';
    m.approvals = [];
    m.cutover_requested = false;
    const other = m.estimates.find((e) => e.eligible && e.strategy !== m.strategy)!.strategy;
    const user = userEvent.setup({ delay: null });
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const use = await screen.findByRole('button', { name: `Use ${STRATEGY_LABELS[other]}` });
    // the page shows the migration without approvals; then an approver approves elsewhere
    expect(await screen.findByText(/no cutover approvals yet|does not require a cutover approval/i)).toBeInTheDocument();
    m.approvals = [{ actor: 'sari', at: '2026-10-08T11:00:00Z', comment: null }];

    await user.click(use);
    const dialog = await screen.findByRole('alertdialog', { name: /change the strategy/i });
    expect(dialog).toHaveTextContent(/clears 1 approval/i);
    expect(m.strategy).not.toBe(other);
  });

  it('changes the strategy at once when nothing would be cleared', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.estimates.filter((e) => e.eligible).length >= 2)!;
    m.phase = 'ready';
    m.approvals = [];
    m.cutover_requested = false;
    const other = m.estimates.find((e) => e.eligible && e.strategy !== m.strategy)!.strategy;
    const user = userEvent.setup({ delay: null });
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });

    await user.click(await screen.findByRole('button', { name: `Use ${STRATEGY_LABELS[other]}` }));
    await waitFor(() => expect(m.strategy).toBe(other));
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
  });

  it('announces a strategy change from a live region already on the page (SDD §16)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.estimates.filter((e) => e.eligible).length >= 2)!;
    m.phase = 'ready';
    m.approvals = [];
    m.cutover_requested = false;
    const other = m.estimates.find((e) => e.eligible && e.strategy !== m.strategy)!.strategy;
    const user = userEvent.setup({ delay: null });
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const use = await screen.findByRole('button', { name: `Use ${STRATEGY_LABELS[other]}` });
    const regions = screen.getAllByRole('status');

    await user.click(use);
    await waitFor(() => expect(m.strategy).toBe(other));
    const announced = await screen.findByText(`${m.vm.name}: strategy set to ${STRATEGY_LABELS[other]}.`);
    // a live region inserted together with its text is not reliably read
    expect(regions).toContain(announced.closest('[role="status"]'));
  });

  it("lists the migration's recommendations: what was recommended and what was decided (SDD §16, ADV-01)", async () => {
    renderMigration('mig-5d7e2b4a10');
    const advisor = await screen.findByRole('region', { name: /^advisor$/i });
    const decision = await within(advisor).findByText('Decision: Warm migration — applied automatically by policy global-default (67% ≥ 60%)');
    expect(decision.closest('li')).toHaveTextContent('Recommended: Warm migration · 67% confidence');
    // the entries are this migration's: no link to itself
    expect(within(advisor).queryByRole('link', { name: 'db-pg-01' })).not.toBeInTheDocument();
    const estimates = screen.getByRole('region', { name: /^estimates$/i });
    expect(within(estimates).getByRole('rowheader', { name: /warm/i })).toHaveTextContent(/in use/i);
    expect(document.body).not.toHaveTextContent(/selected/i);
  });

  it('says a migration with no advisor output has none, in one place', async () => {
    renderMigration('mig-7a9b1c3d41');
    const advisor = await screen.findByRole('region', { name: /^advisor$/i });
    expect(await within(advisor).findByText('No advisor recommendations or notes for this migration.')).toBeInTheDocument();
  });

  it('shows no advisor wait on a cancelled migration, whatever hold it stored (SDD §14.6)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-b2c4d6e871')!;
    m.phase = 'cancelled'; // a hold stored before a cancel cleared it
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    expect(await screen.findByRole('heading', { level: 1, name: m.vm.name })).toBeInTheDocument();
    expect(screen.queryByText(/^Waiting for advisor approval\./)).not.toBeInTheDocument();
  });

  it('shows that the migration waits for advisor approval, to everyone, and the actions only to advisor.approve (SDD §14.6, ADV-04)', async () => {
    const { server } = renderMigration('mig-b2c4d6e871');
    const hold = await screen.findByText(/^Waiting for advisor approval\./);
    const recId = server.migrations.find((m) => m.id === 'mig-b2c4d6e871')!.advisor_hold!;
    expect(within(hold.closest('[role="status"]') as HTMLElement).getByRole('link', { name: 'See the recommendation' })).toHaveAttribute(
      'href',
      `/advisor/recommendations/${recId}`,
    );
    const advisor = await screen.findByRole('region', { name: /^advisor$/i });
    await within(advisor).findByText('Decision: Waiting for approval by an admin — policy pol-finance requires approval');
    expect(within(advisor).queryByRole('group', { name: /^Decide on the recommendation for/ })).not.toBeInTheDocument();
  });

  it('overrides the decision with the reason the policy asks for, then runs the chosen option (SDD §14.6, ADV-04)', async () => {
    const user = userEvent.setup({ delay: null });
    const { server } = renderWithApp(<MigrationDetail />, { route: '/migrations/mig-b2c4d6e871', path: '/migrations/:migrationId', token: 'admin' });
    const advisor = await screen.findByRole('region', { name: /^advisor$/i });
    const group = await within(advisor).findByRole('group', { name: 'Decide on the recommendation for analytics-node-2' });
    await user.click(within(group).getByRole('button', { name: 'Override' }));
    const dialog = await screen.findByRole('alertdialog', { name: 'Override the recommendation for analytics-node-2?' });
    // another eligible option: running the recommended one is approving it
    expect(within(within(dialog).getByLabelText('Run instead')).getAllByRole('option').map((o) => o.textContent)).toEqual(['Cold migration', 'Warm migration']);
    await user.selectOptions(within(dialog).getByLabelText('Run instead'), 'cold');
    const reason = within(dialog).getByLabelText(/^Reason/);
    // the Finance policy asks for a reason of at least 10 characters
    expect(reason).toBeRequired();
    await user.type(reason, 'too short');
    const confirm = within(dialog).getByRole('button', { name: 'Override' });
    expect(confirm).toHaveAttribute('aria-disabled', 'true');
    expect(confirm).toHaveAccessibleDescription('Enter a reason of at least 10 characters.');
    await user.click(confirm);
    expect(server.migrations.find((m) => m.id === 'mig-b2c4d6e871')!.advisor_hold).not.toBeNull();
    await user.type(reason, ': the window fits a cold cutover');
    await user.click(confirm);
    expect(await within(advisor).findByText('Decision: Cold migration — overridden by rina')).toBeInTheDocument();
    expect(within(advisor).getByText('too short: the window fits a cold cutover')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText(/^Waiting for advisor approval\./)).not.toBeInTheDocument());
    expect(server.migrations.find((m) => m.id === 'mig-b2c4d6e871')).toMatchObject({ strategy: 'cold', advisor_hold: null });
    expect(within(advisor).getByText('Overridden: analytics-node-2 runs Cold migration.')).toBeInTheDocument();
  });

  it('asks for no reason when the policy in force does not (SDD §14.6)', async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    server.policies[0]!.require_override_reason = false;
    renderWithApp(<MigrationDetail />, { route: '/migrations/mig-b2c4d6e871', path: '/migrations/:migrationId', token: 'admin', server });
    const group = await screen.findByRole('group', { name: 'Decide on the recommendation for analytics-node-2' });
    await user.click(within(group).getByRole('button', { name: 'Override' }));
    const dialog = await screen.findByRole('alertdialog', { name: 'Override the recommendation for analytics-node-2?' });
    expect(within(dialog).getByLabelText('Reason (optional)')).not.toBeRequired();
    await user.selectOptions(within(dialog).getByLabelText('Run instead'), 'cold');
    await user.click(within(dialog).getByRole('button', { name: 'Override' }));
    expect(await screen.findByText('Decision: Cold migration — overridden by rina')).toBeInTheDocument();
  });

  it('lists the cutover request and the approvals in time order, and says when an approval does not count (SDD §16, ADV-17)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-3c1a0f9e21')!; // web-01: requested by rina, approved by sari
    m.approvals = [...m.approvals, { actor: 'rina', at: '2026-10-08T11:59:00Z', comment: 'Approving my own request too' }];
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const panel = await screen.findByRole('region', { name: /^approvals$/i });
    const items = within(within(panel).getByRole('list')).getAllByRole('listitem');
    expect(items.map((li) => li.querySelector('strong')?.textContent)).toEqual(['Requested by rina', 'Approved by sari', 'Approved by rina']);
    expect(items[1]).toHaveTextContent('Pilot approved in CAB-2291');
    expect(items[2]).toHaveTextContent('Does not count: rina requested the cutover.');
    expect(await within(panel).findByText(/an approver other than the requester/i)).toBeInTheDocument();
  });

  it('says an approval does not count because its approver forced the cutover (SDD §5.4, §16)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-3c1a0f9e21')!; // web-01: requested by rina, approved by sari
    // sari, who approved, then forced the cutover: her approval no longer counts, and not because she requested it
    m.force_cutover = { actor: 'sari', at: '2026-10-08T11:59:30Z', reason: 'the delta never converges on this VM', delta_bytes: 0, estimated_downtime_s: 600 };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const panel = await screen.findByRole('region', { name: /^approvals$/i });
    const items = within(within(panel).getByRole('list')).getAllByRole('listitem');
    const sari = items.find((li) => li.querySelector('strong')?.textContent === 'Approved by sari')!;
    expect(sari).toHaveTextContent('Does not count: sari forced the cutover.');
  });

  it("keeps Approve from the cutover's requester, with the reason, and lets another approver approve (SDD §5.4, ADV-17)", async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-9e4f6a8b53')!; // vm-5003, ready
    m.approvals = [];
    const plan = server.plans.find((p) => p.id === m.plan_id)!;
    expect([plan.require_approval, plan.require_distinct_approver]).toEqual([true, true]);
    const view = renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'approver', server });
    const group = await screen.findByRole('group', { name: /migration actions/i });
    // Cut over waits for the plan: its window and approval policy decide what the dialog says (SDD §16)
    await waitFor(() => expect(within(group).getByRole('button', { name: /^cut over/i })).not.toHaveAttribute('aria-disabled'));
    await user.click(within(group).getByRole('button', { name: /^cut over/i }));
    const dialog = await screen.findByRole('alertdialog');
    expect(dialog).toHaveTextContent('Your request is not an approval: another approver approves the cutover.');
    await user.click(within(dialog).getByRole('button', { name: /start cutover|request cutover/i }));
    await waitFor(() => expect(within(group).getByRole('button', { name: /^approve$/i })).toHaveAttribute('aria-disabled', 'true'));
    expect(within(group).getByRole('button', { name: /^approve$/i })).toHaveAccessibleDescription('You requested this cutover. Another approver must approve it.');
    expect(m).toMatchObject({ cutover_requested_by: 'sari', approvals: [] });
    view.unmount();
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'admin', server });
    const again = await screen.findByRole('group', { name: /migration actions/i });
    expect(within(again).getByRole('button', { name: /^approve$/i })).not.toHaveAttribute('aria-disabled');
  });

  it('asks to request, not to start, a cutover another approver must approve, and to start one already approved (SDD §16)', async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-9e4f6a8b53')!; // vm-5003, ready, in a plan with maker-checker
    m.approvals = [];
    const openDialog = async () => {
      const group = await screen.findByRole('group', { name: /migration actions/i });
      await waitFor(() => expect(within(group).getByRole('button', { name: /^cut over/i })).not.toHaveAttribute('aria-disabled'));
      await user.click(within(group).getByRole('button', { name: /^cut over/i }));
      return screen.findByRole('alertdialog');
    };
    const view = renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'approver', server });
    const waits = await openDialog();
    expect(waits).toHaveAccessibleName(`Request the cutover of ${m.vm.name}?`);
    expect(waits).toHaveTextContent('The cutover is requested now and starts once another approver approves it. Then the source VM will be stopped');
    expect(within(waits).getByRole('button', { name: 'Request cutover' })).toBeInTheDocument();
    expect(within(waits).queryByRole('button', { name: 'Start cutover' })).toBeNull();
    view.unmount();
    // rina approved ahead: sari's request starts the cutover
    m.approvals = [{ actor: 'rina', at: '2026-10-08T11:50:00Z', comment: null }];
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'approver', server });
    const starts = await openDialog();
    expect(starts).toHaveAccessibleName(`Cut over ${m.vm.name} now?`);
    expect(within(starts).getByRole('button', { name: 'Start cutover' })).toBeInTheDocument();
  });

  it("does not offer another strategy while the advisor's decision waits for approval, and says why (SDD §12, §14.6, §16)", async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-b2c4d6e871')!;
    expect(m.advisor_hold).toBeTruthy();
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const estimates = await screen.findByRole('table', { name: /estimates per strategy/i });
    const others = within(estimates)
      .getAllByRole('button', { name: /^use /i })
      .filter((b) => !b.getAttribute('aria-label')?.toLowerCase().includes('handover'));
    expect(others.length).toBeGreaterThan(0);
    for (const button of others) {
      expect(button).toHaveAttribute('aria-disabled', 'true');
      expect(button).toHaveAccessibleDescription(/advisor's decision waits for approval/i);
    }
  });

  it("keeps Approve and Override from the decision's requester, with the reason (SDD §14.6, ADV-17)", async () => {
    const server = createTestServer();
    const db = server.migrations.find((x) => x.vm.name === 'analytics-node-2')!;
    const rec = server.recommendations.find((r) => r.id === db.advisor_hold)!;
    rec.requested_by = 'rina'; // the admin persona validated the plan
    renderWithApp(<MigrationDetail />, { route: `/migrations/${db.id}`, path: '/migrations/:migrationId', token: 'admin', server });
    const group = await screen.findByRole('group', { name: 'Decide on the recommendation for analytics-node-2' });
    for (const name of ['Approve', 'Override']) {
      const button = within(group).getByRole('button', { name });
      expect(button).toHaveAttribute('aria-disabled', 'true');
      expect(button).toHaveAccessibleDescription('You requested this decision. Another approver must decide it.');
    }
  });

  it('holds a decision to the rules its policy recorded, even after the policy was relaxed (SDD §14.6)', async () => {
    const server = createTestServer();
    const db = server.migrations.find((x) => x.vm.name === 'analytics-node-2')!;
    const rec = server.recommendations.find((r) => r.id === db.advisor_hold)!;
    rec.requested_by = 'rina'; // the admin persona validated the plan
    rec.decision = { ...rec.decision, require_distinct_approver: true, require_override_reason: true };
    for (const p of server.policies) Object.assign(p, { require_distinct_approver: false, require_override_reason: false });
    const { queryClient } = renderWithApp(<MigrationDetail />, { route: `/migrations/${db.id}`, path: '/migrations/:migrationId', token: 'admin', server });
    const group = await screen.findByRole('group', { name: 'Decide on the recommendation for analytics-node-2' });
    // the relaxed policies have loaded: what shows now is what they would allow
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    for (const name of ['Approve', 'Override']) {
      const button = within(group).getByRole('button', { name });
      expect(button).toHaveAttribute('aria-disabled', 'true');
      expect(button).toHaveAccessibleDescription('You requested this decision. Another approver must decide it.');
    }
  });

  it('asks for the override reason the decision\'s policy required, even after the policy was relaxed (SDD §14.6)', async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const db = server.migrations.find((x) => x.vm.name === 'analytics-node-2')!;
    const rec = server.recommendations.find((r) => r.id === db.advisor_hold)!;
    rec.requested_by = 'bayu'; // another user validated the plan
    rec.decision = { ...rec.decision, require_distinct_approver: true, require_override_reason: true };
    for (const p of server.policies) Object.assign(p, { require_distinct_approver: false, require_override_reason: false });
    const { queryClient } = renderWithApp(<MigrationDetail />, { route: `/migrations/${db.id}`, path: '/migrations/:migrationId', token: 'admin', server });
    const group = await screen.findByRole('group', { name: 'Decide on the recommendation for analytics-node-2' });
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    await user.click(within(group).getByRole('button', { name: 'Override' }));
    const dialog = await screen.findByRole('alertdialog');
    expect(within(dialog).getByLabelText(/^Reason/)).toBeRequired();
    expect(within(dialog).queryByLabelText('Reason (optional)')).not.toBeInTheDocument();
  });

  it("keeps Approve and Override while the plan sets the VM's strategy, and Approve from an approved decision, with the reason (SDD §14.6)", async () => {
    const server = createTestServer();
    const db = server.migrations.find((x) => x.vm.name === 'analytics-node-2')!;
    const plan = server.plans.find((p) => p.id === db.plan_id)!;
    const overrides = plan.strategy_overrides;
    plan.strategy_overrides = { ...overrides, [db.vm.source_id]: 'cold' };
    const view = renderWithApp(<MigrationDetail />, { route: `/migrations/${db.id}`, path: '/migrations/:migrationId', token: 'admin', server });
    const group = await screen.findByRole('group', { name: 'Decide on the recommendation for analytics-node-2' });
    for (const name of ['Approve', 'Override']) {
      const button = within(group).getByRole('button', { name });
      await waitFor(() => expect(button).toHaveAttribute('aria-disabled', 'true'));
      expect(button).toHaveAccessibleDescription('The plan sets the strategy of analytics-node-2 (Cold migration): change it in the plan.');
    }
    view.unmount();
    plan.strategy_overrides = overrides;
    const rec = server.recommendations.find((r) => r.id === db.advisor_hold)!;
    rec.decision = { ...rec.decision, status: 'approved', final_option: rec.recommendation.option };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${db.id}`, path: '/migrations/:migrationId', token: 'admin', server });
    const approved = await screen.findByRole('group', { name: 'Decide on the recommendation for analytics-node-2' });
    const approve = within(approved).getByRole('button', { name: 'Approve' });
    expect(approve).toHaveAttribute('aria-disabled', 'true');
    expect(approve).toHaveAccessibleDescription('The decision is already approved.');
    // another option is still a person's call while nothing started
    expect(within(approved).getByRole('button', { name: 'Override' })).not.toHaveAttribute('aria-disabled');
  });

  it('badges a migration whose numbers do not hold, and lists what the invariants found (SDD §5.5, ADV-16)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-3c1a0f9e21')!;
    m.data_issues = ['DOWNTIME_BELOW_FINAL_SYNC: 6 s of downtime around a 258 s final sync', 'BYTES_MISMATCH: 1 bytes transferred, the passes add up to 2'];
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    expect(await screen.findByText('Data inconsistent')).toBeInTheDocument();
    // the header's badge says why on hover, focus and tap, never only in a title (SDD §16)
    expect(screen.getByRole('button', { name: 'Data inconsistent' })).toHaveAccessibleDescription(
      'The numbers of this migration do not hold together: the downtime statistics leave it out.',
    );
    const notice = screen.getByRole('note', { name: 'Data inconsistent' });
    expect(notice).toHaveTextContent('The numbers of this migration do not hold together, so the downtime statistics leave it out.');
    const issues = within(notice).getAllByRole('listitem');
    expect(issues.map((li) => li.textContent)).toEqual([
      '6 s of downtime around a 258 s final sync (DOWNTIME_BELOW_FINAL_SYNC)',
      '1 bytes transferred, the passes add up to 2 (BYTES_MISMATCH)',
    ]);
  });

  it('shows no badge while the numbers hold', async () => {
    renderMigration('mig-3c1a0f9e21');
    await screen.findByRole('region', { name: /^downtime$/i });
    expect(screen.queryByText('Data inconsistent')).not.toBeInTheDocument();
  });

  it("runs the downtime clock in model time in demo mode, from GET /health's demo_speed (SDD §16, ADV-16)", async () => {
    const server = createTestServer();
    server.health = { ...server.health, demo_speed: 60 };
    const m = server.migrations.find((x) => x.id === 'mig-3c1a0f9e23')!;
    expect(m.phase).toBe('cutover');
    // the page's clock reads the browser's time, not the mock's
    m.downtime_started_at = new Date(Date.now() - 95_000).toISOString();
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const panel = await screen.findByRole('region', { name: /^downtime$/i });
    // stopped about 95 s ago: about 95 minutes of model time
    await waitFor(() => expect(within(panel).getByRole('timer')).toHaveTextContent(/^1:3[5-9]:\d\d$/));
    expect(panel).toHaveTextContent('Demo time: 60× faster than real time');
  });

  it("lists the estimate's parts, the final sync among them, and compares the actual downtime (SDD §16, ADV-16)", async () => {
    renderMigration('mig-3c1a0f9e21');
    const panel = await screen.findByRole('region', { name: /^downtime$/i });
    expect(within(panel).getByRole('definition', { name: 'Final sync' })).toBeInTheDocument();
    expect(within(panel).getByRole('definition', { name: 'Boot' })).toHaveTextContent('2m 00s');
    expect(panel).toHaveTextContent(/Actual 3m 32s: .* (under|over) the estimate\./);
  });

  it('names the rule that allowed the cutover on the convergence chart (SDD §5.3, ADV-16)', async () => {
    renderMigration('mig-3c1a0f9e21');
    const chart = await screen.findByRole('region', { name: /sync-pass convergence/i });
    await waitFor(() => expect(chart).toHaveTextContent('Converged on the threshold: pass 2 changed less than 1.0 GiB.'));
    expect(chart).toHaveTextContent('Final sync (pass 3), after the source stopped:');
  });

  it("explains a TCP check that timed out, and the egress rule a port the policy does not open needs (SDD §16, §17, lab finding #20)", async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-3c1a0f9e21')!;
    m.verification = {
      at: '2026-10-08T10:03:00Z',
      passed: false,
      checks: [
        { name: 'server_active', ok: true, detail: 'status ACTIVE' },
        { name: 'tcp:22', ok: false, detail: '10.20.0.5:22 unreachable (TimeoutError)' },
        { name: 'tcp:8080', ok: false, detail: '10.20.0.5:8080 unreachable (TimeoutError)' },
        { name: 'tcp:9090', ok: false, detail: '10.20.0.5:9090 unreachable (ConnectionRefusedError)' },
      ],
      probes: [],
      warnings: [],
    };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const panel = await screen.findByRole('region', { name: 'Verification' });
    const checks = within(panel).getByRole('list', { name: 'Checks of the last verification' });
    const item = (name: string) => within(checks).getByText(name).closest('li')!;
    expect(item('tcp:22')).toHaveTextContent("No answer before the timeout: a security group or the guest's firewall drops the port, or the guest's service is not up.");
    expect(item('tcp:22')).not.toHaveTextContent('egress rule');
    expect(item('tcp:8080')).toHaveTextContent('No answer before the timeout');
    expect(item('tcp:8080')).toHaveTextContent('opens TCP 22, 443 and 3389 for these checks: TCP 8080 needs an egress rule of its own');
    // a refusal came back from the guest: nothing in between dropped it
    expect(item('tcp:9090')).not.toHaveTextContent('No answer before the timeout');
  });

  it("shows the last verification: every probe's target, result, latency and time, and the checks (SDD §16, ADV-18)", async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.id === 'mig-3c1a0f9e21')!;
    const at = '2026-10-08T10:03:00Z';
    m.verification = {
      at,
      passed: true,
      checks: [
        { name: 'server_active', ok: true, detail: 'status ACTIVE' },
        { name: 'app:tcp:5432', ok: true, detail: 'connected to 10.20.0.5:5432' },
        { name: 'app:https:443', ok: false, detail: '10.20.0.5:443 unreachable (TimeoutError)', skipped: true },
      ],
      probes: [
        { target: '10.20.0.5:5432', kind: 'tcp', result: 'passed', latency_ms: 3.2, at, detail: 'connected to 10.20.0.5:5432' },
        { target: 'https://10.20.0.5:443/health', kind: 'https', result: 'unreachable', latency_ms: null, at, detail: '10.20.0.5:443 unreachable (TimeoutError)' },
      ],
      warnings: [],
    };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const panel = await screen.findByRole('region', { name: 'Verification' });
    const probes = within(panel).getByRole('table', { name: 'Application probes of the last verification' });
    const rows = within(probes).getAllByRole('row').slice(1);
    expect(rows.map((r) => within(r).getAllByRole('cell').map((c) => c.textContent))).toEqual([
      ['Passed', '3.2 ms', expect.any(String)],
      ['Unreachable', '—', expect.any(String)],
    ]);
    expect(within(rows[0]!).getByRole('rowheader')).toHaveTextContent('10.20.0.5:5432');
    expect(panel).toHaveTextContent('Passed');
    expect(within(panel).getByRole('list', { name: 'Checks of the last verification' })).toHaveTextContent('app:https:443');
  });

  it('says no verification ran yet, before the cutover', async () => {
    renderMigration('mig-5d7e2b4a11');
    const panel = await screen.findByRole('region', { name: 'Verification' });
    expect(panel).toHaveTextContent('Not verified yet: verification runs after the cutover.');
  });

  it("lists the VM's probes and where they come from, and lets an operator set this VM's own (SDD §16, ADV-18)", async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'analytics-db')!;
    const plan = server.plans.find((p) => p.id === m.plan_id)!;
    plan.verification = { ...plan.verification, app_probes: [{ kind: 'http', port: 80, path: '/', expect_status: null }] };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const panel = await screen.findByRole('region', { name: 'Verification' });
    await waitFor(() => expect(panel).toHaveTextContent("The plan's probes: HTTP 80 /"));

    await user.click(within(panel).getByRole('button', { name: 'Edit probes' }));
    const dialog = await screen.findByRole('dialog', { name: 'Application probes of analytics-db' });
    expect(dialog).toHaveTextContent('Saving edits the plan: it returns to draft and is validated again.');
    await user.selectOptions(within(dialog).getByRole('combobox', { name: /^probe 1 kind$/i }), 'tcp');
    const port = within(dialog).getByRole('spinbutton', { name: /^probe 1 port$/i });
    await user.clear(port);
    await user.type(port, '5432');
    await user.click(within(dialog).getByRole('button', { name: 'Save probes' }));
    await waitFor(() => expect(plan.probe_overrides[m.vm.source_id]).toEqual([{ kind: 'tcp', port: 5432, path: '/', expect_status: null }]));
    expect(plan.status).toBe('draft');
    await waitFor(() => expect(panel).toHaveTextContent("This VM's own probes: TCP 5432"));

    // back to the plan's probes: the override goes
    await user.click(within(panel).getByRole('button', { name: 'Edit probes' }));
    const again = await screen.findByRole('dialog', { name: 'Application probes of analytics-db' });
    await user.click(within(again).getByRole('button', { name: "Use the plan's probes" }));
    await waitFor(() => expect(m.vm.source_id in plan.probe_overrides).toBe(false));
  });

  it("decides whether its plan can be edited from the plan's migration summaries, not the whole list (SDD §16, perf audit PF-02)", async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'analytics-db')!;
    const reads: string[] = [];
    renderWithApp(<MigrationDetail />, {
      route: `/migrations/${m.id}`,
      path: '/migrations/:migrationId',
      token: 'operator',
      server,
      wrapFetch: (mock) => (input, init) => {
        if ((init?.method ?? 'GET').toUpperCase() === 'GET') reads.push(String(input).replace(/^.*\/api\/v1/, ''));
        return mock(input, init);
      },
    });
    const panel = await screen.findByRole('region', { name: 'Network' });
    await within(panel).findByRole('button', { name: 'Edit network' });
    await waitFor(() => expect(reads.filter((r) => r.startsWith('/migrations?'))).not.toEqual([]));
    expect(new Set(reads.filter((r) => r.startsWith('/migrations?')))).toEqual(new Set([`/migrations?plan_id=${m.plan_id}&view=summary`]));
  });

  it("shows where each NIC goes and lets an operator send it to another network with other addresses (SDD §16)", async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'analytics-db')!;
    const plan = server.plans.find((p) => p.id === m.plan_id)!;
    const [nic] = m.vm.nics;
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const panel = await screen.findByRole('region', { name: 'Network' });
    // the panel says it is loading the plan until the plan is read: its table comes then
    const table = await within(panel).findByRole('table', { name: `NICs of ${m.vm.name}` });
    const row = within(table).getByRole('row', { name: new RegExp(nic!.mac!) });
    expect(row).toHaveTextContent(`${nic!.network}`);
    expect(row).toHaveTextContent(nic!.fixed_ips[0]!);

    await user.click(within(panel).getByRole('button', { name: 'Edit network' }));
    const dialog = await screen.findByRole('dialog', { name: `Network of ${m.vm.name}` });
    expect(dialog).toHaveTextContent('Saving edits the plan: it returns to draft and is validated again.');
    await user.selectOptions(within(dialog).getByRole('combobox', { name: `Destination network of ${nic!.mac}` }), 'tenant-web');
    await user.type(within(dialog).getByRole('textbox', { name: `Addresses of ${nic!.mac}` }), '10.20.9.9');
    await user.click(within(dialog).getByRole('button', { name: 'Save network' }));
    await waitFor(() => expect(plan.nic_overrides[m.vm.source_id]).toEqual({ [nic!.mac!]: { network: 'tenant-web', fixed_ips: ['10.20.9.9'] } }));
    expect(plan.status).toBe('draft');
    await waitFor(() => expect(within(panel).getByRole('row', { name: new RegExp(nic!.mac!) })).toHaveTextContent('tenant-web'));
    expect(within(panel).getByRole('row', { name: new RegExp(nic!.mac!) })).toHaveTextContent('10.20.9.9');
    expect(within(panel).getByRole('row', { name: new RegExp(nic!.mac!) })).toHaveTextContent('Override');

    // a bad address is named on its field, marked invalid, and gets the focus before anything is sent
    await user.click(within(panel).getByRole('button', { name: 'Edit network' }));
    const bad = await screen.findByRole('dialog', { name: `Network of ${m.vm.name}` });
    const addresses = within(bad).getByRole('textbox', { name: `Addresses of ${nic!.mac}` });
    await user.clear(addresses);
    await user.type(addresses, '10.20.9.300');
    await user.click(within(bad).getByRole('button', { name: 'Save network' }));
    await waitFor(() => expect(addresses).toHaveFocus());
    expect(addresses).toHaveAttribute('aria-invalid', 'true');
    expect(addresses).toHaveAccessibleDescription(expect.stringContaining('not an IP address: 10.20.9.300'));
    expect(plan.nic_overrides[m.vm.source_id]?.[nic!.mac!]?.fixed_ips).toEqual(['10.20.9.9']);
    await user.clear(addresses);
    await user.type(addresses, '10.20.9.10');
    expect(addresses).not.toHaveAttribute('aria-invalid');

    // back to the plan's mapping: the VM's entry goes
    await user.click(within(bad).getByRole('button', { name: "Use the plan's mapping" }));
    await waitFor(() => expect(m.vm.source_id in plan.nic_overrides).toBe(false));
  });

  it('shows where a NIC on a network named __proto__ goes, and never crashes (SDD §9.2, §16, review RV23-01)', async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'analytics-db')!;
    m.vm.nics[0]!.network = '__proto__';
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const panel = await screen.findByRole('region', { name: 'Network' }, { timeout: 5000 });
    // the panel says it is loading the plan until the plan is read: its table comes then
    const table = await within(panel).findByRole('table', { name: `NICs of ${m.vm.name}` });
    const row = within(table).getByRole('row', { name: new RegExp(m.vm.nics[0]!.mac!) });
    // "Source" and "On the destination" both read the network's name
    await waitFor(() => expect(row.textContent!.split('__proto__').length - 1).toBe(2));
    // and the editor offers the plan's mapping of it by that name
    await user.click(within(panel).getByRole('button', { name: 'Edit network' }));
    const dialog = await screen.findByRole('dialog', { name: `Network of ${m.vm.name}` });
    expect(within(dialog).getByRole('option', { name: 'As the plan maps it (__proto__)' })).toBeInTheDocument();
  });

  it('names an unmapped VMware NIC on a network named constructor by that name (SDD §7.2, review RV23-01)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.strategy?.startsWith('vmware'))!;
    m.vm.nics[0]!.network = 'constructor';
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const panel = await screen.findByRole('region', { name: 'Network' });
    await waitFor(() => expect(panel).toHaveTextContent("The migration kit keeps the guest's network settings"));
    const [row] = within(panel).getAllByRole('row').slice(1);
    expect(within(row!).getAllByRole('cell').at(-1)).toHaveTextContent('constructor');
  });

  it('says a VMware VM keeps its network settings, with no editor, and names where each NIC goes (SDD §16, §7.2)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.strategy?.startsWith('vmware'))!;
    const plan = server.plans.find((p) => p.id === m.plan_id)!;
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const panel = await screen.findByRole('region', { name: 'Network' });
    await waitFor(() => expect(panel).toHaveTextContent("The migration kit keeps the guest's network settings"));
    expect(within(panel).queryByRole('button', { name: 'Edit network' })).not.toBeInTheDocument();
    expect(within(panel).queryByRole('button', { name: 'Remove the overrides' })).not.toBeInTheDocument();
    // Seamless gives the kit the RHOSO network each port group maps to, and the kit keeps the guest's addresses
    const [nic] = m.vm.nics;
    const [row] = within(panel).getAllByRole('row').slice(1);
    const cells = within(row!).getAllByRole('cell');
    expect(cells.at(-1)).toHaveTextContent(plan.mappings.networks[nic!.network] ?? nic!.network);
    expect(cells.at(-1)).toHaveTextContent(nic!.fixed_ips.join(', ') || 'no fixed IP');
    expect(panel).not.toHaveTextContent('As the migration kit maps it');
  });

  it("names a VMware NIC's mapped network and guest addresses even when an override names others (SDD §16, §7.2)", async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.strategy?.startsWith('vmware'))!;
    const plan = server.plans.find((p) => p.id === m.plan_id)!;
    const [nic] = m.vm.nics;
    // the kit keeps the guest's network settings: an override (which blocks the VM) moves nothing
    plan.nic_overrides = { [m.vm.source_id]: { [nic!.mac!.toLowerCase()]: { network: 'tenant-web', fixed_ips: ['10.20.9.99'] } } };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const panel = await screen.findByRole('region', { name: 'Network' });
    await within(panel).findByRole('button', { name: 'Remove the overrides' });
    const [row] = within(panel).getAllByRole('row').slice(1);
    const where = within(row!).getAllByRole('cell').at(-1)!;
    expect(where).toHaveTextContent(plan.mappings.networks[nic!.network] ?? nic!.network);
    expect(where).toHaveTextContent(nic!.fixed_ips.join(', ') || 'no fixed IP');
    expect(where).not.toHaveTextContent('tenant-web');
    expect(where).not.toHaveTextContent('10.20.9.99');
  });

  it('offers to remove the overrides a VMware VM still has, which block it (SDD §16)', async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = server.migrations.find((x) => x.strategy?.startsWith('vmware'))!;
    const plan = server.plans.find((p) => p.id === m.plan_id)!;
    // an editable plan: validated, nothing of it in flight
    plan.status = 'validated';
    for (const x of server.migrations.filter((y) => y.plan_id === plan.id)) Object.assign(x, { phase: 'ready', downtime_started_at: null, downtime_ended_at: null });
    plan.nic_overrides = { [m.vm.source_id]: { 'fa:16:3e:00:00:99': { network: 'tenant-web', fixed_ips: null } } };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const panel = await screen.findByRole('region', { name: 'Network' });
    await user.click(await within(panel).findByRole('button', { name: 'Remove the overrides' }));
    await waitFor(() => expect(m.vm.source_id in plan.nic_overrides).toBe(false));
    expect(plan.status).toBe('draft');
    await waitFor(() => expect(within(panel).queryByRole('button', { name: 'Remove the overrides' })).not.toBeInTheDocument());
  });

  it('says why a VMware VM cannot have its overrides removed now, and removes nothing (SDD §12, §16)', async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = server.migrations.find((x) => x.strategy?.startsWith('vmware'))!;
    const plan = server.plans.find((p) => p.id === m.plan_id)!;
    plan.status = 'validated';
    for (const x of server.migrations.filter((y) => y.plan_id === plan.id)) Object.assign(x, { phase: 'ready', downtime_started_at: null, downtime_ended_at: null });
    const entries = { 'fa:16:3e:00:00:99': { network: 'tenant-web', fixed_ips: null } };
    plan.nic_overrides = { [m.vm.source_id]: entries };
    // a viewer: the role says why
    const viewer = renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    let panel = await screen.findByRole('region', { name: 'Network' });
    let remove = await within(panel).findByRole('button', { name: 'Remove the overrides' });
    await waitFor(() => expect(remove).toHaveAccessibleDescription('Requires the operator role.'));
    await user.click(remove);
    expect(plan.nic_overrides[m.vm.source_id]).toEqual(entries);
    viewer.unmount();
    // an operator while a migration of the plan is in flight: the plan's edit rule says why
    m.phase = 'syncing';
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    panel = await screen.findByRole('region', { name: 'Network' });
    remove = await within(panel).findByRole('button', { name: 'Remove the overrides' });
    await waitFor(() => expect(remove).toHaveAccessibleDescription(expect.stringContaining(m.vm.name)));
    await user.click(remove);
    expect(plan.nic_overrides[m.vm.source_id]).toEqual(entries);
  });

  it("marks a network name another project's network carries, and one the cutover cannot resolve (SDD §16)", async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = rhosoMigration(server);
    const inventory = server.inventories['rhoso-prod'] as DestinationInventory;
    const own = inventory.network_details!.find((n) => n.name === 'tenant-web')!;
    inventory.network_details = [...inventory.network_details!, { ...own, id: 'net-tenant-web-2' }];
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const panel = await screen.findByRole('region', { name: 'Network' });
    await user.click(await within(panel).findByRole('button', { name: 'Edit network' }));
    const dialog = await screen.findByRole('dialog', { name: `Network of ${m.vm.name}` });
    const select = within(dialog).getAllByRole('combobox')[0]!;
    expect(await within(select).findByRole('option', { name: "provider-ext (another project's)" })).toBeInTheDocument();
    expect(within(select).getByRole('option', { name: 'tenant-web (several networks)' })).toBeInTheDocument();
    expect(within(select).getByRole('option', { name: 'tenant-app' })).toBeInTheDocument();
    // said under the field too: a narrow select cuts its option's text
    await user.selectOptions(select, 'provider-ext');
    expect(select).toHaveAccessibleDescription("provider-ext is another project's network: the cutover finds it by its name.");
    await user.selectOptions(select, 'tenant-web');
    // the plan's destination provider by name, as the API's preflight says it (SDD §1 naming, plan T6)
    await waitFor(() => expect(select).toHaveAccessibleDescription('Several networks of RHOSO 18.0 — Production are named tenant-web: validation refuses it.'));
    await user.selectOptions(select, 'tenant-app');
    expect(select).not.toHaveAccessibleDescription();
  });

  it("marks another project's network the RHOSO credential may not use, and says why (SDD §16, §6.6)", async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = rhosoMigration(server);
    const inventory = server.inventories['rhoso-prod'] as DestinationInventory;
    // another tenant's private network, which an admin's token would see: never, whatever the roles
    // and the credential's own external network that is not shared: Nova attaches it for the admin role only (review RT-03)
    inventory.networks = { ...inventory.networks, 'tenant-b-private': 1442, 'own-ext': 1500 };
    inventory.network_details = [
      ...inventory.network_details!,
      { id: 'net-tenant-b', name: 'tenant-b-private', mtu: 1442, project_id: 'tenant-b', own: false, shared: false, external: false },
      { id: 'net-own-ext', name: 'own-ext', mtu: 1500, project_id: 'shop', own: true, shared: false, external: true },
    ];
    // a member's token: another project's shared provider-ext is not allowed either
    const destination = server.providers.find((p) => p.id === 'rhoso-prod')!;
    destination.capabilities = { ...destination.capabilities, roles: ['member', 'reader'] };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const panel = await screen.findByRole('region', { name: 'Network' });
    await user.click(await within(panel).findByRole('button', { name: 'Edit network' }));
    const dialog = await screen.findByRole('dialog', { name: `Network of ${m.vm.name}` });
    const select = within(dialog).getAllByRole('combobox')[0]!;
    expect(await within(select).findByRole('option', { name: 'provider-ext (not allowed)' })).toBeInTheDocument();
    expect(within(select).getByRole('option', { name: 'tenant-b-private (not allowed)' })).toBeInTheDocument();
    expect(within(select).getByRole('option', { name: 'tenant-app' })).toBeInTheDocument();
    // said under the field too, as NET_PORT_NOT_PERMITTED says it
    await user.selectOptions(select, 'provider-ext');
    expect(select).toHaveAccessibleDescription(
      "The credential of RHOSO 18.0 — Production may not put a port on provider-ext (project admin): Neutron lets only the admin or advsvc role, or that project, choose a port's address or MAC there, and the credential's token has neither. Validation refuses it.",
    );
    await user.selectOptions(select, 'tenant-b-private');
    expect(select).toHaveAccessibleDescription(
      "The credential of RHOSO 18.0 — Production may not put a port on tenant-b-private (project tenant-b): it is neither shared with the credential's project nor external. Validation refuses it.",
    );
    expect(within(select).getByRole('option', { name: 'own-ext (not allowed)' })).toBeInTheDocument();
    await user.selectOptions(select, 'own-ext');
    expect(select).toHaveAccessibleDescription(
      "The credential of RHOSO 18.0 — Production may not put a port on own-ext (project shop): it is external and not shared, and Nova lets only the admin role attach such a network to a server; the credential's token lacks it. Validation refuses it.",
    );
  });

  it("judges another project's network by the destination's policy profile, as the API does (SDD §16, §21.5; plan T8)", async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = rhosoMigration(server);
    const destination = server.providers.find((p) => p.id === 'rhoso-prod')!;
    // a secure-RBAC destination: the service role takes the port, advsvc no longer
    destination.capabilities = { ...destination.capabilities, policy_profile: 'secure_rbac', roles: ['service', 'member'] };
    const view = renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    let panel = await screen.findByRole('region', { name: 'Network' });
    await user.click(await within(panel).findByRole('button', { name: 'Edit network' }));
    let select = within(await screen.findByRole('dialog', { name: `Network of ${m.vm.name}` })).getAllByRole('combobox')[0]!;
    expect(await within(select).findByRole('option', { name: "provider-ext (another project's)" })).toBeInTheDocument();
    view.unmount();
    destination.capabilities = { ...destination.capabilities, roles: ['advsvc', 'member'] };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    panel = await screen.findByRole('region', { name: 'Network' });
    await user.click(await within(panel).findByRole('button', { name: 'Edit network' }));
    select = within(await screen.findByRole('dialog', { name: `Network of ${m.vm.name}` })).getAllByRole('combobox')[0]!;
    expect(await within(select).findByRole('option', { name: 'provider-ext (not allowed)' })).toBeInTheDocument();
    await user.selectOptions(select, 'provider-ext');
    expect(select).toHaveAccessibleDescription(
      "The credential of RHOSO 18.0 — Production may not put a port on provider-ext (project admin): Neutron's secure-RBAC defaults let only the admin or service role, or that project, choose a port's address or MAC there, and the credential's token has neither. Validation refuses it.",
    );
  });

  it('names the provider whose policy profile is unknown in the picker\'s refusal (SDD §1 naming, review RV23-07)', async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = rhosoMigration(server);
    const destination = server.providers.find((p) => p.id === 'rhoso-prod')!;
    destination.capabilities = { ...destination.capabilities, policy_profile: 'unknown', roles: ['service', 'member'] };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const panel = await screen.findByRole('region', { name: 'Network' });
    await user.click(await within(panel).findByRole('button', { name: 'Edit network' }));
    const select = within(await screen.findByRole('dialog', { name: `Network of ${m.vm.name}` })).getAllByRole('combobox')[0]!;
    await user.selectOptions(select, await within(select).findByRole('option', { name: 'provider-ext (not allowed)' }));
    expect(select).toHaveAccessibleDescription(
      'The credential of RHOSO 18.0 — Production may not put a port on provider-ext (project admin): the policy profile of RHOSO 18.0 — Production is unknown, ' +
        "so only the admin role, or that project, may choose a port's address or MAC there, and the credential's token lacks it " +
        '(check RHOSO 18.0 — Production so its series is detected, or declare its policy profile or series). Validation refuses it.',
    );
  });

  it("keeps an override's network that RHOSO no longer lists selected, marked so (SDD §16)", async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = rhosoMigration(server);
    const plan = server.plans.find((p) => p.id === m.plan_id)!;
    const [nic] = m.vm.nics;
    plan.nic_overrides = { [m.vm.source_id]: { [nic!.mac!]: { network: 'rhoso-gone', fixed_ips: null } } };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const panel = await screen.findByRole('region', { name: 'Network' });
    await user.click(await within(panel).findByRole('button', { name: 'Edit network' }));
    const dialog = await screen.findByRole('dialog', { name: `Network of ${m.vm.name}` });
    const select = within(dialog).getByRole('combobox', { name: `Destination network of ${nic!.mac}` });
    expect(await within(select).findByRole('option', { name: 'rhoso-gone (not on the destination)' })).toBeInTheDocument();
    expect(select).toHaveValue('rhoso-gone');
    // said under the field too: a narrow select cuts its option's text
    await waitFor(() => expect(select).toHaveAccessibleDescription('rhoso-gone does not exist in RHOSO 18.0 — Production: validation refuses it.'));
    await user.click(within(dialog).getByRole('button', { name: 'Save network' }));
    await waitFor(() => expect(plan.nic_overrides[m.vm.source_id]).toEqual({ [nic!.mac!]: { network: 'rhoso-gone', fixed_ips: null } }));
    expect(plan.status).toBe('draft');
  });

  it('announces why Save probes was refused from a live region already in the dialog (SDD §16)', async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'analytics-db')!;
    const plan = server.plans.find((p) => p.id === m.plan_id)!;
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const panel = await screen.findByRole('region', { name: 'Verification' });
    await user.click(await within(panel).findByRole('button', { name: 'Edit probes' }));
    const dialog = await screen.findByRole('dialog', { name: 'Application probes of analytics-db' });
    await user.click(within(dialog).getByRole('button', { name: 'Add probe' }));
    const port = within(dialog).getAllByRole('spinbutton', { name: /^probe \d+ port$/i }).at(-1)!;
    await user.clear(port);
    await user.type(port, '70000');
    const regions = within(dialog).getAllByRole('status');
    const before = structuredClone(plan.probe_overrides);
    await user.click(within(dialog).getByRole('button', { name: 'Save probes' }));
    const error = await within(dialog).findByText(/use a port from 1 to 65535\./);
    // a live region inserted together with its text is not reliably read
    expect(regions).toContain(error.closest('[role="status"]'));
    expect(plan.probe_overrides).toEqual(before);
  });

  it('moves focus to Edit probes when Use suggested probe takes its suggestion away (SDD §16)', async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'analytics-node-1')!;
    const plan = server.plans.find((p) => p.id === m.plan_id)!;
    plan.verification = { ...plan.verification, app_probes: [] };
    m.suggested_probes = [{ kind: 'tcp', port: 5432, path: '/', expect_status: null }];
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const panel = await screen.findByRole('region', { name: 'Verification' });
    const use = await within(panel).findByRole('button', { name: 'Use suggested probe' });
    await user.click(use);
    await user.click(within(await screen.findByRole('alertdialog', { name: 'Probe analytics-node-1 on TCP 5432?' })).getByRole('button', { name: 'Cancel' }));
    expect(use).toHaveFocus();
    await user.click(use);
    const dialog = await screen.findByRole('alertdialog', { name: 'Probe analytics-node-1 on TCP 5432?' });
    await user.click(within(dialog).getByRole('button', { name: 'Use suggested probe' }));
    await waitFor(() => expect(plan.probe_overrides[m.vm.source_id]).toEqual(m.suggested_probes));
    await waitFor(() => expect(use).not.toBeInTheDocument());
    const edit = within(panel).getByRole('button', { name: 'Edit probes' });
    expect(edit).toHaveFocus();

    // back to the plan's (none): the suggestion returns, and a Cancel keeps focus on its button
    await user.click(edit);
    await user.click(within(await screen.findByRole('dialog', { name: 'Application probes of analytics-node-1' })).getByRole('button', { name: "Use the plan's probes" }));
    const again = await within(panel).findByRole('button', { name: 'Use suggested probe' });
    await user.click(again);
    await user.click(within(await screen.findByRole('alertdialog', { name: 'Probe analytics-node-1 on TCP 5432?' })).getByRole('button', { name: 'Cancel' }));
    expect(again).toHaveFocus();
  });

  it('keeps Edit probes from a viewer, saying which role it needs', async () => {
    renderMigration('mig-5d7e2b4a11');
    const panel = await screen.findByRole('region', { name: 'Verification' });
    // the probes show once the plan has loaded
    const edit = await within(panel).findByRole('button', { name: 'Edit probes' });
    expect(edit).toHaveAttribute('aria-disabled', 'true');
    expect(edit).toHaveAccessibleDescription('Requires the operator role.');
  });

  it('tells a person to finalize again, never to roll back, a migration whose finalize began deleting its source, which runs again (SDD §8.1, review RV51-10)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'web-cache-01')!;
    // a finalize that deletes the source failed, and the source watch then saw the source running
    Object.assign(m, { checkpoint: 'finalizing', source_running_at: '2026-10-08T11:00:00Z' });
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'approver', server });
    const alert = await screen.findByRole('alert', { name: 'Source VM running' });
    await waitFor(() =>
      expect(alert).toHaveTextContent('its data diverges from RHOSO 18.0 — Production: its finalize began deleting it - finalize it again, deleting the source (approver).'),
    );
    // the API refuses the rollback (409 "the finalize began deleting the source VM: finalize it again")
    expect(within(alert).queryByText(/roll back/i)).toBeNull();
  });

  it('alerts while the source VM of a completed migration runs again (SDD §8.1, §16, ADV-19)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'web-cache-01')!;
    m.source_running_at = '2026-10-08T11:00:00Z';
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const alert = await screen.findByRole('alert', { name: 'Source VM running' });
    expect(alert).toHaveTextContent('The source VM runs again since');
    await waitFor(() => expect(alert).toHaveTextContent('its data diverges from RHOSO 18.0 — Production: stop it, or roll back.'));
    // the next step names the plan's destination provider too (SDD §1 naming, plan T6)
    const next = screen.getByRole('region', { name: 'Next step' });
    await waitFor(() => expect(next).toHaveTextContent('The source VM runs again, so its data diverges from RHOSO 18.0 — Production. Next:'));
    // a viewer sees the demo control, and why it is not theirs
    const power = await within(next).findByRole('button', { name: 'Power off the source VM (demo)' });
    expect(power).toHaveAttribute('aria-disabled', 'true');
    expect(power).toHaveAccessibleDescription('Requires the operator role.');
  });

  it('says how long a completed migration has waited, and asks for finalize past the plan reminder (ADV-19)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'web-cache-01')!; // completed 8 days ago
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const step = await screen.findByRole('region', { name: 'Next step' });
    await waitFor(() => expect(step).toHaveTextContent('It has waited in Completed longer than the plan allows (72 h): finalize it or roll it back.'));
  });

  it('lets an operator power the source VM on and off in demo mode, to show the alert (SDD §8.1, §16)', async () => {
    const user = userEvent.setup({ delay: null });
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'web-cache-01')!;
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const step = await screen.findByRole('region', { name: 'Next step' });
    await user.click(await within(step).findByRole('button', { name: 'Power on the source VM (demo)' }));
    expect(await within(step).findByRole('button', { name: 'Power off the source VM (demo)' })).toBeInTheDocument();
    expect(server.sourcePower(m.vm.source_id)).toBe('running');
    // the next source watch flags it
    server.tick();
    expect(m.source_running_at).not.toBeNull();
  });

  it('names the advisor decision the hold or the last validation names, whatever its time (SDD §14.6, §16, review RV52-D1)', async () => {
    const server = createTestServer();
    const held = server.migrations.find((m) => m.vm.name === 'analytics-node-2')!;
    const rec = server.recommendations.find((r) => r.id === held.advisor_hold)!;
    // an earlier validation's recommendation, approved, stored at a later time: the clock stepped back since
    const later = (ms: number) => new Date(Date.parse(rec.created_at) + ms).toISOString();
    server.recommendations.push({
      ...rec,
      id: 'rec-c10c5e0beef0',
      created_at: later(3_600_000),
      decision: { ...rec.decision, status: 'approved', reason_code: 'APPROVED_BY_USER', actor: { kind: 'user', id: 'nadia' }, decided_at: later(3_700_000) },
    });
    const route = { route: `/migrations/${held.id}`, path: '/migrations/:migrationId', token: 'viewer', server };
    let view = renderWithApp(<MigrationDetail />, route);
    let approvals = await screen.findByRole('region', { name: 'Approvals' });
    await waitFor(() => expect(approvals).toHaveTextContent('Advisor decision · Migration strategy'));
    expect(approvals).toHaveTextContent('Waits for approval (admin): approve or override it on its recommendation.');
    expect(within(approvals).getByRole('link', { name: 'its recommendation' })).toHaveAttribute('href', `/advisor/recommendations/${rec.id}`);
    expect(approvals).not.toHaveTextContent('Approved by nadia');
    view.unmount();

    // without a hold, the one the last validation stored
    await createTestClient(server, 'admin').post(`/advisor/recommendations/${rec.id}/approve`, {});
    const after = server.migrations.find((m) => m.id === held.id)!;
    expect([after.advisor_hold, after.last_recommendation]).toEqual([null, rec.id]);
    view = renderWithApp(<MigrationDetail />, route);
    approvals = await screen.findByRole('region', { name: 'Approvals' });
    await waitFor(() => expect(approvals).toHaveTextContent('Approved by rina'));
    expect(approvals).not.toHaveTextContent('Approved by nadia');
    view.unmount();
  });

  it('names an advisor decision whose recommendation is not on the loaded page, never leaving it out (SDD §16, PR #58 review)', async () => {
    const server = createTestServer();
    const held = server.migrations.find((m) => m.vm.name === 'analytics-node-2')!;
    held.advisor_hold = 'rec-0123456789ab'; // beyond the newest the panel loads, or not found
    renderWithApp(<MigrationDetail />, { route: `/migrations/${held.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const approvals = await screen.findByRole('region', { name: 'Approvals' });
    await waitFor(() => expect(approvals).toHaveTextContent('Advisor decision · Migration strategy'));
    expect(approvals).toHaveTextContent('is not among the recommendations loaded here');
    expect(within(approvals).getByRole('link', { name: 'see it' })).toHaveAttribute('href', '/advisor/recommendations/rec-0123456789ab');
  });

  it('names the kind of every approval, the advisor decision among them (SDD §16, ADV-20)', async () => {
    const server = createTestServer();
    const held = server.migrations.find((m) => m.vm.name === 'analytics-node-2')!;
    const route = (m: Migration) => ({ route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    let view = renderWithApp(<MigrationDetail />, route(held));
    let approvals = await screen.findByRole('region', { name: 'Approvals' });
    await waitFor(() => expect(approvals).toHaveTextContent('Advisor decision · Migration strategy'));
    expect(approvals).toHaveTextContent('Waits for approval (admin): approve or override it on its recommendation.');
    expect(within(approvals).getByRole('link', { name: 'its recommendation' })).toHaveAttribute('href', `/advisor/recommendations/${held.advisor_hold}`);
    // its cutover approval is a kind of its own, not given yet
    expect(approvals).toHaveTextContent('No cutover approvals yet.');
    view.unmount();

    // once a person decided: who, and how
    await createTestClient(server, 'admin').post(`/advisor/recommendations/${held.advisor_hold}/approve`, {});
    view = renderWithApp(<MigrationDetail />, route(held));
    approvals = await screen.findByRole('region', { name: 'Approvals' });
    await waitFor(() => expect(approvals).toHaveTextContent('Advisor decision · Migration strategy'));
    expect(approvals).toHaveTextContent('Approved by rina');
    view.unmount();

    // a cutover approval says its kind too
    const erp = server.migrations.find((m) => m.vm.name === 'vm-erp-db-01')!;
    expect(erp.approvals.map((a) => a.actor)).toEqual(['sari']);
    renderWithApp(<MigrationDetail />, route(erp));
    approvals = await screen.findByRole('region', { name: 'Approvals' });
    await waitFor(() => expect(within(approvals).getAllByText('Cutover approval')).toHaveLength(1));
    expect(approvals).toHaveTextContent('Approved by sari');
  });

  it('lands on its findings or estimates when a link names them (SDD §16, ADV-02)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'analytics-db')!;
    for (const part of ['findings', 'estimates'] as const) {
      const view = renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}#${part}`, path: '/migrations/:migrationId', token: 'viewer', server });
      await screen.findByRole('heading', { level: 1, name: 'analytics-db' });
      const target = await waitFor(() => {
        const element = document.getElementById(part);
        expect(element).not.toBeNull();
        return element!;
      });
      await waitFor(() => expect(target).toHaveFocus());
      expect(within(target).getByRole('heading', { level: 2, name: part === 'findings' ? 'Findings' : 'Estimates' })).toBeInTheDocument();
      view.unmount();
    }
  });

  it("shows each hook's run on the timeline", async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'web-cache-01')!;
    // the network cut-over's steps as the control plane records them (SDD §8.2-§8.5)
    const action = (message: string, data: Record<string, unknown>) =>
      server.emit({ kind: 'migration.action', plan_id: m.plan_id, migration_id: m.id, actor: 'orchestrator', message, data });
    const hook = (name: string, kind: string, point: string, outcome: string, duration_s: number, detail: string | null) =>
      action(`hook ${name} at ${point} ${outcome}`, { action: 'hook', hook: name, kind, point, idempotency_key: `${m.id}:${point}:${name}`, outcome, duration_s, detail });
    hook('warm-cache', 'playbook', 'post_create', 'succeeded', 4.2, null);
    hook('notify-cmdb', 'webhook', 'post_verify', 'failed', 30, 'the webhook answered 503');
    action(`${m.vm.name}: floating IP 203.0.113.80: move succeeded`, { action: 'floating_ip', address: '203.0.113.80', step: 'move', outcome: 'succeeded', detail: null });
    action(`${m.vm.name}: DNS record web-cache-01.example.com.: swap conflict`, {
      action: 'dns',
      name: 'web-cache-01.example.com.',
      step: 'swap',
      outcome: 'conflict',
      detail: 'it holds 192.0.2.9, not 192.0.2.5: left as it is',
    });
    action(`${m.vm.name}: DNS record web-cache-01.example.com.: swap unchanged`, { action: 'dns', name: 'web-cache-01.example.com.', step: 'swap', outcome: 'unchanged', detail: 'the address stays 192.0.2.5' });
    action(`${m.vm.name}: Octavia member 192.0.2.5:80 of pool pool-1: drain failed`, { action: 'lb_member', pool: 'pool-1', address: '192.0.2.5', port: 80, step: 'drain', outcome: 'failed', detail: 'Octavia answered 409' });
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const timeline = await screen.findByRole('list', { name: 'Timeline, newest first' });
    const entry = async (title: string) => (await within(timeline).findByText(title)).closest('li')!;
    // the tone of an entry's icon, never its only sign: the words say the outcome
    const toneOf = (item: HTMLElement) => (Object.keys(TONE_CLASSES) as Array<keyof typeof TONE_CLASSES>).filter((tone) => [...item.children].some((child) => child.classList.contains(TONE_CLASSES[tone].text)));

    // a hook's run: its name, point and outcome, with its kind, duration and detail under it (SDD §16)
    const ran = await entry('Hook warm-cache at post_create: Succeeded');
    expect(within(ran).getByText('Playbook · 4.2 s')).toBeInTheDocument();
    expect(toneOf(ran)).toEqual(['success']);
    const failed = await entry('Hook notify-cmdb at post_verify: Failed');
    expect(within(failed).getByText('Webhook · 30 s · the webhook answered 503')).toBeInTheDocument();
    expect(toneOf(failed)).toEqual(['danger']);
    // a floating IP's, a DNS swap's or an Octavia member's step as its event words it, with its detail
    const moved = await entry(`${m.vm.name}: floating IP 203.0.113.80: move succeeded`);
    expect(toneOf(moved)).toEqual(['success']);
    const conflict = await entry(`${m.vm.name}: DNS record web-cache-01.example.com.: swap conflict`);
    expect(within(conflict).getByText('it holds 192.0.2.9, not 192.0.2.5: left as it is')).toBeInTheDocument();
    expect(toneOf(conflict)).toEqual(['warning']);
    const unchanged = await entry(`${m.vm.name}: DNS record web-cache-01.example.com.: swap unchanged`);
    expect(within(unchanged).getByText('the address stays 192.0.2.5')).toBeInTheDocument();
    expect(toneOf(unchanged)).toEqual(['warning']);
    const drain = await entry(`${m.vm.name}: Octavia member 192.0.2.5:80 of pool pool-1: drain failed`);
    expect(within(drain).getByText('Octavia answered 409')).toBeInTheDocument();
    expect(toneOf(drain)).toEqual(['danger']);
    // each with the network Technology Preview badge, which no other entry carries
    for (const item of [ran, failed, moved, conflict, unchanged, drain]) expect(within(item).getByText('Technology Preview')).toBeInTheDocument();
    expect(within(timeline).getAllByText('Technology Preview')).toHaveLength(6);
  });

  it('shows the DNS tail apart from the downtime, with the network badge (SDD §9.1, §16, plan task N12c)', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'web-cache-01')!;
    m.estimate = { ...m.estimate!, dns_tail_s: 300 };
    const view = renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const panel = await screen.findByRole('region', { name: /^Downtime/ });
    const tail = within(panel).getByText(/^DNS tail/).closest('p')!;
    expect(tail).toHaveTextContent("DNS tail 5m 00s: after the swap, resolvers may still answer with the old address for up to the record's TTL; not part of the downtime.");
    expect(within(tail).getByText('Technology Preview')).toBeInTheDocument();
    // not a part of the downtime
    expect(within(panel).getByLabelText('Estimated downtime, by part')).not.toHaveTextContent(/DNS/);
    view.unmount();

    // none without a DNS target or a record read
    m.estimate = { ...m.estimate, dns_tail_s: null };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const again = await screen.findByRole('region', { name: /^Downtime/ });
    expect(within(again).queryByText(/^DNS tail/)).not.toBeInTheDocument();
  });

  it('offers keyboard-friendly section jumps on long migration pages', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.vm.name === 'analytics-db')!;
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    await screen.findByRole('heading', { level: 1, name: 'analytics-db' });
    const nav = screen.getByRole('navigation', { name: 'Migration sections' });
    expect(within(nav).getByRole('link', { name: 'Network' })).toHaveAttribute('href', '#network');
    expect(within(nav).getByRole('link', { name: 'Timeline' })).toHaveAttribute('href', '#timeline');
    expect(document.getElementById('network')).toHaveAttribute('tabindex', '-1');
    expect(document.getElementById('timeline')).toHaveAttribute('tabindex', '-1');
  });

  it('shows no demo power control outside demo mode', async () => {
    const server = createTestServer();
    server.health = { ...server.health, demo: false, demo_speed: null };
    const m = server.migrations.find((x) => x.vm.name === 'web-cache-01')!;
    const { queryClient } = renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'operator', server });
    const step = await screen.findByRole('region', { name: 'Next step' });
    await within(step).findByRole('group', { name: /migration actions/i });
    // once the control plane said it is not in demo mode
    await waitFor(() => expect(queryClient.getQueryData(queryKeys.health)).toMatchObject({ demo: false }));
    expect(within(step).queryByRole('button', { name: /source VM \(demo\)/ })).not.toBeInTheDocument();
  });

  it("drops the events streamed for the migration it showed before when it shows another one (SDD §16)", async () => {
    const server = createTestServer();
    const first = server.migrations.find((x) => x.vm.name === 'web-01')!;
    const second = server.migrations.find((x) => x.vm.name === 'web-cache-01')!;
    let go: (to: string) => void = () => {};
    function Page() {
      go = useNavigate();
      return <MigrationDetail />;
    }
    renderWithApp(
      <Routes>
        <Route path="/migrations/:migrationId" element={<Page />} />
      </Routes>,
      { route: `/migrations/${first.id}`, token: 'viewer', server, live: true },
    );
    const timeline = await screen.findByRole('list', { name: 'Timeline, newest first' });
    await waitFor(() => expect(server.subscriberCount).toBeGreaterThan(0));
    server.emit({ kind: 'migration.action', plan_id: first.plan_id, migration_id: first.id, actor: 'rina', message: `${first.vm.name}: streamed note`, data: {} });
    expect(await within(timeline).findByText(`${first.vm.name}: streamed note`)).toBeInTheDocument();
    // the same page, another migration: what streamed for the first is not on its timeline
    act(() => go(`/migrations/${second.id}`));
    expect(await screen.findByRole('heading', { level: 1, name: second.vm.name })).toBeInTheDocument();
    await within(await screen.findByRole('list', { name: 'Timeline, newest first' })).findAllByRole('listitem');
    expect(screen.queryByText(`${first.vm.name}: streamed note`)).not.toBeInTheDocument();
  });

  it("streams the running step's output into its Live output panel (SDD §4, §16)", async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.phase === 'precopy' || x.phase === 'syncing');
    if (!m) throw new Error('fixture: a migration whose step runs');
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server, live: true });
    await screen.findByRole('heading', { level: 1, name: m.vm.name });
    const nav = screen.getByRole('navigation', { name: 'Migration sections' });
    expect(within(nav).getByRole('link', { name: 'Live output' })).toHaveAttribute('href', '#live-output');
    const panel = screen.getByRole('region', { name: /^Live output/ });
    expect(within(panel).getByText("Waiting for the step's output")).toBeInTheDocument();
    await waitFor(() => expect(server.subscriberCount).toBeGreaterThan(0));
    const event = { plan_id: m.plan_id, migration_id: m.id, actor: 'orchestrator', data: {} };
    server.emit({ ...event, kind: 'migration.log', message: 'running import_workloads_precopy.yml' }, false);
    server.emit({ ...event, kind: 'migration.log', message: 'TASK [os_migrate.os_migrate.import_workloads_warm : Snapshot the workload] ***' }, false);
    const log = await within(panel).findByRole('log', { name: `Live output of ${m.vm.name}` });
    expect(await within(log).findByText('TASK [os_migrate.os_migrate.import_workloads_warm : Snapshot the workload]')).toBeInTheDocument();
    expect(within(within(panel).getByRole('group', { name: 'Running now' })).getByText('import_workloads_precopy.yml')).toBeInTheDocument();
  });
});

describe("each disk's extent use on the migration page (SDD §16, §28.5, plan task CE10)", () => {
  it('names a disk whose extents missed changes', async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.strategy === 'warm' && x.phase === 'awaiting_cutover' && x.sync_passes.length >= 2);
    if (!m) throw new Error('fixture: a warm migration awaiting cutover');
    const vda = m.vm.disks[0]!;
    const last = m.sync_passes.at(-1)!;
    last.extents = { [vda.device ?? vda.id]: { mode: 'checked', reason: null, query_s: 9.5, missed: 3, assumed_zero: false } };
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const disks = await screen.findByRole('list', { name: 'Disks' });
    const row = within(disks).getByText(vda.device ?? vda.id, { exact: false }).closest('li')!;
    expect(row).toHaveTextContent('Extents missed 3 chunks: scans in full from now on');
    // changed-extent tracking passed its lab cases: no Technology Preview badge (SDD §16, §28.11)
    expect(within(row).queryByText('Technology Preview')).not.toBeInTheDocument();
  });

  it("marks each disk from the latest pass that recorded its use, and nothing on a plan that does not track (SDD §16)", async () => {
    const server = createTestServer();
    const m = server.migrations.find((x) => x.strategy === 'warm' && x.phase === 'awaiting_cutover' && x.sync_passes.length >= 2);
    if (!m) throw new Error('fixture: a warm migration awaiting cutover');
    const vda = m.vm.disks[0]!;
    const device = vda.device ?? vda.id;
    m.sync_passes.at(-1)!.extents = { [device]: { mode: 'read', reason: null, query_s: 8.1, missed: 0, assumed_zero: false } };
    const { unmount } = renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const disks = await screen.findByRole('list', { name: 'Disks' });
    expect(within(disks).getByText(device, { exact: false }).closest('li')).toHaveTextContent('Extents read');
    unmount();
    for (const p of m.sync_passes) p.extents = {};
    renderWithApp(<MigrationDetail />, { route: `/migrations/${m.id}`, path: '/migrations/:migrationId', token: 'viewer', server });
    const again = await screen.findByRole('list', { name: 'Disks' });
    expect(again).not.toHaveTextContent(/Extents/);
  });
});
