"""Durable stage acceptance and lifecycle delivery, outside the model's control path.

A submission is a request, not a move. Only the runner evaluates it after all provider
writers stop. Commands execute outside SQLite transactions; their evidence survives runs.
This controller is not an OS sandbox: same-account unrestricted code can tamper with its
files. See docs/tasks.md for the execution trust boundary.
"""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import db, execution, extensions, ios_gate, locks, messages, tasks, workflow_state, worktrees
from .config import (
    Config,
    ConfigError,
    Paths,
    ProjectConfig,
    Stage,
    load_config,
    project_directory,
    stage_dict,
)

ACTIVE = ("working", "submitted", "checking", "repairing")
PENDING_EVENTS = ("pending", "running", "failed", "uncertain")
TEST_PATTERNS = (
    "tests/*",
    "test/*",
    "*/tests/*",
    "*/test/*",
    "*.test.*",
    "*.tests.*",
    "*.spec.*",
    "*_test.go",
    "test_*.py",
    "*/test_*.py",
    "*_test.py",
)
RULE_PATTERNS = (
    "package.json",
    "package-lock.json",
    "pyproject.toml",
    "uv.lock",
    "Makefile",
    "pytest.ini",
    "tox.ini",
    "ruff.toml",
    ".github/workflows/*",
    "*eslint*",
    "*prettier*",
    "*conftest.py",
    "*jest.config.*",
    "*vitest.config.*",
    "*vite.config.*",
    "*tsconfig*.json",
    "*biome.json*",
    ".dev/check*",
    "scripts/test*",
    "scripts/lint*",
    "go.mod",
    "go.sum",
    "Cargo.toml",
    "Cargo.lock",
)
RULE_GLOBS = (*RULE_PATTERNS, *(f"*/{p}" for p in RULE_PATTERNS))


@dataclass(frozen=True)
class Evaluation:
    status: str
    feedback: str = ""


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _spec(task: tasks.Task) -> str:
    return _hash([task.title, task.body])


def _definition(project: ProjectConfig) -> dict[str, Any]:
    definition = project.as_dict()
    if project.protect_tests:
        # Preserve the digest of pre-policy approvals and in-flight work.
        definition.pop("protect_tests")
    return definition


def _save(con: sqlite3.Connection, tx: dict[str, Any]) -> None:
    con.execute(
        "UPDATE _enso_workflow_transactions SET status = ?, data = ? WHERE id = ?",
        (tx["status"], json.dumps(tx), tx["id"]),
    )


def _read(con: sqlite3.Connection, ref: str, run_id: str | None = None) -> dict[str, Any] | None:
    sql = "SELECT data FROM _enso_workflow_transactions WHERE task_ref = ?"
    args: tuple[Any, ...] = (ref,)
    if run_id is not None:
        sql += " AND run_id = ?"
        args += (run_id,)
    row = con.execute(sql + " ORDER BY rowid DESC LIMIT 1", args).fetchone()
    return json.loads(row[0]) if row else None


def history(paths: Paths, ref: str) -> list[dict[str, Any]]:
    with db.reader(paths) as con:
        rows = con.execute(
            "SELECT data FROM _enso_workflow_transactions WHERE task_ref = ? ORDER BY rowid DESC",
            (tasks.parse_ref(ref),),
        ).fetchall()
        events = con.execute(
            "SELECT data FROM _enso_workflow_events WHERE task_ref = ? ORDER BY rowid", (ref,)
        ).fetchall()
    result = [json.loads(r[0]) for r in rows]
    deliveries = [json.loads(r[0]) for r in events]
    for tx in result:
        tx["hooks"] = [event for event in deliveries if event.get("transaction_id") == tx["id"]]
    return result


def event_history(paths: Paths, ref: str) -> list[dict[str, Any]]:
    with db.reader(paths) as con:
        rows = con.execute(
            "SELECT data FROM _enso_workflow_events WHERE task_ref = ? ORDER BY rowid",
            (tasks.parse_ref(ref),),
        ).fetchall()
    return [json.loads(row[0]) for row in rows]


def current_summaries(paths: Paths, refs: list[str]) -> dict[str, dict[str, Any]]:
    if not refs:
        return {}
    result = {}
    with db.reader(paths) as con:
        for offset in range(0, len(refs), 400):
            chunk = refs[offset : offset + 400]
            marks = ",".join("?" for _ in chunk)
            rows = con.execute(
                f"SELECT task_ref,id,stage,status,json_extract(data,'$.error') AS error "
                f"FROM _enso_workflow_transactions WHERE rowid IN "
                f"(SELECT MAX(rowid) FROM _enso_workflow_transactions "
                f"WHERE task_ref IN ({marks}) GROUP BY task_ref)",
                chunk,
            ).fetchall()
            result.update({row["task_ref"]: dict(row) for row in rows})
    return result


def _revision(cwd: Path | None) -> str | None:
    if cwd is None:
        return None
    _, revision = worktrees._git(["rev-parse", "HEAD"], cwd=cwd)
    return revision.strip()


def _cwd(paths: Paths, project: ProjectConfig, stage: Stage, ref: str) -> Path:
    info = worktrees.lookup(paths, ref)
    if project.repo and stage.worktree is not False and info:
        return Path(info["path"])
    return paths.workspace(project.workspace)


def start(paths: Paths, config: Config, ref: str, run_id: str) -> dict[str, Any]:
    task = tasks.get(paths, ref)
    ref = task.ref
    project = tasks._project(config, task.project, task.workspace)
    stage = project.stage(task.stage)
    if stage is None:
        raise tasks.TaskError(f"{ref} has no runnable stage")
    workflow_state.require_active(project, task)
    definition = _definition(project)
    cwd = _cwd(paths, project, stage, ref)
    revision = (
        approval_candidate(paths, config, task)
        if stage.human
        else _revision(cwd)
        if project.repo and stage.worktree is not False
        else None
    )
    with db.transaction(paths) as con:
        existing = _read(con, ref, run_id)
        if existing:
            return existing
        current = tasks._load(con, ref)
        if current.claim_run_id != run_id or current.stage != task.stage:
            raise tasks.TaskError(f"{ref}: execution claim changed")
        workflow_state.prior_results(con, project, current)
        tx: dict[str, Any] = {
            "id": uuid.uuid4().hex,
            "task_ref": ref,
            "run_id": run_id,
            "stage": task.stage,
            "to_stage": None,
            "status": "working",
            "candidate": None,
            "starting_revision": revision,
            "trusted_revision": (worktrees.lookup(paths, ref) or {}).get(
                "start_revision", revision
            ),
            "spec_hash": _spec(task),
            "inputs": workflow_state.input_ids(con, ref, stage, project),
            "route": task.route,
            "output": None,
            "engine": 2,
            "workflow_hash": _hash(definition),
            "definition": definition,
            "stage_definition": stage_dict(stage),
            "started_at": db.now(),
            "ended_at": None,
            "message": "",
            "error": "",
            "repairs": 0,
            "max_repairs": stage.max_repairs,
            "attempts": 0,
            "checks": [],
            "hooks": [],
            "cwd": str(cwd),
            "move": None,
        }
        con.execute(
            "INSERT INTO _enso_workflow_transactions VALUES (?,?,?,?,?,?)",
            (tx["id"], ref, run_id, task.stage, tx["status"], json.dumps(tx)),
        )
        return tx


