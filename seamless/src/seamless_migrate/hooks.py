"""The hook runner (SDD §7.2 Hooks, §13.3, §23.3, plan task N4): how a catalog hook runs at a
migration's point - the context document it gets, its idempotency key, a playbook's or a webhook's
run bounded by its timeout, and the ``migration.action`` that records it."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx

from .ai.redaction import redact, redact_cut
from .config import Settings
from .domain.models import (
    Event,
    Hook,
    HookPoint,
    Migration,
    Plan,
    Provider,
    hook_secret_name,
    utcnow,
)
from .events import new_event
from .executors.ansible import (
    ansible_env,
    ansible_temp,
    ansible_yaml,
    failure_detail,
    is_failure_line,
    stop_process_group,
)
from .executors.base import ProcessGroups
from .security.destinations import NOT_ALLOWED, DestinationNotAllowed, check_destination_async
from .security.secret_store import SecretStoreError, secret_store
from .security.secrets import SecretNotFound, read_secret
from .store import ConflictError, NotFound

#: how many of a playbook's last lines a failure's detail is looked for in
_TAIL_LINES = 400
#: a line of a playbook's output read whole up to this size, in pieces above it
_LINE_LIMIT = 2**22

Log = Callable[[str], Awaitable[None]]


def idempotency_key(migration_id: str, attempt: int, point: str) -> str:
    """The key every run of a point within an attempt shares (SDD §7.2): a resumed step's hooks run
    again with it, and a retry - a new attempt - gets a new one."""
    return f"{migration_id}.{attempt}.{point}"


def context_document(
    migration: Migration,
    plan: Plan,
    point: HookPoint,
    source: Provider,
    destination: Provider,
) -> dict[str, Any]:
    """What a hook gets (SDD §7.2): the migration, its point, both providers, the destination
    server, the addresses before and after, the floating IPs and the key - never a credential."""
    vm = migration.vm
    after = [a for nic in vm.nics for a in plan.nic_target(vm.source_id, nic)[1]]
    return {
        "migration_id": migration.id,
        "attempt": migration.attempts,
        "point": point,
        "plan_id": plan.id,
        "vm_name": vm.name,
        "source": {"id": source.id, "label": source.label},
        "destination": {"id": destination.id, "label": destination.label},
        "server_id": migration.destination_server_id,
        "addresses": {"before": [a for nic in vm.nics for a in nic.fixed_ips], "after": after},
        "floating_ips": [a for nic in vm.nics for a in nic.floating_ips],
        "idempotency_key": idempotency_key(migration.id, migration.attempts, point),
    }


@dataclass
class HookRun:
    """One run of a hook (SDD §7.2): its outcome, and a failure's reason - redacted."""

    hook: str
    kind: str
    point: str
    idempotency_key: str
    outcome: Literal["succeeded", "failed"]
    duration_s: float
    detail: str | None = None


def hook_action_event(migration: Migration, run: HookRun, actor: str = "orchestrator") -> Event:
    """The ``migration.action`` a run records (SDD §4.3, §7.2): never the URL, the secret's name,
    the answer or the output."""
    return new_event(
        "migration.action",
        f"hook {run.hook} at {run.point} {run.outcome}",
        plan_id=migration.plan_id,
        migration_id=migration.id,
        actor=actor,
        data={
            "action": "hook",
            "hook": run.hook,
            "kind": run.kind,
            "point": run.point,
            "idempotency_key": run.idempotency_key,
            "outcome": run.outcome,
            "duration_s": run.duration_s,
            "detail": run.detail,
        },
    )


class _Failed(Exception):
    """A run's failure, by the reason its event names."""


