import { describe, expect, it, vi } from 'vitest';
import { LiveEventHub } from './live';
import { classifyLine, currentActivity, LOG_LINES_KEPT, LOG_MIGRATIONS_KEPT, MigrationLogStore, shortTask } from './liveLog';
import type { Event } from './types';

function logEvent(migrationId: string | null, message: string, ts = '2026-12-13T01:00:00Z', kind = 'migration.log'): Event {
  return { seq: 0, ts, kind, plan_id: 'plan-1', migration_id: migrationId, actor: 'orchestrator', message, data: {} };
}

describe('MigrationLogStore (SDD §4, §16)', () => {
  it('keeps the migration.log lines of each migration, in order, and nothing else', () => {
    const store = new MigrationLogStore();
    store.append(logEvent('mig-a', 'running export_workloads.yml'));
    store.append(logEvent('mig-b', 'running import_workloads.yml'));
    store.append(logEvent('mig-a', 'TASK [os_migrate.os_migrate.export_workloads : Export workload] ****'));
    store.append(logEvent('mig-a', '42%', '2026-12-13T01:00:01Z', 'migration.progress'));
    store.append(logEvent(null, 'a line of no migration'));
    expect(store.lines('mig-a').map((l) => l.text)).toEqual([
      'running export_workloads.yml',
      'TASK [os_migrate.os_migrate.export_workloads : Export workload] ****',
    ]);
    expect(store.lines('mig-b')).toHaveLength(1);
    expect(store.lines('mig-unknown')).toEqual([]);
  });

  it('keeps the newest lines of a migration and of the most recent migrations alone', () => {
    const store = new MigrationLogStore();
    for (let i = 0; i < LOG_LINES_KEPT + 5; i++) store.append(logEvent('mig-a', `line ${i}`));
    const lines = store.lines('mig-a');
    expect(lines).toHaveLength(LOG_LINES_KEPT);
    expect(lines[0]?.text).toBe('line 5');
    expect(lines.at(-1)?.text).toBe(`line ${LOG_LINES_KEPT + 4}`);
    for (let i = 0; i < LOG_MIGRATIONS_KEPT; i++) store.append(logEvent(`mig-${i}`, 'x'));
    // mig-a wrote before every other one: it is the one dropped
    expect(store.lines('mig-a')).toEqual([]);
    expect(store.lines('mig-0')).toHaveLength(1);
  });

  it('returns the same list until a line arrives, and tells its subscribers', () => {
    const store = new MigrationLogStore();
    const listener = vi.fn();
    const unsubscribe = store.subscribe(listener);
    store.append(logEvent('mig-a', 'one'));
    const first = store.lines('mig-a');
    expect(store.lines('mig-a')).toBe(first);
    expect(listener).toHaveBeenCalledTimes(1);
    store.clear('mig-a');
    expect(store.lines('mig-a')).toEqual([]);
    expect(listener).toHaveBeenCalledTimes(2);
    unsubscribe();
    store.append(logEvent('mig-a', 'two'));
    expect(listener).toHaveBeenCalledTimes(2);
  });

  it('is filled by the live event hub', () => {
    const hub = new LiveEventHub();
    hub.publish(logEvent('mig-a', 'running export_workloads.yml'));
    expect(hub.log.lines('mig-a').map((l) => l.text)).toEqual(['running export_workloads.yml']);
  });
});

describe('currentActivity', () => {
  it('names the playbook and the task the step runs now, and since when', () => {
    const store = new MigrationLogStore();
    store.append(logEvent('m', 'running export_workloads.yml', '2026-12-13T01:00:00Z'));
    store.append(logEvent('m', 'TASK [os_migrate.os_migrate.export_workloads : Export workload] ****', '2026-12-13T01:00:02Z'));
    store.append(logEvent('m', 'running import_workloads_precopy.yml', '2026-12-13T01:00:05Z'));
    store.append(logEvent('m', 'TASK [os_migrate.os_migrate.import_workloads_warm : Snapshot the workload] ***', '2026-12-13T01:00:06Z'));
    store.append(logEvent('m', 'ok: [localhost]', '2026-12-13T01:03:00Z'));
    expect(currentActivity(store.lines('m'))).toEqual({
      playbook: 'import_workloads_precopy.yml',
      task: 'os_migrate.os_migrate.import_workloads_warm : Snapshot the workload',
      since: '2026-12-13T01:00:06Z',
      lastLineAt: '2026-12-13T01:03:00Z',
    });
  });

  it('names no task of an earlier playbook', () => {
    const store = new MigrationLogStore();
    store.append(logEvent('m', 'TASK [a : earlier] ***'));
    store.append(logEvent('m', 'running import_workloads.yml', '2026-12-13T01:00:09Z'));
    expect(currentActivity(store.lines('m'))).toMatchObject({ playbook: 'import_workloads.yml', task: null, since: '2026-12-13T01:00:09Z' });
    expect(currentActivity([])).toEqual({ playbook: null, task: null, since: null, lastLineAt: null });
  });
});

describe('line helpers', () => {
  it('shortens a collection task to its role and name', () => {
    expect(shortTask('os_migrate.os_migrate.export_workloads : Export workload')).toBe('export_workloads : Export workload');
    expect(shortTask('Gather facts')).toBe('Gather facts');
  });

  it('classifies a line by what Ansible printed', () => {
    expect(classifyLine('TASK [x : y] *******')).toEqual({ kind: 'task', text: 'TASK [x : y]' });
    expect(classifyLine('PLAY RECAP *********')).toEqual({ kind: 'task', text: 'PLAY RECAP' });
    expect(classifyLine('fatal: [localhost]: FAILED! => {"msg": "x"}').kind).toBe('error');
    expect(classifyLine('ERROR! the playbook could not be found').kind).toBe('error');
    expect(classifyLine('cutover: transient failure (timeout); retry 1/3 in 2 s').kind).toBe('warning');
    expect(classifyLine('changed: [localhost]').kind).toBe('changed');
    expect(classifyLine('ok: [localhost]').kind).toBe('quiet');
    expect(classifyLine('skipping: [localhost]').kind).toBe('quiet');
    expect(classifyLine('running import_workloads.yml').kind).toBe('step');
    expect(classifyLine('anything else').kind).toBe('plain');
  });
});