def submit(
    con: sqlite3.Connection,
    task: tasks.Task,
    move_id: str,
    to: str,
    message: str,
    actor: str,
    run_id: str,
    attached: list[tuple[str, str]],
    *,
    route: str | None = None,
    output: Any = None,
    approve: str | None = None,
) -> tasks.Task:
    tx = _read(con, task.ref, run_id)
    if tx is None or tx["status"] not in ACTIVE:
        raise tasks.TaskError("no active stage transaction; run the configured stage job")
    if tx["stage"] != task.stage:
        raise tasks.TaskError("stage changed while submitting")
    tx.update(
        status="submitted",
        to_stage=to,
        message=message,
        move=move_id,
        actor=actor,
        refs=attached,
        route=route or task.route,
        output=workflow_state.result(output if output is not None else message),
        approval=approve,
    )
    _save(con, tx)
    tasks._record(
        con,
        task.id,
        "submitted",
        actor,
        run_id,
        from_stage=task.stage,
        to_stage=to,
        message=message,
        payload={"transaction_id": tx["id"], "move": move_id},
    )
    return task


def enqueue(
    con: sqlite3.Connection,
    project: ProjectConfig,
    task: tasks.Task,
    to: str,
    run_id: str | None,
    *,
    transaction_id: str | None = None,
    message: str = "",
    block: str | None = None,
) -> None:
    """Called inside the transition transaction, including manual/dependency moves.

    ``task`` is the task before the move; ``message`` and ``block`` describe the move.
    """
    if not project.active or task.workflow_version != 2:
        return
    for name in ("after_transition", f"after:{to}"):
        command = project.hooks.get(name)
        if not command:
            continue
        event_id = uuid.uuid4().hex
        record = con.execute("SELECT * FROM _enso_worktrees WHERE ref = ?", (task.ref,)).fetchone()
        info = dict(record) if record else {}
        data: dict[str, Any] = {
            "engine": 2,
            "event_id": event_id,
            "id": event_id,
            "name": name,
            "task_ref": task.ref,
            "project": task.project,
            "title": task.title,
            "from_stage": task.stage,
            "to_stage": to,
            "message": message,
            "block": block or "",
            "transaction_id": transaction_id,
            "run_id": run_id,
            "command": command,
            "cwd": info.get("path", "") if info.get("status") != "removed" else "",
            "workspace": project.workspace,
            "worktree": info,
            "timeout": project.script_timeout,
            "status": "pending",
            "attempts": 0,
            "output": "",
            "error": "",
            "created_at": db.now(),
            "deliveries": [],
        }
        con.execute(
            "INSERT INTO _enso_workflow_events VALUES (?,?,?,?,?,?)",
            (event_id, task.ref, transaction_id, "pending", 0, json.dumps(data)),
        )


def _check_current(
    paths: Paths, config: Config, tx: dict[str, Any]
) -> tuple[tasks.Task, ProjectConfig, Stage]:
    task = tasks.get(paths, tx["task_ref"])
    project = tasks._project(config, task.project, task.workspace)
    workflow_state.require_active(project, task)
    # A running controller uses a snapshot, but reject an operator config change instead
    # of accepting stale rules. Scratch/in-memory configs need no file round trip.
    if paths.config.exists():
        fresh = load_config(paths)
        selected = fresh.projects.get(task.project)
        if selected is None or _hash(_definition(selected)) != tx["workflow_hash"]:
            raise tasks.TaskError("workflow changed during execution; reselect it before retrying")
    if _hash(_definition(project)) != tx["workflow_hash"] or _spec(task) != tx["spec_hash"]:
        raise tasks.TaskError("task specification or workflow changed; evidence is stale")
    if task.claim_run_id != tx["run_id"] or task.stage != tx["stage"]:
        raise tasks.TaskError("execution ownership or accepted stage changed")
    stage = project.stage(task.stage)
    assert stage is not None
    with db.reader(paths) as con:
        if workflow_state.input_ids(con, task.ref, stage, project) != tx.get("inputs"):
            raise tasks.TaskError("accepted inputs changed; evidence is stale")
    return task, project, stage


def guards_rules(project: ProjectConfig, stage: Stage) -> bool:
    """Whether ``stage`` refuses unapproved changes to the project's acceptance inputs.

    A project that lands work guards them once, at its integration stage, so a person can
    approve edited tests anywhere before that. Without one, every checked stage guards them.
    Nothing is guarded when the project has no checks.
    """
    if not any(s.checks for s in project.stages):
        return False
    if any(s.integrate for s in project.stages):
        return stage.integrate
    return bool(stage.checks)


def _rule_problem(
    paths: Paths, cwd: Path, tx: dict[str, Any], project: ProjectConfig, baseline: str | None
) -> str | None:
    """Changed acceptance inputs since ``baseline`` that no operator approved, as feedback."""
    if not baseline:
        return None
    protected = _protected_changes(cwd, baseline, project)
    if not protected:
        return None
    digest = _rule_digest(cwd, baseline, project)
    with db.reader(paths) as con:
        rows = con.execute(
            "SELECT payload FROM _enso_task_events WHERE task_id="
            "(SELECT id FROM _enso_tasks WHERE ref=?) AND kind='rules_approved'",
            (tx["task_ref"],),
        ).fetchall()
    if any(
        (approval := json.loads(row[0])).get("digest") == digest
        and approval.get("workflow_hash") == tx["workflow_hash"]
        and approval.get("spec_hash") == tx["spec_hash"]
        for row in rows
    ):
        return None
    return (
        f"Changed tests or check files need approval: {', '.join(protected)}. "
        f"Review them, then run enso workflow approve-rules {tx['task_ref']}."
    )


async def command(
    command: str, *, cwd: Path, env: dict[str, str], timeout: int, name: str
) -> dict[str, Any]:
    started = time.monotonic()
    result: dict[str, Any] = {
        "name": name,
        "status": "running",
        "exit_code": None,
        "output": "",
        "error": "",
        "duration_ms": 0,
    }
    try:
        out, err, code, timed_out = await execution.run_process(
            ["bash", "-c", command],
            cwd=cwd,
            env=env,
            timeout=timeout,
            merge_stderr=True,
            label=f"workflow {name}",
        )
        result.update(
            exit_code=code,
            output=out,
            error=err,
            status=(
                "timeout"
                if timed_out
                else "passed"
                if code == 0
                else "error"
                if code is None or code in (126, 127) or code < 0
                else "failed"
            ),
        )
        if timed_out:
            result["error"] = f"timed out after {timeout}s"
        elif code in (126, 127):
            result["error"] = f"configured command is missing or not executable (exit {code})"
        elif code is None:
            result["error"] = "command ended without an exit status"
        elif code < 0:
            result["error"] = f"command interrupted by signal {-code}"
    except OSError as exc:
        result.update(status="error", error=f"could not execute check: {exc}")
    result["duration_ms"] = int((time.monotonic() - started) * 1000)
    return result


