"""Project admission, bounded prerequisite probes and guarded queue recovery."""

from __future__ import annotations

import math
import os
import re
import sqlite3
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import (
    blocker_review,
    db,
    locks,
    maintenance,
    recovery_probes,
    runs,
    tasks,
    workflow_state,
    workflows,
    worktrees,
)
from .config import BUILTIN_STAGES, Config, Paths, ProjectConfig, load_config
from .recovery_probes import Request

_KINDS = {"sandbox-db", "worker-access", "lore", "document", "environment", "evidence"}
_PREFIX = re.compile(r"^Operator(?: \(same as [A-Z][A-Z0-9]*-\d+\))?:\s*", re.I)
_HOLD = re.compile(
    r"\b(do not (?:resume|merge)|on hold|hold off|awaiting approval|"
    r"needs? approval|permission to|approve (?:the|this)|product decision)\b"
)
_RECOVERED = "Verified recovery: "
_REPAIR = "Automatic build repair: "


def _legacy(text: str, stage: str | None) -> str:
    """Compatibility with the coding preset's older untagged operator messages."""
    if "?" in text:
        return "human"
    if re.search(r"\blore\b", text) and re.search(r"\btickets?\b|\baccess\b", text):
        return "lore"
    if "agent-docs" in text or "google doc" in text:
        return "document"
    if re.search(r"real[- ](?:member|model|data)|sample bios|live data", text):
        return "evidence"
    if stage == "qa" and re.search(
        r"staging (?:qa )?(?:admin )?(?:login|password)|staging database|"
        r"(?:migration|migrate).{0,100}(?:staging|test database)|/tmp/[^ ]+-qa/",
        text,
        re.S,
    ):
        return "sandbox-db"
    if re.search(r"\b(?:staging|preview|sandbox)\b", text) and re.search(
        r"\b(?:access|credentials?|password|login|logs|inbox|environment|migration)\b", text
    ):
        return "environment"
    return "human"


_RETRY_KINDS = {"worker-interrupted", "integration-pending", "external-merge", "missing-handoff"}


def _retry_kind(project: ProjectConfig, event: tasks.TaskEvent) -> str | None:
    """Only engine failures and trusted merge commands can request replay."""
    if event.actor != tasks.ENSO_ACTOR or not event.run_id:
        return None
    stage = project.stage(event.from_stage or "")
    if not stage or stage.human or stage.integrate:
        return None
    if stage.command:
        if stage.name == "merge" and stage.command == "./merge-pr.sh":
            if blocker_review.ci_timeout(event):
                return "ci-pending"
            if event.message.startswith("Integration pending: "):
                return "integration-pending"
            if event.message == "Stage return limit exhausted; needs a human decision." or (
                event.message.startswith("https://github.com/")
                and "merged with a changed head. Verify the integration" in event.message
            ):
                return "external-merge"
    elif (
        stage.name in {"pm", "build", "qa", "review"}
        and event.payload.get("block") == "failure"
        and event.message == f"run {event.run_id} ended (error): {workflows.NO_HANDOFF}"
    ):
        return "missing-handoff"
    elif (
        stage.name in {"build", "qa", "review"}
        and event.payload.get("block") == "failure"
        and (
            event.message.startswith(f"run {event.run_id} ended (error): enso-worker:")
            or event.message.endswith("(enso stopped)")
            or event.message.startswith(f"run {event.run_id} ended (interrupted (enso exited")
        )
    ):
        return "worker-interrupted"
    return None


def _retry_check(con: sqlite3.Connection, request: Request) -> Check:
    # Count durable, engine-owned resumes, scoped to this stage and incident type.
    n = con.execute(
        "SELECT COUNT(*) FROM _enso_task_events WHERE task_id=? AND kind='moved' "
        "AND actor=? AND from_stage='blocked' AND to_stage=? AND message LIKE ? "
        "AND julianday(created_at) >= julianday('now','-6 hours')",
        (
            request.task.id,
            tasks.ENSO_ACTOR,
            request.event.from_stage,
            _RECOVERED + request.kind + " %",
        ),
    ).fetchone()[0]
    age = time.time() - datetime.fromisoformat(request.event.created_at).timestamp()
    state = "escalated" if n >= 3 else "backoff" if age < (0, 300, 900)[n] else "retry"
    return Check(request, state, n)


