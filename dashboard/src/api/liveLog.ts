/**
 * The running steps' output as it streams (SDD §4, §16): `migration.log` is ephemeral - one line of a step's output,
 * redacted by the API, never stored -, so the dashboard keeps what it received since it was opened, per migration, for
 * the migration page's Live output panel.
 */
import type { Event } from './types';

/** The newest lines kept per migration. */
export const LOG_LINES_KEPT = 500;
/** The migrations whose lines are kept: those that wrote last. */
export const LOG_MIGRATIONS_KEPT = 50;

export interface LogLine {
  /** A key of the line in this dashboard alone: the events carry `seq` 0 (SDD §4). */
  key: number;
  at: string;
  text: string;
}

const NONE: readonly LogLine[] = Object.freeze([]);

export class MigrationLogStore {
  private readonly byMigration = new Map<string, readonly LogLine[]>();
  private readonly listeners = new Set<() => void>();
  private counter = 0;

  /** Keeps a `migration.log` event's line; any other event is left alone. */
  append = (event: Event): void => {
    const id = event.migration_id;
    if (event.kind !== 'migration.log' || !id) return;
    const kept = this.byMigration.get(id) ?? NONE;
    const line: LogLine = { key: ++this.counter, at: event.ts, text: event.message };
    const next = kept.length >= LOG_LINES_KEPT ? [...kept.slice(kept.length - LOG_LINES_KEPT + 1), line] : [...kept, line];
    // the map's order is the order they last wrote in: the first one is the one to drop
    this.byMigration.delete(id);
    this.byMigration.set(id, next);
    if (this.byMigration.size > LOG_MIGRATIONS_KEPT) {
      const oldest = this.byMigration.keys().next().value;
      if (oldest !== undefined) this.byMigration.delete(oldest);
    }
    this.notify();
  };

  /** The kept lines of a migration, oldest first: the same list until it changes. */
  lines = (migrationId: string): readonly LogLine[] => this.byMigration.get(migrationId) ?? NONE;

  clear = (migrationId: string): void => {
    if (this.byMigration.delete(migrationId)) this.notify();
  };

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  private notify(): void {
    for (const listener of this.listeners) listener();
  }
}

export interface StepActivity {
  /** The playbook the step runs now: its last `running <playbook>` line (SDD §7.1). */
  playbook: string | null;
  /** The task of that playbook that started last, as Ansible names it. */
  task: string | null;
  /** When that task - else that playbook - started. */
  since: string | null;
  /** When the last line arrived. */
  lastLineAt: string | null;
}

const RUNNING = /^running (\S+\.ya?ml)$/;
const TASK = /^TASK \[(.+)\]/;

/** What the step does now, read from its lines: its playbook and that playbook's last task. */
export function currentActivity(lines: readonly LogLine[]): StepActivity {
  let task: string | null = null;
  let taskAt: string | null = null;
  for (let i = lines.length - 1; i >= 0; i--) {
    const line = lines[i];
    if (!line) continue;
    const running = RUNNING.exec(line.text);
    if (running) return { playbook: running[1] ?? null, task, since: taskAt ?? line.at, lastLineAt: lines.at(-1)?.at ?? null };
    if (task === null) {
      const started = TASK.exec(line.text);
      if (started) {
        task = started[1] ?? null;
        taskAt = line.at;
      }
    }
  }
  return { playbook: null, task, since: taskAt, lastLineAt: lines.at(-1)?.at ?? null };
}

/** A collection task without its collection: `os_migrate.os_migrate.export_workloads : X` reads `export_workloads : X`. */
export function shortTask(task: string): string {
  return task.replace(/^[a-z0-9_]+\.[a-z0-9_]+\.(?=[a-z0-9_]+ : )/i, '');
}

export type LineKind = 'task' | 'step' | 'error' | 'warning' | 'changed' | 'quiet' | 'plain';

/** How a line reads: a task or play heading (its trailing stars dropped), a failure, a retry, a result. */
export function classifyLine(text: string): { kind: LineKind; text: string } {
  if (/^(TASK|PLAY|RUNNING HANDLER) \[|^PLAY RECAP/.test(text)) return { kind: 'task', text: text.replace(/\s*\*+\s*$/, '') };
  if (RUNNING.test(text)) return { kind: 'step', text };
  if (/^(fatal|failed):|FAILED!|^ERROR!|UNREACHABLE!/.test(text)) return { kind: 'error', text };
  if (/transient failure|^\[WARNING\]|^WARNING/.test(text)) return { kind: 'warning', text };
  if (/^changed:/.test(text)) return { kind: 'changed', text };
  if (/^(ok|skipping|included):/.test(text)) return { kind: 'quiet', text };
  return { kind: 'plain', text };
}
