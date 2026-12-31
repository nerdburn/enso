"""Claim stage tasks, retain execution ownership, frame work, and settle interruptions.

The workflow engine accepts submissions after execution and checks stop. This module keeps
the task and worktree reserved through preparation and hands ownership back to the runner
for the complete transaction. See ``docs/tasks.md`` and ``docs/concepts.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import tempfile
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from .. import execution, ios_gate, maintenance, tasks, workflows, worktrees
from ..config import Config, Paths
from ..formatting import time_allowance
from . import Job

log = logging.getLogger(__name__)

INSTRUCTIONS_LIMIT = 64 * 1024
INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md")


@dataclass(frozen=True)
class StageRun:
    """One claimed task and everything the provider turn needs to work on it."""

    task: tasks.Task
    prompt: str | None = None  # None when preparation failed; ``error`` says why
    env: dict[str, str] = field(default_factory=dict)
    error: str = ""
    deferred: bool = False
    ownership: AbstractContextManager[object] | None = field(
        default=None, compare=False, repr=False
    )


def actor(job: Job) -> str:
    return f"job:{job.ref}"


async def _reserve(paths: Paths, config: Config, job: Job, run_id: str) -> tasks.Task | None:
    assert job.project is not None and job.stage is not None
    worker = asyncio.create_task(
        asyncio.to_thread(
            tasks.take, paths, config, job.project, job.stage, run_id=run_id, actor=actor(job)
        )
    )
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        task = await execution.finish_cleanup(worker)
        if task is not None:
            await execution.finish_cleanup(
                asyncio.to_thread(
                    workflows.interrupt,
                    paths,
                    config,
                    task.ref,
                    run_id,
                    "run cancelled while reserving the task",
                )
            )
        raise


def _instructions(repo: Path) -> tuple[str, str] | None:
    """The main checkout's ``AGENTS.md``, else ``CLAUDE.md``, verbatim and bounded; None without.

    Read from the main checkout rather than the task's worktree on purpose: the worktree is
    whatever the previous run's agent left there, and a file it edited must not come back
    framed as the project's own instructions for the next run or for the review stage.
    """
    for name in INSTRUCTION_FILES:
        candidate = repo / name
        if candidate.is_file():
            data = candidate.read_bytes()
            text = data[:INSTRUCTIONS_LIMIT].decode("utf-8", errors="replace")
            if len(data) > INSTRUCTIONS_LIMIT:
                text += f"\n[truncated: {name} exceeds {INSTRUCTIONS_LIMIT // 1024} KiB]"
            return str(candidate), text
    return None


def _prepare(
    paths: Paths,
    config: Config,
    job: Job,
    task: tasks.Task,
    run_id: str,
    gate_output: str,
    ownership: contextlib.ExitStack,
) -> StageRun:
    """Worktree, packet, and prompt for a claimed task; raises when the worktree fails."""
    assert job.project is not None
    project = config.projects[job.project]
    definition = project.stage(task.stage)
    env = {"ENSO_TASK": task.ref}
    info = None
    instructions = None
    recovery = None
    if project.repo is not None:
        env["ENSO_PROJECT_REPO"] = str(project.repo)
        instructions = _instructions(project.repo)
        if definition is None or definition.worktree is not False:
            info = worktrees.prepare(paths, project, task.ref)
            env["ENSO_TASK_DIR"] = str(info.path)
            if info.dirty:
                recovery = "uncommitted changes in " + ", ".join(info.dirty)
    proof = None
    if project.ios_qa and task.stage in ("qa", "merge"):
        if info is None:
            raise ValueError("Native verification requires the task worktree")
        images = None
        if task.stage == "qa":
            images = Path(ownership.enter_context(tempfile.TemporaryDirectory(prefix="enso-ios-")))
            env["ENSO_IOS_EVIDENCE_DIR"] = str(images)
        proof = ios_gate.admit(paths, project, task, info.path, images)
        if images:
            maintenance.write_json(images / "results.json", proof)
        if task.stage == "merge":
            # Pinned hosted merge scripts emit before-merge only for extension-enabled homes.
            (paths.home / "extensions").mkdir(mode=0o700, exist_ok=True)
            env.update(ENSO_IOS_MERGE=run_id, ENSO_PROJECT=project.key)
    transaction = workflows.start(paths, config, task.ref, run_id)
    if proof:
        transaction["ios_evidence"] = proof
    transaction["executor"] = {
        "job": job.ref,
        "workflow": job.workflow,
        "agent": {
            "provider": job.agent.provider,
            "model": job.agent.model,
            "effort": job.agent.effort,
        }
        if job.agent
        else None,
        "command": definition.command if definition else None,
    }
    transaction["instructions"] = {
        "job": str(job.path),
        "prompt": job.prompt,
        "sha256": hashlib.sha256(job.path.read_bytes()).hexdigest(),
        "project": instructions,
        "stage": definition.instructions if definition else "",
    }
    transaction["skills"] = [
        {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        for root in (paths.home / "skills", paths.workspace(job.workspace) / "skills")
        for path in sorted(root.glob("*/SKILL.md"))
        if path.is_file()
    ]
    workflows._update(paths, transaction)
    ctx = tasks.context(paths, config, task.ref, env={"ENSO_RUN_ID": run_id, "ENSO_JOB": job.ref})
    parts = [
        tasks.render_task_block(
            ctx,
            working_dir=str(info.path) if info else None,
            main_checkout=str(project.repo) if info else None,
            branch=info.branch if info else None,
            base=info.base if info else None,
            recovery=recovery,
            project_instructions=instructions[0] if instructions else None,
            time=time_allowance(job.timeout, datetime.now().astimezone()) if job.agent else None,
        )
    ]
    if instructions:
        parts.append(f"[Project instructions — {instructions[0]}]\n{instructions[1]}")
    if definition and definition.instructions:
        parts.append(definition.instructions)
    parts.append(job.prompt.replace("{{gate_output}}", gate_output))
    if proof and task.stage == "qa":
        parts.append(ios_gate.handoff(proof))
    elif project.ios_qa and task.stage in ios_gate.INSTRUCTIONS:
        parts.append(ios_gate.INSTRUCTIONS[task.stage])
    return StageRun(task, "\n\n".join(parts), env)


async def begin(
    paths: Paths, config: Config, job: Job, run_id: str, gate_output: str
) -> StageRun | None:
    """Claim the readiest task for this run and prepare it; None when nothing waits.

    Preparation faults block the task with their diagnostic; cancellation waits until the
    actual setup worker stops before releasing ownership.
    """
    assert job.project is not None and job.stage is not None
    if job.workflow != 2 or not config.projects[job.project].active:
        raise tasks.TaskError("legacy or paused stage job cannot execute")
    if config.projects[job.project].workspace != job.workspace:
        raise tasks.TaskError("stage job and project must belong to the same workspace")
    task = await _reserve(paths, config, job, run_id)
    if task is None:
        return None
    log.info("run=%s took %s (%s)", run_id, task.ref, job.stage)
    ownership = contextlib.ExitStack()
    preparation: asyncio.Task[StageRun] | None = None
    entered = transferred = False
    try:
        ownership.enter_context(worktrees.execution_context(paths, task.ref))
        entered = True
        preparation = asyncio.create_task(
            asyncio.to_thread(_prepare, paths, config, job, task, run_id, gate_output, ownership)
        )
        prepared = await asyncio.shield(preparation)
        transferred = True
        return replace(prepared, ownership=ownership)
    except (worktrees.WorktreeBusyError, ios_gate.PendingError) as exc:
        # Acceptance can release its claim before its final hook/ownership cleanup. The
        # next stage may reserve the task in that gap, but must simply retry admission.
        await execution.run_sync(
            tasks.release,
            paths,
            task.ref,
            actor=tasks.ENSO_ACTOR,
            run_id=run_id,
            message=str(exc),
            reason="deferred",
        )
        return StageRun(task, error=str(exc), deferred=True)
    except (worktrees.WorktreeError, tasks.TaskError, ValueError, OSError) as exc:
        message = f"could not prepare {task.ref}: {exc}"
        if isinstance(exc, ios_gate.EvidenceError):
            message = f"Operator: [evidence] {exc}"
        log.warning("run=%s %s", run_id, message)
        await execution.run_sync(workflows.interrupt, paths, config, task.ref, run_id, message)
        return StageRun(task, error=message)
    except BaseException as exc:
        # A cancelled await does not stop a worker thread. Keep the task reserved until
        # setup really finishes, so another run cannot start writing into the same tree.
        cancelled = isinstance(exc, asyncio.CancelledError)
        status = "cancelled" if cancelled else f"error: {type(exc).__name__}: {exc}"

        async def settle_interrupted() -> None:
            if cancelled and preparation is not None:
                with contextlib.suppress(Exception):
                    await preparation
            message = f"run {run_id} ended ({status}) while preparing {task.ref}"
            log.warning("run=%s %s", run_id, message)
            try:
                await execution.run_sync(
                    workflows.interrupt, paths, config, task.ref, run_id, message
                )
                if tasks.get(paths, task.ref).claim_run_id == run_id:
                    await execution.run_sync(_release, paths, task.ref, run_id, message)
            except tasks.TaskError as release_exc:
                log.warning("run=%s could not release %s: %s", run_id, task.ref, release_exc)

        await execution.finish_cleanup(settle_interrupted())
        raise
    finally:
        if entered and not transferred:
            ownership.__exit__(None, None, None)


def end_ownership(stage: StageRun) -> StageRun:
    """Release only after setup, all writers, checks, settlement, and lifecycle work stop."""
    if stage.ownership is not None:
        stage.ownership.__exit__(None, None, None)
        return replace(stage, ownership=None)
    return stage


def _release(paths: Paths, ref: str, run_id: str, message: str) -> tasks.Task:
    """Release a stale claim whose stage no longer permits workflow settlement."""
    return tasks.release(
        paths, ref, actor=tasks.ENSO_ACTOR, run_id=run_id, message=message, reason="run_ended"
    )


def _end(
    paths: Paths,
    config: Config,
    ref: str,
    run_id: str,
    status: str,
    error: str = "",
    stop: tasks.StopRequest | None = None,
) -> tasks.Task:
    task = tasks.get(paths, ref)
    if task.claim_run_id != run_id:
        return task  # the agent handed off (or a person forced past the claim)
    if stop is not None:
        # The person's reason and identity become the block; see ``tasks.request_stop``.
        workflows.interrupt(
            paths, config, ref, run_id, stop.message, actor=stop.actor, block="stopped"
        )
        ended = f"run {run_id} stopped by {stop.actor}"
    else:
        reason = f"run {run_id} ended ({status})"
        workflows.interrupt(
            paths, config, ref, run_id, reason + (f": {error}" if error else " without a handoff")
        )
        ended = f"{reason} without a handoff"
    task = tasks.get(paths, ref)
    if task.claim_run_id != run_id:
        return task
    return _release(paths, ref, run_id, ended)


async def end(
    paths: Paths,
    config: Config,
    stage: StageRun,
    run_id: str,
    status: str,
    error: str = "",
    stop: tasks.StopRequest | None = None,
) -> tasks.Task:
    """Block an unaccepted transaction and release its claim after execution stopped."""
    return await execution.run_sync(
        _end, paths, config, stage.task.ref, run_id, status, error, stop
    )


def release_orphans(paths: Paths, config: Config, run_id: str, message: str) -> list[str]:
    """Let go of every claim a run that never finished still holds; the refs released.

    The runner's recovery closes the run rows an earlier Enso left ``running``; the claims
    those runs took would otherwise point at a dead run forever, and a claimed task is never
    ready. Block interrupted work so restarting the scheduler cannot reset repair budgets.
    """
    released = []
    for task in tasks.claimed_by(paths, run_id):
        try:
            workflows.interrupt(paths, config, task.ref, run_id, message)
            if tasks.get(paths, task.ref).claim_run_id == run_id:
                _release(paths, task.ref, run_id, message)
        except tasks.TaskError as exc:
            log.warning("run=%s could not release %s: %s", run_id, task.ref, exc)
            continue
        released.append(task.ref)
    return released


async def sweep(paths: Paths, config: Config, key: str, failures: dict[str, str]) -> list[str]:
    """Remove finished, clean worktrees of a repo project; never raises.

    ``failures`` remembers the last failure per project between calls, so a sweep that fails
    the same way every tick is logged once at warning level rather than once a minute.
    """
    project = config.projects.get(key)
    if project is None or project.repo is None:
        return []
    try:
        removed = await asyncio.to_thread(worktrees.sweep, paths, project)
    except (worktrees.WorktreeError, OSError) as exc:
        message = str(exc)
        if failures.get(key) != message:
            log.warning("sweep %s failed: %s", key, message)
            failures[key] = message
        return []
    failures.pop(key, None)
    if removed:
        log.info("sweep %s removed %s", key, ", ".join(removed))
    return removed