class HookRunner:
    """Runs one hook with a context document (SDD §7.2); ``transport`` stands in for the network in
    tests."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        groups: ProcessGroups | None = None,
    ) -> None:
        self.settings = settings
        self.transport = transport
        #: the book a playbook hook's process group is registered with while it runs (SDD §7.1)
        self.groups = groups if groups is not None else ProcessGroups()

    async def run(
        self, hook: Hook, context: dict[str, Any], run_dir: Path, log: Log | None = None
    ) -> HookRun:
        """Run ``hook`` with ``context`` - a playbook under ``run_dir`` - within its timeout."""
        started = time.monotonic()
        detail: str | None = None
        try:
            if hook.kind == "playbook":
                runner = self._playbook(hook, context, run_dir, log)
            else:
                runner = self._webhook(hook, context)
            await asyncio.wait_for(runner, hook.timeout_s)
        except TimeoutError:
            detail = f"timed out after {hook.timeout_s} s"
        except _Failed as exc:
            detail = str(exc)
        return HookRun(
            hook=hook.name,
            kind=hook.kind,
            point=str(context["point"]),
            idempotency_key=str(context["idempotency_key"]),
            outcome="failed" if detail is not None else "succeeded",
            duration_s=round(time.monotonic() - started, 3),
            detail=detail,
        )

    async def _playbook(
        self, hook: Hook, context: dict[str, Any], run_dir: Path, log: Log | None
    ) -> None:
        """ansible-playbook -i localhost, -c local <playbook> -e @context.yml in the hook's own
        directory, with the executor's credential-free environment (SDD §7.2)."""
        workdir = run_dir / "hooks" / f"{context['point']}-{hook.name}"
        await asyncio.to_thread(_prepare, workdir, ansible_yaml({"seamless_hook": context}))
        try:
            env = await asyncio.to_thread(ansible_env, self.settings)
            # every host of a hook's run is local (-c local): its modules run from the data
            # dir's temp, as the executor's localhost's do (SDD §7.2)
            env["ANSIBLE_REMOTE_TEMP"] = str(ansible_temp(self.settings))
            cmd = [
                self.settings.ansible_playbook,
                "-i", "localhost,",
                "-c", "local",
                str(hook.playbook),
                "-e", "@context.yml",
            ]  # fmt: skip
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(workdir),
                    env=env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                    limit=_LINE_LIMIT,
                )
            except OSError as exc:
                raise _Failed(f"cannot run ansible-playbook: {type(exc).__name__}") from None
            lines: deque[str] = deque(maxlen=_TAIL_LINES)
            # its session's process group, until it ended: a deposition kills it (SDD §7.1)
            self.groups.add(proc.pid)
            try:
                await _read_output(proc, lines, log)
                returncode = await proc.wait()
            finally:
                try:
                    if proc.returncode is None:
                        # a timeout or a cancel: the playbook does not outlive its run (SDD §7.2)
                        await asyncio.shield(stop_process_group(proc))
                finally:
                    self.groups.discard(proc.pid)
        finally:
            await asyncio.to_thread(shutil.rmtree, workdir, True)
        if returncode != 0:
            # picked and written as a step's failing line is (SDD §13.4)
            last = next(
                (ln for ln in reversed(lines) if is_failure_line(ln)), lines[-1] if lines else ""
            )
            detail = redact_cut(failure_detail(last), 500)
            raise _Failed(f"exit {returncode}: {detail}".rstrip(": "))

    async def _webhook(self, hook: Hook, context: dict[str, Any]) -> None:
        """An HTTPS POST of the document with the bearer token of the hook's secret and the
        idempotency key; no redirect followed, any 2xx a success (SDD §7.2, §13.3)."""
        try:
            values = await asyncio.to_thread(read_secret, hook.secret_name, self.settings)
        except SecretNotFound:
            values = {}
        token = values.get("token")
        if not token:
            raise _Failed("its secret holds no token")
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": str(context["idempotency_key"]),
        }
        if self.transport is None:
            # the token goes only where the control plane may connect (SDD §13.5); a test's
            # transport stands in for the network, which it never reaches
            try:
                await check_destination_async(str(hook.url), self.settings, field="url")
            except DestinationNotAllowed:
                raise _Failed(NOT_ALLOWED) from None
        try:
            async with httpx.AsyncClient(
                transport=self.transport, follow_redirects=False, timeout=hook.timeout_s
            ) as client:
                answer = await client.post(str(hook.url), json=context, headers=headers)
        except httpx.HTTPError as exc:
            raise _Failed(type(exc).__name__) from None
        if not 200 <= answer.status_code < 300:
            raise _Failed(f"HTTP {answer.status_code}")


def _prepare(workdir: Path, context_yaml: str) -> None:
    """The hook's run directory (0700) and its context file (0600), written before the run."""
    shutil.rmtree(workdir, ignore_errors=True)
    workdir.mkdir(parents=True, mode=0o700)
    os.chmod(workdir, 0o700)
    fd = os.open(workdir / "context.yml", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(context_yaml)


async def _read_output(
    proc: asyncio.subprocess.Process, lines: deque[str], log: Log | None
) -> None:
    """Each line of the playbook's output, to the migration's log through redact() (SDD §7.2)."""
    assert proc.stdout is not None
    eof = False
    while not eof:
        try:
            raw = await proc.stdout.readuntil(b"\n")
        except asyncio.IncompleteReadError as exc:
            raw, eof = exc.partial, True
        except asyncio.LimitOverrunError:
            raw = await proc.stdout.read(_LINE_LIMIT)
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").rstrip()
        lines.append(line)
        if log is not None and line.strip():
            await log(redact(line))


log = logging.getLogger(__name__)


async def adopt_hook_secrets(db: Any, settings: Settings) -> int:
    """Move the bearer token of each hook an earlier version stored into ``hook-{name}`` and drop
    the name it was read from (SDD §13.3): a hook named its secret before 0.5.0, and every role
    read that name - or a token typed in its place. A secret that holds no token is dropped with
    its name; one the store cannot read or take now keeps its name for the next start, and the
    hook reads it there meanwhile. Returns how many hooks changed; no line names a secret."""
    changed = 0
    for hook in await db.list("hook", Hook):
        if hook.secret is None:
            continue
        moved = False
        try:
            values = await asyncio.to_thread(read_secret, hook.secret, settings)
            token = values.get("token")
            if token and hook.secret != hook_secret_name(hook.name):
                store = secret_store(settings)
                await asyncio.to_thread(
                    store.write,
                    hook_secret_name(hook.name),
                    {"token": token},
                    {"seamless.io/hook": hook.name},
                )
            moved = bool(token)
        except (SecretNotFound, SecretStoreError) as exc:
            log.warning(
                "hook %s keeps the secret an earlier version named: %s",
                hook.name,
                type(exc).__name__,
            )
            continue

        try:
            fresh, version = await db.get_versioned("hook", hook.name, Hook)
            update: dict[str, Any] = {"secret": None}
            if moved and fresh.secret_updated_at is None:
                update["secret_updated_at"] = utcnow()
            await db.put("hook", fresh.model_copy(update=update), expected_version=version)
        except (ConflictError, NotFound):
            continue  # an admin changed or deleted it meanwhile: the next start looks again
        changed += 1
        if not moved:
            log.warning(
                "hook %s named a secret that holds no token: set one with PUT /hooks/%s/secret",
                hook.name,
                hook.name,
            )
    return changed