def _update(paths: Paths, tx: dict[str, Any]) -> None:
    with db.transaction(paths) as con:
        _save(con, tx)


def _budget_history(paths: Paths, tx: dict[str, Any]) -> list[dict[str, Any]]:
    with db.reader(paths) as con:
        reset_at = con.execute(
            "SELECT MAX(created_at) FROM _enso_task_events WHERE task_id = "
            "(SELECT id FROM _enso_tasks WHERE ref = ?) AND kind = 'workflow_reset'",
            (tx["task_ref"],),
        ).fetchone()[0]
        rows = con.execute(
            "SELECT data FROM _enso_workflow_transactions WHERE task_ref = ? AND stage = ?",
            (tx["task_ref"], tx["stage"]),
        ).fetchall()
    return [
        r
        for row in rows
        if (r := json.loads(row[0])) and (reset_at is None or r["started_at"] > reset_at)
    ]


def _attempts_used(paths: Paths, tx: dict[str, Any]) -> int:
    return sum(r["attempts"] for r in _budget_history(paths, tx))


def _returns_used(paths: Paths, tx: dict[str, Any]) -> int:
    return sum(
        1
        for r in _budget_history(paths, tx)
        if r["status"] == "accepted" and r.get("move") == "return"
    )


def _failure(
    paths: Paths, tx: dict[str, Any], feedback: str, *, repairable: bool, kind: str = "failure"
) -> Evaluation:
    """Repair when allowed and budgeted; otherwise block the handoff as ``kind``."""
    tx["error"] = feedback
    if repairable and _attempts_used(paths, tx) < tx["max_repairs"] + 1:
        tx["status"] = "repairing"
        tx["repairs"] += 1
        tx["move"] = None
        tx["to_stage"] = None
        _update(paths, tx)
        return Evaluation("repair", feedback)
    tx["status"] = "blocked"
    tx["block"] = kind
    tx["ended_at"] = db.now()
    _update(paths, tx)
    return Evaluation("failed", feedback)


def _recovery_intent(
    paths: Paths,
    tx: dict[str, Any],
    stage: Stage,
    candidate: str,
) -> dict[str, Any] | None:
    """Find checked intent for this exact branch revision, specification and workflow.

    The intent alone never passes a new stage. It only permits a no-op landing after a
    fresh check of the current target, covering a crash between Git and SQLite acceptance.
    """
    expected = [check.name for check in stage.checks]
    for prior in history(paths, tx["task_ref"]):
        intent = prior.get("integration")
        if not intent or intent.get("phase") not in ("applying", "applied"):
            continue
        if prior["stage"] != tx["stage"] or intent.get("candidate") != candidate:
            continue
        if any(
            intent.get(key) != tx[key] or prior[key] != tx[key]
            for key in ("spec_hash", "workflow_hash")
        ):
            continue
        evidence = intent.get("checks", [])
        if [item.get("name") for item in evidence] != expected:
            continue
        if not all(
            item.get("status") == "passed"
            and item.get("candidate") == candidate
            and item.get("spec_hash") == tx["spec_hash"]
            and item.get("workflow_hash") == tx["workflow_hash"]
            for item in evidence
        ):
            continue
        return {**intent, "transaction_id": prior["id"]}
    return None


def _candidate_changed(cwd: Path, candidate: str | None) -> bool:
    return _revision(cwd) != candidate or bool(worktrees._unclean(cwd))


def _finish_integration(
    paths: Paths,
    project: ProjectConfig,
    tx: dict[str, Any],
    candidate: str,
    target_sha: str,
) -> None:
    worktrees.finish_land(paths, project, tx["task_ref"], candidate, target_sha)
    # Persist in the worker itself: cancellation cannot lose the observed Git outcome.
    tx["integration"].update(phase="applied", applied_at=db.now())
    _update(paths, tx)


def _finish_blocked_handoff(con: sqlite3.Connection, tx: dict[str, Any]) -> str | None:
    """Keep this writer's explicit block reason without accepting its stage or checks."""
    task = tasks._load(con, tx["task_ref"])
    if (
        task.stage != "blocked"
        or task.previous_stage != tx["stage"]
        or task.claim_run_id != tx["run_id"]
    ):
        return None
    event = con.execute(
        "SELECT * FROM _enso_task_events WHERE task_id=? AND kind='moved' ORDER BY id DESC LIMIT 1",
        (task.id,),
    ).fetchone()
    if (
        event is None
        or event["run_id"] != tx["run_id"]
        or event["from_stage"] != tx["stage"]
        or event["to_stage"] != "blocked"
        or json.loads(event["payload"]).get("move") != "block"
    ):
        return None
    reason = event["message"]
    tx.update(
        status="blocked",
        block="decision",
        move="block",
        to_stage="blocked",
        actor=event["actor"],
        message=reason,
        error=reason,
        ended_at=db.now(),
    )
    _save(con, tx)
    return reason


NO_HANDOFF = "The run ended without submitting a handoff with enso task advance/return."


def _evaluation_input(paths: Paths, ref: str, run_id: str) -> dict[str, Any] | Evaluation:
    with db.transaction(paths) as con:
        tx = _read(con, ref, run_id)
        blocked = _finish_blocked_handoff(con, tx) if tx else None
    if blocked is not None:
        return Evaluation("failed", blocked)
    if tx is None or tx["status"] != "submitted":
        return Evaluation(
            "no_submission",
            NO_HANDOFF,
        )
    return tx


async def _changed_rules(
    paths: Paths,
    cwd: Path,
    tx: dict[str, Any],
    project: ProjectConfig,
    stage: Stage,
    target: str | None = None,
) -> Evaluation | None:
    """Block on unapproved acceptance-input changes where ``stage`` guards them.

    An integration stage checks only after rebasing, against its ``target``, so only the
    candidate's own changes count; other stages diff from the worktree's trusted start.
    """
    if not guards_rules(project, stage) or (stage.integrate and target is None):
        return None
    baseline = target if stage.integrate else tx["trusted_revision"]
    problem = await execution.run_sync(_rule_problem, paths, cwd, tx, project, baseline)
    return _failure(paths, tx, problem, repairable=False, kind="approval") if problem else None


async def _refuse_candidate(
    paths: Paths, cwd: Path, tx: dict[str, Any], project: ProjectConfig, stage: Stage
) -> Evaluation | None:
    """A worktree candidate must be committed and keep its acceptance inputs unless approved."""
    dirty = await execution.run_sync(worktrees._unclean, cwd)
    if dirty:
        return _failure(
            paths,
            tx,
            "Candidate has uncommitted or untracked files: " + ", ".join(dirty),
            repairable=True,
        )
    return await _changed_rules(paths, cwd, tx, project, stage)


