import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { LiveContext, LiveEventHub } from '../api/live';
import type { Event } from '../api/types';
import { LiveOutput } from './LiveOutput';

function line(message: string, ts: string, migrationId = 'mig-1'): Event {
  return { seq: 0, ts, kind: 'migration.log', plan_id: 'plan-1', migration_id: migrationId, actor: 'orchestrator', message, data: {} };
}

function setup(running: boolean, hub = new LiveEventHub()) {
  hub.setStatus('open');
  const view = render(
    <LiveContext.Provider value={hub}>
      <LiveOutput migrationId="mig-1" vmName="web-01" running={running} />
    </LiveContext.Provider>,
  );
  return { hub, ...view };
}

describe('LiveOutput (SDD §16)', () => {
  it('says that the output streams while a step runs and is not stored', () => {
    setup(false);
    expect(screen.getByText('No step is running')).toBeInTheDocument();
    expect(screen.getByText(/The timeline keeps what happened/)).toBeInTheDocument();
  });

  it('waits for a running step that printed nothing yet, which a long copy does for minutes', () => {
    setup(true);
    expect(screen.getByText("Waiting for the step's output")).toBeInTheDocument();
    expect(screen.getByText(/a long copy prints nothing for minutes/)).toBeInTheDocument();
  });

  it('streams the lines of its own migration, and names the playbook and the task running now', () => {
    const { hub } = setup(true);
    act(() => {
      hub.publish(line('running import_workloads_precopy.yml', '2026-12-13T01:00:00Z'));
      hub.publish(line('TASK [os_migrate.os_migrate.import_workloads_warm : Snapshot the workload] ****', '2026-12-13T01:00:05Z'));
      hub.publish(line('a line of another migration', '2026-12-13T01:00:06Z', 'mig-2'));
      hub.publish(line('fatal: [localhost]: FAILED! => {"msg": "No image found"}', '2026-12-13T01:00:09Z'));
    });
    const log = screen.getByRole('log', { name: 'Live output of web-01' });
    const items = within(log).getAllByRole('listitem');
    expect(items.map((i) => i.textContent)).toEqual([
      expect.stringContaining('running import_workloads_precopy.yml'),
      expect.stringContaining('TASK [os_migrate.os_migrate.import_workloads_warm : Snapshot the workload]'),
      expect.stringContaining('fatal: [localhost]: FAILED!'),
    ]);
    expect(items[1]?.textContent).not.toContain('****');
    expect(items[2]).toHaveAttribute('data-kind', 'error');
    const now = screen.getByRole('group', { name: 'Running now' });
    expect(within(now).getByText('import_workloads_precopy.yml')).toBeInTheDocument();
    expect(within(now).getByText('import_workloads_warm : Snapshot the workload')).toBeInTheDocument();
    expect(screen.queryByText('a line of another migration')).not.toBeInTheDocument();
  });

  it('names no playbook it has not seen, as on a dashboard opened mid-step', () => {
    const { hub } = setup(true);
    act(() => hub.publish(line('TASK [os_migrate.os_migrate.import_workloads : Export the workload volumes] ***', '2026-12-13T01:00:00Z')));
    const now = screen.getByRole('group', { name: 'Running now' });
    expect(within(now).getByText('import_workloads : Export the workload volumes')).toBeInTheDocument();
    expect(within(now).queryByText('Playbook')).not.toBeInTheDocument();
  });

  it('shows the lines that arrived before the page opened, while the dashboard was open', () => {
    const hub = new LiveEventHub();
    hub.publish(line('running export_workloads.yml', '2026-12-13T01:00:00Z'));
    setup(true, hub);
    expect(screen.getByText('running export_workloads.yml')).toBeInTheDocument();
  });

  it('shows the task headings alone on request, and clears the lines it keeps', () => {
    const { hub } = setup(true);
    act(() => {
      hub.publish(line('TASK [a : first] ***', '2026-12-13T01:00:00Z'));
      hub.publish(line('ok: [localhost]', '2026-12-13T01:00:01Z'));
    });
    const tasksOnly = screen.getByRole('button', { name: 'Tasks only' });
    expect(tasksOnly).toHaveAttribute('aria-pressed', 'false');
    fireEvent.click(tasksOnly);
    expect(tasksOnly).toHaveAttribute('aria-pressed', 'true');
    expect(screen.queryByText('ok: [localhost]')).not.toBeInTheDocument();
    expect(screen.getByText('TASK [a : first]')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
    expect(hub.log.lines('mig-1')).toEqual([]);
    expect(screen.getByText("Waiting for the step's output")).toBeInTheDocument();
  });

  it('copies the lines it shows', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const { hub } = setup(true);
    act(() => {
      hub.publish(line('running export_workloads.yml', '2026-12-13T01:00:00Z'));
      hub.publish(line('ok: [localhost]', '2026-12-13T01:00:01Z'));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Copy' }));
    });
    expect(writeText).toHaveBeenCalledWith(expect.stringMatching(/running export_workloads\.yml\n.*ok: \[localhost\]$/));
    expect(await screen.findByText('Copied 2 lines.')).toBeInTheDocument();
  });

  it('follows the newest line until the reader scrolls back, and offers to jump back', () => {
    const { hub } = setup(true);
    const follow = screen.getByRole('button', { name: 'Follow' });
    expect(follow).toHaveAttribute('aria-pressed', 'true');
    fireEvent.click(follow);
    expect(follow).toHaveAttribute('aria-pressed', 'false');
    act(() => hub.publish(line('a new line', '2026-12-13T01:00:00Z')));
    fireEvent.click(screen.getByRole('button', { name: 'Jump to the newest line' }));
    expect(follow).toHaveAttribute('aria-pressed', 'true');
  });
});
