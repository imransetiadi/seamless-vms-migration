"""Helpers for executor tests: a recording StepContext."""

from __future__ import annotations

from dataclasses import dataclass, field

from seamless_migrate.config import Settings
from seamless_migrate.domain.models import Migration, Plan, Provider, utcnow
from seamless_migrate.executors.base import StepContext


@dataclass
class Recorder:
    progress: list[tuple[float, int, int]] = field(default_factory=list)
    downtime_marks: int = 0
    downtime_at: list = field(default_factory=list)
    downtime_ends: int = 0
    #: each start an open clock was moved to, a shutdown the step read (SDD §5.2, §7.3 step 1)
    downtime_moved: list = field(default_factory=list)
    #: the clock's marks in order: "start", "move", "end"
    clock: list[str] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)

    async def report_progress(self, pct: float, done: int, total: int) -> None:
        self.progress.append((pct, done, total))

    async def mark_downtime_start(self, at=None) -> None:
        self.downtime_marks += 1
        # when the source stopped: the executor's time, or now as the orchestrator would take it
        self.downtime_at.append(at or utcnow())
        self.clock.append("start")

    async def move_downtime_start(self, at) -> None:
        self.downtime_moved.append(at)
        self.clock.append("move")

    async def mark_downtime_end(self) -> None:
        self.downtime_ends += 1
        self.clock.append("end")

    async def log(self, line: str) -> None:
        self.logs.append(line)


def make_ctx(
    plan: Plan,
    migration: Migration,
    source: Provider,
    destination: Provider,
    settings: Settings,
    recorder: Recorder | None = None,
    **options,
) -> tuple[StepContext, Recorder]:
    rec = recorder or Recorder()
    ctx = StepContext(
        plan=plan,
        migration=migration,
        source=source,
        destination=destination,
        settings=settings,
        report_progress=rec.report_progress,
        mark_downtime_start=rec.mark_downtime_start,
        mark_downtime_end=rec.mark_downtime_end,
        log=rec.log,
        move_downtime_start=rec.move_downtime_start,
        options=dict(options),
    )
    return ctx, rec