def _validate_transition(
    paths: Paths, project: ProjectConfig, stage: Stage, task: tasks.Task, tx: dict[str, Any]
) -> None:
    selected, destination = workflow_state.destination(
        project, task, tx["move"], tx["route"] if tx["route"] != task.route else None
    )
    if destination != tx["to_stage"]:
        raise tasks.TaskError("submission destination changed")
    _validate_approval(stage, tx)
    if stage.integrate:
        for prior in history(paths, task.ref):
            if (
                prior["status"] == "accepted"
                and prior.get("stage_definition", {}).get("human")
                and prior["stage"] in workflow_state.path_for(project, task.route)
            ):
                if prior.get("starting_revision") != tx["starting_revision"]:
                    raise tasks.TaskError(
                        "Git candidate changed after human approval; return for fresh approval"
                    )
                break
    tx["route"] = selected


async def _verify_hook_candidate(cwd: Path, candidate: str) -> None:
    if await execution.run_sync(_candidate_changed, cwd, candidate):
        raise tasks.TaskError("Candidate changed during merge hooks.")


async def _verify_native(
    paths: Paths, project: ProjectConfig, task: tasks.Task, tx: dict[str, Any]
) -> None:
    if project.ios_qa and task.stage == "qa" and tx["move"] == "advance":
        await execution.run_sync(ios_gate.verify_advance, paths, project, task, tx)


async def evaluate(
    paths: Paths, config: Config, ref: str, run_id: str, env: dict[str, str]
) -> Evaluation:
    tx = _evaluation_input(paths, ref, run_id)
    if isinstance(tx, Evaluation):
        return tx
    lease = None
    candidate: str | None = None
    try:
        _task, project, stage = _check_current(paths, config, tx)
        _validate_transition(paths, project, stage, _task, tx)
        await _verify_native(paths, project, _task, tx)
        cwd = Path(tx["cwd"])
        if tx["move"] == "return":
            returns = _returns_used(paths, tx)
            if returns >= stage.max_returns:
                return _failure(
                    paths,
                    tx,
                    "Stage return limit exhausted; needs a human decision.",
                    repairable=False,
                )
        else:
            if _attempts_used(paths, tx) >= stage.max_repairs + 1:
                return _failure(
                    paths,
                    tx,
                    "Verification budget exhausted; review the failure before resetting it.",
                    repairable=False,
                )
            tx["attempts"] += 1  # reserve before any repairable candidate validation
            tx["status"] = "checking"
            tx["error"] = ""
            _update(paths, tx)
            if (
                project.repo
                and stage.worktree is not False
                and (refused := await _refuse_candidate(paths, cwd, tx, project, stage))
            ):
                return refused
            target_sha = None
            if stage.integrate:
                lease = worktrees.landing_context(paths, project, ref)
                await execution.run_sync(lease.__enter__)
                current_revision = await execution.run_sync(_revision, cwd)
                recovery = _recovery_intent(paths, tx, stage, current_revision or "")
                candidate, target_sha = await execution.run_sync(
                    worktrees.prepare_land,
                    paths,
                    project,
                    ref,
                    recovery_candidate=recovery["candidate"] if recovery else None,
                )
                tx["recovery_of"] = (recovery or {}).get("transaction_id")
                if refused := await _changed_rules(paths, cwd, tx, project, stage, target_sha):
                    return refused
            else:
                candidate = (
                    await execution.run_sync(_revision, cwd)
                    if project.repo and stage.worktree is not False
                    else workflow_state.digest([tx["inputs"], tx["output"]])
                )
            tx["candidate"] = candidate
            _update(paths, tx)
            check_env = {
                **env,
                "ENSO_HOME": str(paths.home),
                "ENSO_WORKSPACE": project.workspace,
                "ENSO_TASK": ref,
                "ENSO_TASK_DIR": str(cwd) if project.repo and stage.worktree is not False else "",
                "ENSO_PROJECT_REPO": str(project.repo) if project.repo else "",
                "ENSO_TRANSACTION_ID": tx["id"],
                "ENSO_CANDIDATE": candidate or "",
                "ENSO_ATTEMPT": str(tx["attempts"]),
                "ENSO_OUTPUT": json.dumps(tx["output"]),
                "ENSO_INPUTS": json.dumps(tx["inputs"]),
            }
            for check in stage.checks:
                result = {
                    "name": check.name,
                    "status": "running",
                    "attempt": tx["attempts"],
                    "candidate": candidate,
                    "spec_hash": tx["spec_hash"],
                    "workflow_hash": tx["workflow_hash"],
                    "exit_code": None,
                    "output": "",
                    "error": "",
                    "duration_ms": 0,
                }
                tx["checks"].append(result)
                _update(paths, tx)
                measured = await command(
                    check.command,
                    cwd=project_directory(paths, project.workspace, project.key),
                    env=check_env,
                    timeout=check.timeout,
                    name=check.name,
                )
                result.update(measured)
                _update(paths, tx)
                if result["status"] != "passed":
                    feedback = (
                        f"Required check {check.name} {result['status']} "
                        f"(exit {result['exit_code']}):\n{result['error']}\n{result['output']}"
                    )
                    return _failure(
                        paths,
                        tx,
                        feedback,
                        repairable=result["status"] == "failed"
                        and not stage.integrate
                        and stage.command is None,
                    )
            _check_current(paths, config, tx)
            if (
                project.repo
                and stage.worktree is not False
                and await execution.run_sync(_candidate_changed, cwd, candidate)
            ):
                return _failure(
                    paths,
                    tx,
                    "Candidate changed while checks ran; evidence is stale.",
                    repairable=False,
                )
            if stage.integrate:
                assert candidate and target_sha
                merge_data = {"candidate": candidate, "base": target_sha}
                refusal = await extensions.emit(
                    paths,
                    "before-merge",
                    project=project.key,
                    stage=stage.name,
                    task=ref,
                    data=merge_data,
                )
                if refusal:
                    raise tasks.TaskError(refusal)
                _check_current(paths, config, tx)
                await _verify_hook_candidate(cwd, candidate)
                tx["integration"] = {
                    "phase": "applying",
                    "candidate": candidate,
                    "target_sha": target_sha,
                    "spec_hash": tx["spec_hash"],
                    "workflow_hash": tx["workflow_hash"],
                    "checks": copy.deepcopy(
                        [result for result in tx["checks"] if result["attempt"] == tx["attempts"]]
                    ),
                    "created_at": db.now(),
                    "applied_at": None,
                    "recovery_of": tx.get("recovery_of"),
                }
                _update(paths, tx)  # durable intent before the local Git ref update
                await execution.run_sync(
                    _finish_integration, paths, project, tx, candidate, target_sha
                )
                await extensions.emit(
                    paths,
                    "after-merge",
                    project=project.key,
                    stage=stage.name,
                    task=ref,
                    data=merge_data,
                )
                _check_current(paths, config, tx)
        _check_current(paths, config, tx)
        _accept(paths, config, tx)
        await drain_events(paths, config, ref=ref)
        return Evaluation("accepted")
    except (tasks.TaskError, worktrees.WorktreeError, ConfigError, ValueError, OSError) as exc:
        return _failure(paths, tx, str(exc), repairable=False)
    finally:
        if lease is not None:
            lease.__exit__(None, None, None)