def classify(
    project: ProjectConfig, task: tasks.Task, event: tasks.TaskEvent | None, *, coding: bool
) -> str:
    """Only the latest move by a worker can request a prerequisite check."""
    if task.after_ref:
        return "dependency"
    if not event or event.to_stage != "blocked" or event.from_stage != task.previous_stage:
        return "human"
    if coding and (kind := _retry_kind(project, event)):
        return kind
    block = event.payload.get("block")
    if block in ("failure", "approval", "stopped"):
        return str(block)
    stage = project.stage(event.from_stage or "")
    if (
        block != "decision"
        or event.payload.get("move") != "block"
        or not stage
        or stage.human
        or stage.command
        or stage.integrate
        or not event.run_id
        or not event.actor.startswith(f"job:{project.workspace}:")
    ):
        return "human"
    message = event.message.strip()
    if not _PREFIX.match(message):
        return "human"
    text = _PREFIX.sub("", message).lower()
    if _HOLD.search(text):
        return "human"
    if coding and stage.name in {"build", "review", "qa"} and blocker_review.dependency(message):
        return "pr-dependency"
    tag = re.match(r"\[([a-z-]+)\](?:\s|$)", text)
    if tag:
        return tag[1] if tag[1] in _KINDS else "human"
    if coding and stage.name in {"qa", "review", "build"}:
        return _legacy(text, stage.name)
    return "human"


def _latest(con: sqlite3.Connection, task: tasks.Task) -> tasks.TaskEvent | None:
    row = con.execute(
        "SELECT * FROM _enso_task_events WHERE task_id=? AND kind='moved' ORDER BY id DESC LIMIT 1",
        (task.id,),
    ).fetchone()
    if row is None and task.after_ref:
        row = con.execute(
            "SELECT * FROM _enso_task_events WHERE task_id=? AND kind='created'", (task.id,)
        ).fetchone()
    return tasks._event(row) if row else None


def _available(con: sqlite3.Connection, request: Request) -> bool:
    task = request.task
    # interrupt() itself flags engine failures. Preserve an operator's later flag.
    if (
        request.kind in blocker_review.GITHUB
        and con.execute(
            "SELECT 1 FROM _enso_task_events WHERE task_id=? AND id>? AND kind='noted' "
            "AND actor<>? LIMIT 1",
            (task.id, request.event.id, tasks.ENSO_ACTOR),
        ).fetchone()
    ):
        return False
    if task.attention and (
        request.kind not in {"failure", "worker-interrupted", "external-merge", "missing-handoff"}
        or con.execute(
            "SELECT 1 FROM _enso_task_events WHERE task_id=? AND id>? AND kind='noted' "
            "AND json_extract(payload, '$.attention')=1 LIMIT 1",
            (task.id, request.event.id),
        ).fetchone()
    ):
        return False
    return not (
        task.workflow_version != 2
        or task.claim_run_id
        or task.claim_actor
        or task.after_ref
        or tasks._pending(con, task.ref)
        or con.execute(
            "SELECT 1 FROM _enso_workflow_transactions WHERE task_ref=? "
            "AND status IN ('working','submitted','checking','repairing')",
            (task.ref,),
        ).fetchone()
    )


def _timestamp(data: dict[str, Any], key: str) -> float:
    value = data.get(key, 0)
    if type(value) not in (int, float) or not 0 <= value < math.inf:
        raise ValueError("invalid recovery timestamp")
    return value


def _active(project: ProjectConfig, stage: str) -> bool:
    return stage not in BUILTIN_STAGES and stage != "signoff" and stage not in project.human_stages


