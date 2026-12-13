import { ArrowDownToLine, ClipboardCopy, Eraser, ListFilter, ScrollText, TriangleAlert } from 'lucide-react';
import { useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { useLiveHub, useLiveStatus } from '../api/live';
import { classifyLine, currentActivity, shortTask, type LineKind } from '../api/liveLog';
import { cn } from '../lib/cn';
import { formatDateTime, formatDuration, formatRelative, formatTime } from '../lib/format';
import { useNow } from '../lib/useNow';
import { Button } from './Button';
import { EmptyState } from './EmptyState';

/** Each kind of line in its tone, never by colour alone: a task is a heading, a failure keeps its words. */
const LINE_CLASSES: Record<LineKind, string> = {
  task: 'mt-1 font-semibold text-foreground',
  step: 'mt-2 font-semibold text-status-info',
  error: 'text-status-danger',
  warning: 'text-status-warning',
  changed: 'text-foreground',
  quiet: 'text-muted-foreground',
  plain: 'text-foreground',
};

/** The kinds "Tasks only" keeps: what the step started, and what failed. */
const HEADINGS: ReadonlySet<LineKind> = new Set(['task', 'step', 'error']);

const STREAM_NOTES: Partial<Record<string, string>> = {
  connecting: 'Connecting to the live stream.',
  reconnecting: 'Reconnecting to the live stream: lines sent meanwhile are not shown.',
  closed: 'The live stream is closed: no new lines arrive.',
  idle: 'The live stream is closed: no new lines arrive.',
  unauthorized: 'Signed out: no new lines arrive.',
};

/**
 * The running step's output as it streams (SDD §4 `migration.log`, §16 the migration page's Live output): the lines
 * this dashboard received since it was opened - the API stores none -, the playbook and task running now and for how
 * long, with Follow, Tasks only, Copy and Clear.
 */
export function LiveOutput({ migrationId, vmName, running }: { migrationId: string; vmName: string; running: boolean }) {
  const hub = useLiveHub();
  const read = () => hub.log.lines(migrationId);
  const lines = useSyncExternalStore(hub.log.subscribe, read, read);
  const status = useLiveStatus();
  const [tasksOnly, setTasksOnly] = useState(false);
  const [follow, setFollow] = useState(true);
  const [note, setNote] = useState<string | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);

  const activity = useMemo(() => currentActivity(lines), [lines]);
  const shown = useMemo(
    () => lines.map((l) => ({ ...l, ...classifyLine(l.text) })).filter((l) => !tasksOnly || HEADINGS.has(l.kind)),
    [lines, tasksOnly],
  );
  const now = useNow(1000, running && activity.since !== null);

  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (follow && el) el.scrollTop = el.scrollHeight;
  }, [shown, follow]);

  const onScroll = () => {
    const el = scrollRef.current;
    // scrolling back stops following; scrolling to the end follows again
    if (el) setFollow(el.scrollHeight - el.scrollTop - el.clientHeight < 8);
  };

  const copy = async () => {
    const text = shown.map((l) => `${formatTime(l.at)} ${l.text}`).join('\n');
    try {
      await navigator.clipboard.writeText(text);
      setNote(`Copied ${shown.length} ${shown.length === 1 ? 'line' : 'lines'}.`);
    } catch {
      setNote('The browser did not allow copying: select the lines instead.');
    }
  };

  const streamNote = STREAM_NOTES[status];
  const elapsed = activity.since ? Math.max(0, (now - Date.parse(activity.since)) / 1000) : null;

  return (
    <div className="flex flex-col gap-3">
      {running && (activity.playbook || activity.task) && (
        <div role="group" aria-label="Running now" className="rounded-md border border-status-progress/40 bg-status-progress/10 p-3 text-sm">
          <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1">
            {/* a page that joined mid-step has not seen the playbook's line: no row rather than a dash */}
            {activity.playbook && (
              <>
                <dt className="text-muted-foreground">Playbook</dt>
                <dd className="font-mono wrap-anywhere">{activity.playbook}</dd>
              </>
            )}
            <dt className="text-muted-foreground">Task</dt>
            <dd className="font-mono wrap-anywhere" title={activity.task ?? undefined}>
              {activity.task ? shortTask(activity.task) : 'Starting'}
            </dd>
            <dt className="text-muted-foreground">Running for</dt>
            <dd className="num">{formatDuration(elapsed)}</dd>
            <dt className="text-muted-foreground">Last line</dt>
            <dd>
              <time dateTime={activity.lastLineAt ?? undefined} title={formatDateTime(activity.lastLineAt)}>
                {formatRelative(activity.lastLineAt)}
              </time>
            </dd>
          </dl>
        </div>
      )}

      {streamNote && (
        <p className="flex items-start gap-2 text-sm text-status-warning">
          <TriangleAlert aria-hidden className="mt-0.5 size-4 shrink-0" />
          {streamNote}
        </p>
      )}

      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="ghost" icon={ArrowDownToLine} aria-pressed={follow} onClick={() => setFollow((f) => !f)}>
          Follow
        </Button>
        <Button size="sm" variant="ghost" icon={ListFilter} aria-pressed={tasksOnly} onClick={() => setTasksOnly((t) => !t)}>
          Tasks only
        </Button>
        <Button size="sm" variant="ghost" icon={ClipboardCopy} onClick={() => void copy()} disabledReason={shown.length === 0 ? 'No lines to copy.' : null}>
          Copy
        </Button>
        <Button
          size="sm"
          variant="ghost"
          icon={Eraser}
          onClick={() => {
            hub.log.clear(migrationId);
            setNote(null);
          }}
          disabledReason={lines.length === 0 ? 'No lines to clear.' : null}
        >
          Clear
        </Button>
        <span className="ms-auto text-xs text-muted-foreground num">
          {lines.length} {lines.length === 1 ? 'line' : 'lines'} kept
        </span>
      </div>
      <p role="status" className="text-xs text-muted-foreground empty:hidden">
        {note}
      </p>

      {lines.length === 0 ? (
        running ? (
          <EmptyState
            icon={ScrollText}
            title="Waiting for the step's output"
            description="Ansible prints a line as each task starts and ends, so a long copy prints nothing for minutes. Lines sent before this dashboard was opened are not kept."
          />
        ) : (
          <EmptyState
            icon={ScrollText}
            title="No step is running"
            description="The step's output streams here while it runs; it is not stored. The timeline keeps what happened."
          />
        )
      ) : (
        <div className="relative">
          <div
            ref={scrollRef}
            role="region"
            aria-label={`Live output of ${vmName}, scrollable`}
            tabIndex={0}
            onScroll={onScroll}
            className="max-h-96 overflow-auto rounded-md border border-border bg-muted/30 p-2 outline-hidden focus-visible:outline-2 focus-visible:outline-ring"
          >
            <div role="log" aria-label={`Live output of ${vmName}`} aria-live="off">
              <ol className="font-mono text-xs leading-5">
                {shown.map((l) => (
                  <li key={l.key} data-kind={l.kind} className={cn('flex gap-2 whitespace-pre-wrap wrap-anywhere', LINE_CLASSES[l.kind])}>
                    <time dateTime={l.at} title={formatDateTime(l.at)} className="shrink-0 text-muted-foreground num">
                      {formatTime(l.at)}
                    </time>
                    <span>{l.text}</span>
                  </li>
                ))}
              </ol>
            </div>
          </div>
          {!follow && (
            <Button size="sm" variant="secondary" icon={ArrowDownToLine} className="absolute right-3 bottom-3 shadow-sm" onClick={() => setFollow(true)}>
              Jump to the newest line
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