def _validate_approval(stage: Stage, tx: dict[str, Any]) -> None:
    if stage.human and tx["move"] == "advance":
        expected = workflow_state.approval_digest(tx["inputs"], tx.get("starting_revision"), stage)
        if tx.get("approval") != expected:
            raise tasks.TaskError(f"approve the current input revisions with --approve {expected}")


def _accept(paths: Paths, config: Config, tx: dict[str, Any]) -> None:
    with db.transaction(paths) as con:
        _accept_transaction(con, config, tx)


def _accept_transaction(con: sqlite3.Connection, config: Config, tx: dict[str, Any]) -> None:
    task = tasks._load(con, tx["task_ref"])
    if (
        task.claim_run_id != tx["run_id"]
        or task.stage != tx["stage"]
        or _spec(task) != tx["spec_hash"]
    ):
        raise tasks.TaskError("task changed before acceptance; evidence is stale")
    project = config.projects[task.project]
    stage = project.stage(task.stage)
    assert stage is not None
    workflow_state.require_active(project, task)
    workflow_state.prior_results(con, project, task)
    if workflow_state.input_ids(con, task.ref, stage, project) != tx["inputs"]:
        raise tasks.TaskError("accepted inputs changed before acceptance")
    if tx["move"] == "return":
        workflow_state.revisit(con, project, task, tx["route"], tx["to_stage"])
    else:
        output = workflow_state.accept_output(
            con,
            task.ref,
            task.stage,
            tx["output"],
            tx["inputs"],
            actor=tx.get("actor", tasks.ENSO_ACTOR),
            transaction_id=tx["id"],
        )
        tx["accepted_output"] = output["id"]
    con.execute("UPDATE _enso_tasks SET route=? WHERE id=?", (tx["route"], task.id))
    tx["status"], tx["ended_at"], tx["error"] = "accepted", db.now(), ""
    _save(con, tx)
    moved = tasks._apply_move(
        con,
        task,
        tx["move"],
        tx["to_stage"],
        actor=tx.get("actor", tasks.ENSO_ACTOR),
        run_id=tx["run_id"],
        message=tx["message"],
        after_ref=task.after_ref,
        config=config,
        transaction_id=tx["id"],
    )
    tasks._record(
        con,
        task.id,
        "accepted",
        tasks.ENSO_ACTOR,
        tx["run_id"],
        from_stage=task.stage,
        to_stage=moved.stage,
        message="Stage accepted"
        + (" after executable checks" if tx["checks"] else " without configured checks"),
        payload={"transaction_id": tx["id"], "candidate": tx["candidate"]},
    )
    for kind, value in tx.get("refs", []):
        tasks._attach(
            con,
            task.id,
            kind,
            value,
            actor=tx.get("actor", tasks.ENSO_ACTOR),
            run_id=tx["run_id"],
        )
    if moved.finished:
        tasks._settle_waiting(con, config, moved, moved.stage)


def accept_immediate(
    con: sqlite3.Connection,
    config: Config,
    task: tasks.Task,
    move: str,
    to: str,
    message: str,
    actor: str,
    route: str | None,
    output: Any,
    attached: list[tuple[str, str]],
    approve: str | None,
    candidate: str | None = None,
) -> tasks.Task:
    """An operator's unchecked work or decision uses the same atomic acceptance writer."""
    project = config.projects[task.project]
    stage = project.stage(task.stage)
    assert stage is not None
    if move == "advance" and project.ios_qa and stage.name == "qa":
        raise tasks.TaskError("Run the QA job to verify native evidence")
    if move == "advance" and (stage.checks or stage.integrate or stage.command):
        raise tasks.TaskError("run the stage job or enso workflow verify for required execution")
    if move == "return":
        used = con.execute(
            "SELECT count(*) FROM _enso_task_events WHERE task_id=? "
            "AND kind='moved' AND from_stage=? AND json_extract(payload,'$.move')='return' "
            "AND id > coalesce((SELECT max(id) FROM _enso_task_events WHERE task_id=? "
            "AND kind='workflow_reset'),0)",
            (task.id, task.stage, task.id),
        ).fetchone()[0]
        if used >= stage.max_returns:
            raise tasks.TaskError("Stage return limit exhausted; needs a human decision")
    tx: dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "engine": 2,
        "task_ref": task.ref,
        "run_id": None,
        "stage": task.stage,
        "to_stage": to,
        "route": route,
        "move": move,
        "status": "submitted",
        "spec_hash": _spec(task),
        "workflow_hash": _hash(_definition(project)),
        "definition": _definition(project),
        "stage_definition": stage_dict(stage),
        "inputs": workflow_state.input_ids(con, task.ref, stage, project),
        "output": workflow_state.result(output if output is not None else message),
        "approval": approve,
        "actor": actor,
        "message": message,
        "refs": attached,
        "checks": [],
        "hooks": [],
        "candidate": candidate,
        "starting_revision": candidate,
        "error": "",
        "attempts": 0,
        "repairs": 0,
        "started_at": db.now(),
        "ended_at": None,
    }
    _validate_approval(stage, tx)
    # The storage key is non-null; the data distinguishes a person from an executor run.
    con.execute(
        "INSERT INTO _enso_workflow_transactions VALUES (?,?,?,?,?,?)",
        (tx["id"], task.ref, "operator-" + tx["id"], task.stage, "submitted", json.dumps(tx)),
    )
    _accept_transaction(con, config, tx)
    return tasks._load(con, task.ref)


def interrupt(
    paths: Paths,
    config: Config,
    ref: str,
    run_id: str,
    reason: str,
    *,
    actor: str = tasks.ENSO_ACTOR,
    block: str | None = None,
) -> None:
    """Block an unaccepted run's task; ``actor`` and ``block`` name a person's stop.

    A failure keeps the first diagnostic the transaction recorded and is flagged for
    attention. A stop is the person's own decision: their reason replaces any repair
    feedback, the move is theirs, and nothing is flagged. The writer's explicit block, when
    it made one before ending, keeps its own reason either way.
    """
    with db.transaction(paths) as con:
        tx = _read(con, ref, run_id)
        if tx is not None and tx["status"] == "accepted":
            return
        task = tasks._load(con, ref)
        kind = block or "failure"
        if tx:
            if _finish_blocked_handoff(con, tx) is not None:
                block = None
            for result in tx["checks"]:
                if result["status"] == "running":
                    result.update(status="interrupted", error=reason)
            kind = block or tx.get("block") or "failure"
            tx.update(
                status="blocked",
                block=kind,
                error=reason if block else tx["error"] or reason,
                ended_at=db.now(),
            )
            _save(con, tx)
        if task.claim_run_id == run_id and task.stage in config.projects[task.project].stage_names:
            tasks._apply_move(
                con,
                task,
                "block",
                "blocked",
                actor=actor,
                run_id=run_id,
                message=tx["error"] if tx else reason,
                after_ref=None,
                attention=block is None,
                config=config,
                transaction_id=tx["id"] if tx else None,
                block=kind,
            )