def require_slot(
    con: sqlite3.Connection,
    config: Config,
    project: ProjectConfig,
    actor: str,
    target: str,
    previous: str | None = None,
) -> None:
    """Check coding admission inside the transaction that consumes the slot.

    Maintenance drops ENSO_RUN_ID for operator actions but retains its job identity.
    Native recovery uses its own capacity check and can spend its reservation.
    """
    raw = os.environ.get("WORKFLOW_WIP_LIMIT")
    prefix = f"job:{project.workspace}:{project.key.lower()}-lore-"
    if raw is None or actor not in (prefix + "dispatch", prefix + "maintenance"):
        return
    if not _active(project, target) or (previous and _active(project, previous)):
        return
    if not raw.isascii() or not raw.isdecimal() or int(raw) < 1:
        raise tasks.TaskError("WORKFLOW_WIP_LIMIT must be a positive integer")
    limit = int(raw)
    active, _ = _counts(con, project)
    if active < limit - 1:
        return
    queue = Queue(config.paths, project, limit, coding=True)
    checks = (check for _, check in queue._blocked(con) if check is not None)
    if active >= limit or queue._reserved(checks):
        raise tasks.TaskError(
            f"{project.key} has no available slot (limit {limit}); retry next tick"
        )


def _counts(con: sqlite3.Connection, project: ProjectConfig) -> tuple[int, int]:
    active = waiting = 0
    for stage, amount in con.execute(
        "SELECT stage,count(*) FROM _enso_tasks WHERE workspace=? AND project=? GROUP BY stage",
        (project.workspace, project.key),
    ):
        if stage in project.human_stages or stage == "signoff":
            waiting += amount
        elif _active(project, stage):
            active += amount
    return active, waiting


@dataclass(frozen=True)
class Check:
    request: Request
    status: str
    attempts: int = 0

    def result(self) -> dict[str, Any]:
        return dict(self.request.identifiers(), status=self.status, attempts=self.attempts)


@dataclass(frozen=True)
class Queue:
    """One workspace/project and its operator-selected admission policy."""

    paths: Paths
    project: ProjectConfig
    limit: int
    coding: bool = False

    @property
    def root(self) -> Path:
        return self.paths.runtime_dir / "queue-recovery" / self.project.workspace / self.project.key

    def _check(self, con: sqlite3.Connection, request: Request) -> Check:
        task, event, kind = request.task, request.event, request.kind
        if kind not in _KINDS | _RETRY_KINDS | blocker_review.GITHUB:
            if self.coding and kind == "failure" and not _available(con, request):
                return Check(request, "held")
            return Check(request, "blocked")
        if not self.project.active or not _available(con, request):
            return Check(request, "held")
        if kind in _RETRY_KINDS | blocker_review.GITHUB:
            check = _retry_check(con, request)
            if kind in blocker_review.GITHUB and check.status == "retry":
                return Check(request, "review", check.attempts)
            return check
        state = maintenance.read_json(self.root / f"{event.id}.json")
        attempts = state.get("attempts", 0)
        if type(attempts) is not int or attempts < 0:
            raise ValueError("invalid recovery attempts")
        used = con.execute(
            "SELECT 1 FROM _enso_task_events WHERE task_id=? AND kind='moved' "
            "AND from_stage='blocked' AND to_stage=? AND message LIKE ? LIMIT 1",
            (task.id, event.from_stage, _RECOVERED + kind + " %"),
        ).fetchone()
        if used or attempts >= 3:
            status = "escalated"
        elif not recovery_probes.adapter(self.paths, request, coding=self.coding) and not (
            self.coding and recovery_probes.builtin(request)
        ):
            status = "needs-adapter"
        elif time.time() < _timestamp(state, "next"):
            status = "backoff"
        else:
            status = "eligible"
        return Check(request, status, attempts)

    def _blocked(self, con: sqlite3.Connection) -> Iterator[tuple[str, Check | None]]:
        project = self.project
        rows = con.execute(
            "SELECT * FROM _enso_tasks WHERE project=? AND workspace=? "
            "AND stage='blocked' ORDER BY id",
            (project.key, project.workspace),
        )
        for row in rows:
            task = tasks._task(row)
            event = _latest(con, task)
            kind = classify(project, task, event, coding=self.coding)
            yield kind, self._check(con, Request(task, event, kind)) if event else None

    def _read(self) -> tuple[int, int, list[Check]]:
        checks = []
        with db.reader(self.paths) as con:
            con.execute("BEGIN")
            active, waiting = _counts(con, self.project)
            for kind, check in self._blocked(con):
                if kind not in _KINDS | _RETRY_KINDS | blocker_review.GITHUB and kind != "failure":
                    waiting += 1
                if check:
                    checks.append(check)
        return active, waiting, checks

    def _reserved(self, checks: Iterable[Check]) -> bool:
        lease = maintenance.read_json(self.root / "reservation.json")
        return time.time() < _timestamp(lease, "until") and any(
            item.request.event.id == lease.get("event") or item.status == "eligible"
            for item in checks
        )

    def status(self) -> dict[str, Any]:
        """Inspect admission without probing, spending an attempt or refreshing a lease."""
        active, waiting, checks = self._read()
        review = maintenance.read_json(self.root / "review.json") if self.coding else {}
        reserved = int(active < self.limit and self._reserved(checks))
        items = [x.result() for x in checks]
        return dict(
            workspace=self.project.workspace,
            project=self.project.key,
            limit=self.limit,
            active=active,
            waiting=waiting,
            reserved=reserved,
            native_retries=self.coding,
            blocker_review=review,
            available=max(0, self.limit - active - reserved),
            items=items,
            alerts=blocker_review.alerts(review, items),
        )

    def _current(self, con: sqlite3.Connection, request: Request) -> bool:
        task = tasks._load(con, request.task.ref)
        return (
            task == request.task
            and _latest(con, task) == request.event
            and _available(con, request)
        )

    def _authorize(self) -> None:
        if any(
            os.environ.get(key) for key in ("ENSO_TASK", "ENSO_LIFECYCLE", "ENSO_ORIGIN_TRANSPORT")
        ):
            raise tasks.TaskError(
                "queue recovery requires the operator or project maintenance command"
            )
        job = os.environ.get("ENSO_JOB")
        run_id = tasks.in_run(os.environ)
        if not job and not run_id:
            return
        expected = f"{self.project.workspace}:{self.project.key.lower()}-lore-maintenance"
        if self.coding and run_id and job == expected:
            run = runs.get(self.paths, run_id)
            if (
                run
                and run.id == run_id
                and run.job == job
                and run.kind == "command"
                and run.status == "running"
            ):
                return
        raise tasks.TaskError("queue recovery requires the operator or project maintenance command")

    def _resume(
        self,
        config: Config,
        request: Request,
        message: str,
        *,
        reset: bool = False,
        evidence: blocker_review.Target | None = None,
    ) -> bool:
        # The probe never holds a write transaction. Revalidate under the same write
        # lock as the move, including the capacity another admission may have used.
        self._authorize()
        if load_config(self.paths).projects.get(self.project.key) != self.project:
            return False
        with db.transaction(self.paths) as con:
            if not self._current(con, request) or _counts(con, self.project)[0] >= self.limit:
                return False
            if request.kind in blocker_review.GITHUB and (
                not evidence
                or blocker_review.target(con, self.paths, self.project, request) != evidence
            ):
                return False
            task = request.task
            route, target = workflow_state.destination(self.project, task, "resume")
            if target != request.event.from_stage or route != task.route:
                return False
            if reset:
                tasks._record(
                    con,
                    task.id,
                    "workflow_reset",
                    tasks.ENSO_ACTOR,
                    None,
                    message="One automatic attempt to fix the reported defect.",
                )
            tasks._apply_move(
                con,
                task,
                "resume",
                target,
                actor=tasks.ENSO_ACTOR,
                run_id=None,
                message=message,
                after_ref=None,
                config=config,
            )
        return True

    def _reserve(self, event: int | None = None) -> None:
        # Expire an abandoned in-flight check even after a hard stop.
        maintenance.write_json(
            self.root / "reservation.json",
            dict(event=event, until=time.time() + (1200 if event else 660)),
        )

    async def _probe(self, config: Config, check: Check) -> str:
        request = check.request
        event = request.event.id
        with db.reader(self.paths) as con:
            if not self._current(con, request):
                return "changed"
        self._reserve(event)
        try:
            maintenance.write_json(
                self.root / f"{event}.json",
                dict(
                    attempts=check.attempts + 1,
                    next=time.time() + (900, 3600, 14400)[check.attempts],
                ),
            )
            text = await recovery_probes.verify(
                self.paths, self.project, request, coding=self.coding
            )
            if text:
                reason = f"{_RECOVERED}{request.kind} (event {event}). {text}"
                return "resumed" if self._resume(config, request, reason) else "changed"
            if check.attempts == 2:
                with db.transaction(self.paths) as con:
                    if self._current(con, request):
                        tasks._record(
                            con,
                            request.task.id,
                            "noted",
                            tasks.ENSO_ACTOR,
                            None,
                            message=f"Review needed after three failed {request.kind} checks.",
                        )
                return "escalated"
            return "deferred"
        finally:
            self._reserve()

    def _technical(self, config: Config, checks: list[Check]) -> str | None:
        for check in checks:
            request = check.request
            task, event = request.task, request.event
            if request.kind != "failure" or event.actor != tasks.ENSO_ACTOR:
                continue
            stage = self.project.stage(event.from_stage or "")
            if not stage or stage.human or stage.command or stage.integrate:
                continue
            feedback = _feedback(self.paths, request)
            if not feedback:
                continue
            with db.reader(self.paths) as con:
                if (
                    not self._current(con, request)
                    or con.execute(
                        "SELECT 1 FROM _enso_task_events WHERE task_id=? AND kind='moved' "
                        "AND message LIKE ? LIMIT 1",
                        (task.id, _REPAIR + "%"),
                    ).fetchone()
                ):
                    continue
            with worktrees.execution_context(self.paths, task.ref):
                if self._resume(config, request, _REPAIR + feedback[:3000], reset=True):
                    return task.ref
        return None

    async def _retry_candidate(self, checks: list[Check]) -> Request | None:
        for check in checks:
            if check.status == "retry" and check.request.kind != "external-merge":
                return check.request
        for check in checks:
            if (
                check.status == "retry"
                and check.request.kind == "external-merge"
                and await recovery_probes.already_merged(self.paths, self.project, check.request)
            ):
                return check.request
        return None

    def _review_row(self, con: sqlite3.Connection, check: Check) -> dict[str, Any]:
        r = check.request
        row = check.result()
        if r.kind != "failure":
            return row
        row["cause"] = blocker_review.failure_cause(r.event)
        if check.status == "held" or not self._current(con, r):
            row["status"] = "held"
        elif con.execute(
            "SELECT 1 FROM _enso_task_events WHERE task_id=? AND actor=? AND kind='moved' "
            "AND message LIKE ? LIMIT 1",
            (r.task.id, tasks.ENSO_ACTOR, _REPAIR + "%"),
        ).fetchone():
            row["status"] = "escalated"
        elif r.event.actor == tasks.ENSO_ACTOR and _feedback(self.paths, r):
            row["status"] = "repair"
        else:
            row["status"] = "unverified"
        return row

    async def _review(
        self, config: Config, checks: list[Check], room: bool, occupied: set[str]
    ) -> dict[str, str] | None:
        """Review the whole queue even when admission is full. Never reuse a positive result."""
        path = self.root / "review.json"
        previous = maintenance.read_json(path)
        if not blocker_review.due(previous):
            return None
        targets = {}
        with db.reader(self.paths) as con:
            rows = [self._review_row(con, c) for c in checks]
            for check in checks:
                if check.status == "review":
                    r = check.request
                    if item := blocker_review.target(con, self.paths, self.project, r):
                        targets[r.event.id] = item
        results = await blocker_review.inspect_all(self.paths, list(targets.values()))
        for row in rows:
            if row["ref"] in occupied and row["status"] in {"retry", "repair"}:
                row.update(status="unverified", cause="worker-busy")
            if row["status"] == "review":
                item = targets.get(row["event"])
                if item:
                    row["cause"] = "pr-" + item.url.rsplit("/", 1)[-1]
                row["status"] = results.get(item, "unverified") if item else "unverified"
        maintenance.write_json(path, blocker_review.summarize(rows, previous))
        if not room:
            return None
        for check, row in zip(checks, rows, strict=True):
            if row["status"] != "ready":
                continue
            r = check.request
            evidence = targets[r.event.id]
            with worktrees.execution_context(self.paths, r.task.ref):
                reason = f"{_RECOVERED}{r.kind} (event {r.event.id}). "
                reason += (
                    "CI finished. Recheck the candidate and every gate before merging."
                    if evidence.head
                    else f"Confirmed {evidence.url} on {evidence.base}. "
                    "Refresh the base and verify the dependency before continuing."
                )
                ok = self._resume(config, r, reason, evidence=evidence)
            return {"ref": r.task.ref, "outcome": "resumed" if ok else "changed"}
        return None

    async def repair(self, config: Config) -> dict[str, str]:
        """Operator-only. A worker cannot use its own report as permission to resume."""
        self._authorize()
        if not self.project.active or os.environ.get("WORKER_ACCESS") == "hold":
            return {"outcome": "held"}
        try:
            fd = locks.acquire(self.paths.lock("queue", self.project.workspace, self.project.key))
        except BlockingIOError:
            return {"outcome": "busy"}
        try:
            active, _, checks = self._read()
            due = [x for x in checks if x.status == "eligible"]
            if due:
                self._reserve()
            if self.coding:
                occupied = await recovery_probes.occupied(
                    self.paths,
                    {
                        c.request.task.ref
                        for c in checks
                        if (
                            (c.request.kind == "missing-handoff" and c.status == "retry")
                            or (
                                c.request.kind == "failure"
                                and c.status == "blocked"
                                and blocker_review.failure_cause(c.request.event) != "stage-failure"
                            )
                        )
                    },
                )
                reviewed = await self._review(config, checks, active < self.limit, occupied)
                checks = [c for c in checks if c.request.task.ref not in occupied]
                if reviewed:
                    return reviewed
            if active >= self.limit:
                return {"outcome": "full"}
            if due:
                check = min(due, key=lambda c: (c.attempts, c.request.event.id))
                with worktrees.execution_context(self.paths, check.request.task.ref):
                    return {
                        "ref": check.request.task.ref,
                        "outcome": await self._probe(config, check),
                    }
            retry = await self._retry_candidate(checks)
            if retry:
                reason = f"{_RECOVERED}{retry.kind} (event {retry.event.id}). Verify prior work."
                if retry.kind == "missing-handoff":
                    reason += (
                        " Inspect the worktree and prior run. Submit the required handoff"
                        " or block with a specific reason."
                    )
                with worktrees.execution_context(self.paths, retry.task.ref):
                    ok = self._resume(config, retry, reason)
                return {"ref": retry.task.ref, "outcome": "resumed" if ok else "changed"}
            if self.coding:
                ref = self._technical(config, checks)
                if ref:
                    return {"ref": ref, "outcome": "repaired"}
            return {"outcome": "idle"}
        except worktrees.WorktreeBusyError:
            return {"outcome": "busy"}
        finally:
            os.close(fd)


def _feedback(paths: Paths, request: Request) -> str:
    event = request.event
    history = workflows.history(paths, request.task.ref)
    if not history:
        return ""
    latest = history[0]
    if (
        latest["id"] != event.payload.get("transaction_id")
        or latest["status"] != "blocked"
        or latest.get("block") != "failure"
    ):
        return ""
    if (
        event.from_stage == "build"
        and event.message.startswith("Required check ")
        and latest["checks"]
        and latest["checks"][-1]["status"] == "failed"
    ):
        return "Inspect the failed check, fix the cause and rerun it."
    if (
        event.from_stage in ("qa", "review")
        and event.message.startswith("Stage return limit exhausted")
        and latest.get("move") == "return"
        and latest.get("to_stage") == "build"
    ):
        return str(latest.get("message") or "")
    return ""