async def drain_events(paths: Paths, config: Config, *, ref: str | None = None) -> None:
    """Bounded delivery with stable IDs; interrupted effects need an explicit receipt."""
    try:
        lock = locks.acquire(paths.lock("workflow-events"))
    except BlockingIOError:
        return
    try:
        with db.reader(paths) as con:
            rows = con.execute(
                "SELECT data FROM _enso_workflow_events "
                "WHERE status IN ('pending','running','failed','uncertain') ORDER BY rowid"
            ).fetchall()
        stalled: set[str] = set()
        for row in rows:
            event = json.loads(row[0])
            if event["task_ref"] in stalled:
                continue
            if event["status"] == "uncertain":
                stalled.add(event["task_ref"])
                continue
            if ref and event["task_ref"] != ref:
                continue
            task = tasks.get(paths, event["task_ref"])
            project = config.projects.get(task.project)
            if (
                event.get("engine") != 2
                or task.workflow_version != 2
                or project is None
                or not project.active
            ):
                continue
            if event["status"] == "running":
                event.update(
                    status="uncertain",
                    error=(
                        "Delivery interrupted; inspect the external effect "
                        "and resolve its receipt before retrying"
                    ),
                )
                _save_event(paths, event)
                tasks.note(
                    paths,
                    task.ref,
                    actor=tasks.ENSO_ACTOR,
                    run_id=None,
                    message=event["error"],
                    attention=True,
                )
                stalled.add(task.ref)
                continue
            if event["attempts"] >= event.get("max_attempts", 3):
                stalled.add(task.ref)
                continue
            if task.claim_run_id:
                continue
            event["status"] = "running"
            event["attempts"] += 1
            _save_event(paths, event)
            info = event["worktree"]
            # Whoever drains the queue, the hook acts for Enso: never as that caller's job,
            # run, or chat turn, so an untargeted send goes to the configured notify target.
            env = {
                **messages.without_identity(os.environ),
                "ENSO_HOME": str(paths.home),
                "ENSO_EVENT_ID": event["event_id"],
                "ENSO_TASK": event["task_ref"],
                "ENSO_TASK_TITLE": event.get("title", ""),
                "ENSO_PROJECT": event["project"],
                "ENSO_FROM_STAGE": event["from_stage"],
                "ENSO_TO_STAGE": event["to_stage"],
                "ENSO_MESSAGE": event.get("message", ""),
                "ENSO_BLOCK_KIND": event.get("block", ""),
                "ENSO_RUN_ID": event["run_id"] or "",
                "ENSO_ATTEMPT": str(event["attempts"]),
                "ENSO_TASK_DIR": event["cwd"],
                "ENSO_WORKSPACE": event["workspace"],
                "ENSO_PROJECT_REPO": info.get("repo", ""),
                "ENSO_BRANCH": info.get("branch", ""),
                "ENSO_BASE": info.get("base", ""),
                "ENSO_LIFECYCLE": "1",
            }
            try:
                cwd = project_directory(paths, event["workspace"], event["project"])
            except (OSError, ValueError) as exc:
                result: dict[str, Any] = {
                    "status": "error",
                    "exit_code": None,
                    "output": "",
                    "error": str(exc),
                    "duration_ms": 0,
                }
            else:
                result = await command(
                    event["command"], cwd=cwd, env=env, timeout=event["timeout"], name=event["name"]
                )
            event["deliveries"].append({**result, "attempt": event["attempts"], "at": db.now()})
            event.update(result)
            event["status"] = (
                "delivered"
                if result["status"] == "passed"
                else "uncertain"
                if result["status"] in ("timeout", "interrupted")
                else "failed"
            )
            _save_event(paths, event)
            if event["status"] in ("failed", "uncertain"):
                stalled.add(event["task_ref"])
                tasks.note(
                    paths,
                    event["task_ref"],
                    actor=tasks.ENSO_ACTOR,
                    run_id=None,
                    message=(
                        f"Lifecycle {event['name']} {event['status']} (event {event['event_id']}, "
                        f"attempt {event['attempts']}/{event.get('max_attempts', 3)}): "
                        f"{result['error'] or result['output'][-1000:]}"
                    ),
                    attention=True,
                )
    finally:
        os.close(lock)
    tasks.settle_dependencies(paths, config)


def _save_event(paths: Paths, event: dict[str, Any]) -> None:
    with db.transaction(paths) as con:
        con.execute(
            "UPDATE _enso_workflow_events SET status = ?, attempts = ?, data = ? WHERE id = ?",
            (event["status"], event["attempts"], json.dumps(event), event["event_id"]),
        )


def _operator() -> None:
    if tasks.in_run(os.environ) or os.environ.get("ENSO_LIFECYCLE"):
        raise tasks.TaskError("this recovery action is for the operator, outside an agent run")


def _recover_manual_claim(con: sqlite3.Connection, task: tasks.Task) -> None:
    """The caller owns the execution lock, which a live manual verifier holds throughout."""
    run_id = task.claim_run_id
    if run_id is None or not run_id.startswith("manual-"):
        raise tasks.TaskError("stop the active run before resetting its budget")
    previous = _read(con, task.ref, run_id)
    if previous and previous["status"] != "accepted":
        reason = "Operator recovered an interrupted manual verification"
        for result in previous["checks"]:
            if result["status"] == "running":
                result.update(status="interrupted", error=reason)
        previous.update(status="blocked", error=reason, ended_at=db.now())
        _save(con, previous)
    con.execute(
        "UPDATE _enso_tasks SET claim_run_id=NULL,claim_actor=NULL,claim_at=NULL,updated_at=? "
        "WHERE id=?",
        (db.now(), task.id),
    )
    tasks._record(
        con,
        task.id,
        "workflow_recovered",
        tasks.actor_from_env(os.environ),
        None,
        message="Recovered manual verification after acquiring its execution lock",
        payload={"run_id": run_id},
    )


def reset(paths: Paths, ref: str, message: str) -> None:
    """Replenish budgets and recover abandoned manual ownership; never fabricate evidence."""
    _operator()
    text = tasks.clean_text(message)
    if not text:
        raise tasks.TaskError("a recovery reason is required")
    try:
        with worktrees.execution_context(paths, ref):
            _reset_locked(paths, ref, text)
    except worktrees.WorktreeBusyError:
        raise tasks.TaskError("stop the active execution before resetting its budget") from None


def _reset_locked(paths: Paths, ref: str, text: str) -> None:
    with db.transaction(paths) as con:
        task = tasks._load(con, ref)
        if task.workflow_version != 2:
            raise tasks.TaskError("legacy work is paused; explicitly adopt it before recovery")
        if task.claim_run_id:
            _recover_manual_claim(con, task)
        tasks._record(
            con, task.id, "workflow_reset", tasks.actor_from_env(os.environ), None, message=text
        )
        rows = con.execute(
            "SELECT data FROM _enso_workflow_events WHERE task_ref = ? AND status = 'failed'",
            (task.ref,),
        ).fetchall()
        for row in rows:
            event = json.loads(row[0])
            event.update(status="pending", attempts=0)
            con.execute(
                "UPDATE _enso_workflow_events SET status='pending', attempts=0, data=? WHERE id=?",
                (json.dumps(event), event["event_id"]),
            )


def _protected_changes(cwd: Path, baseline: str, project: ProjectConfig) -> list[str]:
    """Acceptance inputs the candidate changed since ``baseline``; new tests are allowed."""
    # Parsed as status/name pairs, so the whole list is needed: _run's default 64 KiB
    # tail drops the front of a long diff and misaligns every pair after it.
    keep = 64 * 1024 * 1024
    _, output = worktrees._git(
        ["diff", "--no-renames", "--name-status", "-z", baseline, "HEAD", "--"],
        cwd=cwd,
        keep=keep,
    )
    if len(output.encode()) >= keep:
        raise tasks.TaskError(f"changed-file list since {baseline[:12]} is too long to check")
    parts = output.rstrip("\0").split("\0") if output else []
    explicit = tuple(p for stage in project.stages for c in stage.checks for p in c.protect)
    protected = []
    for status, name in zip(parts[::2], parts[1::2], strict=True):
        if any(fnmatch.fnmatchcase(name, p) for p in (*explicit, *RULE_GLOBS)) or (
            project.protect_tests
            and status != "A"
            and any(fnmatch.fnmatchcase(name, p) for p in TEST_PATTERNS)
        ):
            protected.append(name)
    return sorted(protected)


def _rule_digest(cwd: Path, baseline: str, project: ProjectConfig) -> str:
    blobs = []
    for name in _protected_changes(cwd, baseline, project):
        code, value = worktrees._git(["ls-tree", "HEAD", "--", name], cwd=cwd, check=False)
        blobs.append([name, value.strip() if code == 0 and value else "deleted"])
    return _hash(blobs)


def _approval_baseline(project: ProjectConfig, info: dict[str, Any]) -> str:
    """The revision a guard will diff against, so an early approval matches it later.

    Integration diffs the rebased candidate against its target, which is the candidate's
    own changes; before the rebase, the merge base with the target branch gives the same.
    """
    if not any(stage.integrate for stage in project.stages):
        return info["start_revision"]
    code, base = worktrees._git(
        ["merge-base", f"refs/heads/{info['base']}", "HEAD"], cwd=Path(info["path"]), check=False
    )
    return base.strip() if code == 0 and base.strip() else info["start_revision"]


def _waiting_on_approval(con: sqlite3.Connection, task: tasks.Task) -> dict[str, Any] | None:
    """The handoff an approval would release: blocked only on changed acceptance inputs."""
    if task.stage != "blocked" or not task.previous_stage:
        return None
    tx = _read(con, task.ref)
    if (
        tx is None
        or tx["status"] != "blocked"
        or tx.get("block") != "approval"
        or tx["stage"] != task.previous_stage
        or tx.get("move") != "advance"
    ):
        return None
    # Only while that block still stands: a person may have resumed and blocked it again.
    row = con.execute(
        "SELECT payload FROM _enso_task_events WHERE task_id=? AND kind='moved' "
        "ORDER BY id DESC LIMIT 1",
        (task.id,),
    ).fetchone()
    block = json.loads(row["payload"]) if row else {}
    if block.get("transaction_id") != tx["id"] or block.get("block") != "approval":
        return None
    return tx


def _pending_events(con: sqlite3.Connection, ref: str) -> bool:
    return bool(
        con.execute(
            "SELECT 1 FROM _enso_workflow_events WHERE task_ref=? "
            "AND status IN ('pending','running','failed','uncertain')",
            (ref,),
        ).fetchone()
    )


async def approve_rules(paths: Paths, config: Config, ref: str, message: str) -> Evaluation | None:
    """Record review of changed acceptance inputs; a handoff they blocked continues.

    The approval pins the reviewed content. When the task is blocked on exactly this, its
    held handoff resumes checking at once, as the same operator run: no job can claim the
    task in between, and the next stage receives the original handoff. Returns that
    evaluation, or None when nothing was waiting on the approval.
    """
    _operator()
    text = tasks.clean_text(message)
    if not text:
        raise tasks.TaskError("describe the acceptance rule review")
    task = tasks.get(paths, ref)
    ref = task.ref
    project = tasks._project(config, task.project, task.workspace)
    workflow_state.require_active(project, task)
    info = worktrees.lookup(paths, ref)
    if not info or not any(stage.checks for stage in project.stages):
        raise tasks.TaskError("there is no checked worktree candidate to review")
    cwd = Path(info["path"])
    digest = _rule_digest(cwd, _approval_baseline(project, info), project)
    run_id = "manual-" + uuid.uuid4().hex
    actor = tasks.actor_from_env(os.environ)
    try:
        with worktrees.execution_context(paths, ref):
            with db.transaction(paths) as con:
                current = tasks._load(con, ref)
                if current.claim_run_id:
                    raise tasks.TaskError("stop the active run before approving changed tests")
                held = _waiting_on_approval(con, current)
                if held is not None and _pending_events(con, ref):
                    raise tasks.TaskError("finish pending lifecycle scripts before approving")
                tasks._record(
                    con,
                    current.id,
                    "rules_approved",
                    actor,
                    None,
                    message=text,
                    payload={
                        "digest": digest,
                        "workflow_hash": _hash(_definition(project)),
                        "spec_hash": _spec(current),
                    },
                )
                if held is None:
                    return None
                # Back into the stage and claimed in one transaction; hooks already saw the
                # block, and the stage's next move enqueues them again.
                tasks._apply_move(
                    con,
                    current,
                    "resume",
                    held["stage"],
                    actor=actor,
                    run_id=run_id,
                    message="Changed tests approved; checking the handoff again",
                    after_ref=None,
                    config=config,
                    hooks=False,
                )
                _claim_manual(con, current, run_id, actor)
            return await _operator_handoff(
                paths,
                config,
                ref,
                run_id,
                message=held["message"],
                actor=held.get("actor", actor),
                refs=[tuple(item) for item in held.get("refs", [])],
                route=held.get("route"),
                output=held.get("output"),
                approve=held.get("approval"),
            )
    except worktrees.WorktreeBusyError:
        raise tasks.TaskError("stop the active execution before approving") from None


def _claim_manual(con: sqlite3.Connection, task: tasks.Task, run_id: str, actor: str) -> None:
    con.execute(
        "UPDATE _enso_tasks SET claim_run_id=?,claim_actor=?,claim_at=? WHERE id=?",
        (run_id, actor, db.now(), task.id),
    )


async def _operator_handoff(
    paths: Paths,
    config: Config,
    ref: str,
    run_id: str,
    *,
    message: str,
    actor: str,
    refs: list[tuple[str, str]] | None = None,
    route: str | None = None,
    output: Any = None,
    approve: str | None = None,
) -> Evaluation:
    """Submit and check an advance for a task this operator run holds; block on failure.

    The caller holds the task's execution lock and has claimed the task for ``run_id``.
    """
    task = tasks.get(paths, ref)
    project = tasks._project(config, task.project, task.workspace)
    stage = project.stage(task.stage)
    assert stage is not None
    try:
        if project.repo and stage.worktree is not False:
            await execution.run_sync(worktrees.prepare, paths, project, ref)
        await execution.run_sync(start, paths, config, ref, run_id)
        with db.transaction(paths) as con:
            current = tasks._load(con, ref)
            submit(
                con,
                current,
                "advance",
                workflow_state.destination(
                    project, current, "advance", route if route != current.route else None
                )[1],
                message,
                actor,
                run_id,
                list(refs or []),
                route=route,
                output=output,
                approve=approve,
            )
        result = await evaluate(
            paths,
            config,
            ref,
            run_id,
            {
                **os.environ,
                "ENSO_HOME": str(paths.home),
                "ENSO_TASK": ref,
                "ENSO_RUN_ID": run_id,
            },
        )
        if result.status != "accepted":
            interrupt(paths, config, ref, run_id, result.feedback)
        return result
    except BaseException:
        interrupt(paths, config, ref, run_id, "manual verification interrupted")
        raise


async def verify_manual(
    paths: Paths,
    config: Config,
    ref: str,
    message: str,
    *,
    route: str | None = None,
    output: Any = None,
    approve: str | None = None,
) -> Evaluation:
    """Operator checkpoint/check-only acceptance; no model and no unchecked override."""
    _operator()
    task = tasks.get(paths, ref)
    project = tasks._project(config, task.project, task.workspace)
    workflow_state.require_active(project, task)
    selected = project.stage(task.stage)
    if selected and selected.command:
        raise tasks.TaskError("command stages must run their configured stage job")
    if project.stage(task.stage) is None:
        raise tasks.TaskError("resume the task into its stage before verification")
    if not message.strip():
        raise tasks.TaskError("a handoff message is required")
    run_id = "manual-" + uuid.uuid4().hex
    actor = tasks.actor_from_env(os.environ)  # the operator; the run id marks the verification
    with worktrees.execution_context(paths, task.ref):
        with db.transaction(paths) as con:
            current = tasks._load(con, ref)
            if current.claim_run_id:
                raise tasks.TaskError("another run holds this task")
            if _pending_events(con, task.ref):
                raise tasks.TaskError("finish pending lifecycle scripts before verifying")
            _claim_manual(con, current, run_id, actor)
        return await _operator_handoff(
            paths,
            config,
            ref,
            run_id,
            message=message,
            actor=actor,
            route=route,
            output=output,
            approve=approve,
        )


def reroute(
    paths: Paths, config: Config, ref: str, route: str, message: str, *, adopt: bool = False
) -> tasks.Task:
    """Audited operator reroute/adoption; reuse only a valid prefix and retain budgets."""
    _operator()
    if not message.strip():
        raise tasks.TaskError("give the reason for this route decision")
    with worktrees.execution_context(paths, ref), db.transaction(paths) as con:
        task = tasks._load(con, ref)
        project = tasks._project(config, task.project, task.workspace)
        workflow_state.require_active(project, None if adopt else task)
        if project.ios_qa and route != "full":
            raise tasks.TaskError("Native verification requires the full signoff route")
        if task.finished or task.claim_run_id or _pending_events(con, task.ref):
            raise tasks.TaskError(
                "finish active execution and lifecycle work before changing this route"
            )
        if adopt:
            if task.workflow_version == 2:
                raise tasks.TaskError("this task already uses the current engine")
            selected, target = workflow_state.intake(project, route)
            workflow_state.accept_output(
                con,
                task.ref,
                "request",
                {"text": task.title + "\n\n" + task.body},
                {},
                actor=tasks.actor_from_env(os.environ),
            )
        else:
            stage = project.stage(
                (task.previous_stage or task.stage) if task.stage == "blocked" else task.stage
            )
            if stage is not None:
                used = con.execute(
                    "SELECT count(*) FROM _enso_task_events WHERE task_id=? "
                    "AND kind='rerouted' AND from_stage=? AND id > coalesce((SELECT max(id) "
                    "FROM _enso_task_events WHERE task_id=? AND kind='workflow_reset'),0)",
                    (task.id, stage.name, task.id),
                ).fetchone()[0]
                if used >= stage.max_returns:
                    raise tasks.TaskError(
                        "reroute budget exhausted; an explicit workflow retry is required"
                    )
            selected, target = route, workflow_state.reroute_target(con, project, task, route)
        con.execute(
            "UPDATE _enso_tasks SET workflow_version=2,route=? WHERE id=?", (selected, task.id)
        )
        tasks._record(
            con,
            task.id,
            "adopted" if adopt else "rerouted",
            tasks.actor_from_env(os.environ),
            None,
            from_stage=task.previous_stage or task.stage,
            to_stage=target,
            message=message,
            payload={"from_route": task.route, "route": selected},
        )
        return tasks._apply_move(
            con,
            tasks._load(con, ref),
            "resume",
            target,
            actor=tasks.actor_from_env(os.environ),
            run_id=None,
            message=message,
            after_ref=None,
            config=config,
        )


def resolve_event(paths: Paths, ref: str, event_id: str, disposition: str, message: str) -> None:
    """A person records a receipt or explicitly authorizes another attempt after uncertainty."""
    _operator()
    if disposition not in ("delivered", "retry") or not message.strip():
        raise tasks.TaskError(
            "choose delivered or retry and give the external receipt or retry reason"
        )
    with worktrees.execution_context(paths, ref), db.transaction(paths) as con:
        row = con.execute(
            "SELECT data FROM _enso_workflow_events WHERE id=? AND task_ref=?", (event_id, ref)
        ).fetchone()
        if row is None:
            raise tasks.TaskError("no such lifecycle event for this task")
        event = json.loads(row[0])
        if event.get("engine") != 2 or event["status"] != "uncertain":
            raise tasks.TaskError("only an uncertain current-engine delivery can be resolved")
        event.update(
            status="delivered" if disposition == "delivered" else "pending",
            receipt=message,
            resolved_by=tasks.actor_from_env(os.environ),
        )
        if disposition == "retry":
            event["max_attempts"] = event["attempts"] + 1
        con.execute(
            "UPDATE _enso_workflow_events SET status=?,data=? WHERE id=?",
            (event["status"], json.dumps(event), event_id),
        )
        task = tasks._load(con, ref)
        tasks._record(
            con,
            task.id,
            "delivery_resolved",
            tasks.actor_from_env(os.environ),
            None,
            message=message,
            payload={"event_id": event_id, "decision": disposition},
        )


def approval_candidate(paths: Paths, config: Config, task: tasks.Task) -> str | None:
    project = config.projects.get(task.project)
    stage = project.stage(task.stage) if project else None
    if not project or not project.repo or not stage or not stage.human:
        return None
    info = worktrees.lookup(paths, task.ref)
    return _revision(Path(info["path"])) if info and info.get("status") != "removed" else None
