"""VM half of a client handoff, invoked with the managed runtime's Python over SSH.

The task keeps its Lore dispatch identity. The normal scheduler respects
its execution claim. The ticket ref, workspace, project, checkout and handoff id
must agree before either operation can touch the worktree.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from enso import db, maintenance, tasks, workflow_state, worktrees
from enso.config import Paths, ProjectConfig, load_config


def git(tree: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", tree, *args], capture_output=True, text=True, timeout=60)
    if proc.returncode:
        raise ValueError(f"git {args[0]} refused in the task worktree")
    return proc.stdout.strip()


def sandbox_idle(ref: str) -> None:
    worker = Path.home() / ".local/bin/enso-worker"
    if worker.exists():
        rows = subprocess.run(
            [worker, "ls"], capture_output=True, text=True, timeout=30, check=True
        )
        if any(
            line.startswith(f"w-{ref.lower()}-") and line.split()[-1].lower() == "running"
            for line in rows.stdout.splitlines()
        ):
            raise ValueError(f"{ref} has a running worker sandbox; let it collect its work first")


def checkout(paths: Paths, ref: str, repo: str) -> tuple[Path, str, str]:
    record = worktrees.lookup(paths, ref)
    if not record or record["status"] != "ready":
        raise ValueError(f"{ref} needs a prepared VM worktree before local handoff")
    _, tree = worktrees._verify(record)
    remote = git(tree, "remote", "get-url", "origin").removesuffix(".git")
    matches = re.fullmatch(
        r"(?:https://github(?:\.int\.exe\.xyz|\.com)/|git@github\.com:|ssh://git@github\.com/)([^/]+/[^/]+)",
        remote,
        re.I,
    )
    if not matches or matches[1].lower() != repo.lower():
        raise ValueError("VM worktree origin differs from the mapped client repository")
    branch = record["branch"]
    if git(tree, "status", "--porcelain"):
        raise ValueError(f"{ref} has unpublished working files or a changed branch on the VM")
    head = git(tree, "rev-parse", "HEAD")
    return tree, branch, head


def validate_stage(project_config: ProjectConfig, current: tasks.Task) -> None:
    workflow_state.require_active(project_config, current)
    route = workflow_state.path_for(project_config, current.route)
    stage = current.previous_stage if current.stage == "blocked" else current.stage
    if "build" not in route or stage not in route or route.index(stage) < route.index("build"):
        raise ValueError("editable handoff needs a task that has reached build")


def identify(
    paths: Paths,
    workspace: str,
    project: str,
    key: str,
    lease: str,
    action: str,
    revision: str,
    expected_ref: str,
) -> str | dict[str, Any]:
    with db.reader(paths) as con:
        rows = con.execute(
            "SELECT t.ref FROM _enso_tasks t JOIN _enso_task_refs r ON t.id=r.task_id "
            "WHERE t.workspace=? AND t.project=? AND r.kind='lore' AND r.value=? "
            "AND t.stage NOT IN ('done','cancelled')",
            (workspace, project, key),
        ).fetchall()
        # A reply can be lost after commit, even if the task has since finished.
        prior = con.execute(
            "SELECT e.payload FROM _enso_task_events e JOIN _enso_tasks t ON t.id=e.task_id "
            "WHERE e.run_id=? AND e.kind='client_returned' AND t.workspace=? AND t.project=?",
            (lease, workspace, project),
        ).fetchone()
    if prior:
        if action != "return":
            raise ValueError("this transfer finished; repeat return to recover the receipt")
        receipt = json.loads(prior[0])
        if receipt["head"] == revision and receipt["key"] == key:
            return dict(receipt)
        raise ValueError("this handoff already returned a different revision")
    if len(rows) != 1:
        raise ValueError(f"{key} needs exactly one unfinished Enso task; found {len(rows)}")
    ref = str(rows[0][0])
    if expected_ref and ref != expected_ref:
        raise ValueError("Lore and Enso disagree on the task reference")
    return ref


def receive_revision(
    paths: Paths, task: tasks.Task, lease: str, tree: Path, head: str, revision: str
) -> str:
    """Fast-forward under the worktree lock and durable claim, outside the DB write lock."""
    with db.reader(paths) as con:
        reserved = con.execute(
            "SELECT payload FROM _enso_task_events WHERE task_id=? AND kind='client_taken' "
            "AND run_id=?",
            (task.id, lease),
        ).fetchone()
    if not reserved:
        raise ValueError("no matching handoff receipt")
    start = str(json.loads(reserved[0])["head"])
    if head not in {start, revision}:
        raise ValueError("VM branch moved during handoff; reconcile before returning")
    if revision != start:
        if git(tree, "rev-parse", f"refs/enso/client/{lease}") != revision:
            raise ValueError("transferred revision differs from the return request")
        git(tree, "merge-base", "--is-ancestor", start, revision)
        git(tree, "-c", "core.hooksPath=/dev/null", "merge", "--ff-only", revision)
    return start


def transfer(
    action: str,
    workspace: str,
    project: str,
    key: str,
    lease: str,
    actor: str,
    revision: str,
    repo: str,
    expected_ref: str = "",
) -> dict[str, Any]:
    if action not in {"take", "return"} or not re.fullmatch(r"local-[0-9a-f]{32}", lease):
        raise ValueError("invalid handoff request")
    if revision and not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
        raise ValueError("invalid Git revision")
    paths = Paths.from_env()
    config = load_config(paths)
    found = identify(paths, workspace, project, key, lease, action, revision, expected_ref)
    if isinstance(found, dict):
        return found
    ref = found
    with worktrees.execution_context(paths, ref):
        task = tasks.get(paths, ref, workspace=workspace)
        if task.claim_run_id == lease and task.claim_actor != actor:
            raise ValueError("another operator holds this handoff")
        if task.claim_run_id not in (lease, None):
            raise ValueError(f"{ref} is held by {task.claim_actor}; retry after its run settles")
        if action == "return" and task.claim_run_id != lease:
            raise ValueError(f"this checkout does not hold {ref}")
        sandbox_idle(ref)
        tree, branch, head = checkout(paths, ref, repo)
        result = dict(ref=ref, key=key, path=str(tree), branch=branch, head=head, stage=task.stage)
        starting_head = (
            receive_revision(paths, task, lease, tree, head, revision)
            if action == "return"
            else head
        )
        with db.transaction(paths) as con:
            current = tasks._load(con, ref)
            if (
                current != task
                or current.finished
                or tasks._pending(con, ref)
                or con.execute(
                    "SELECT 1 FROM _enso_workflow_transactions WHERE task_ref=? AND "
                    "status IN ('working','submitted','checking','repairing') LIMIT 1",
                    (ref,),
                ).fetchone()
            ):
                raise ValueError("task or lifecycle work changed; retry after it settles")
            if current.after_ref:
                raise ValueError("task is waiting on a dependency")
            if action == "take":
                if current.claim_run_id is None:
                    validate_stage(config.projects[current.project], current)
                    now = db.now()
                    con.execute(
                        "UPDATE _enso_tasks SET claim_run_id=?,claim_actor=?,"
                        "claim_at=?,updated_at=? WHERE id=?",
                        (lease, actor, now, now, current.id),
                    )
                    tasks._record(con, current.id, "client_taken", actor, lease, payload=result)
                return result

            result["head"] = revision
            if revision != starting_head:
                project_config = config.projects[current.project]
                workflow_state.revisit(con, project_config, current, current.route, "build")
                tasks._apply_move(
                    con,
                    current,
                    "return",
                    "build",
                    actor=actor,
                    run_id=None,
                    message=f"Local changes returned for build verification at {revision}.",
                    after_ref=None,
                    config=config,
                )
                result["stage"] = "build"
            tasks._record(con, current.id, "client_returned", actor, lease, payload=result)
            con.execute(
                "UPDATE _enso_tasks SET claim_run_id=NULL,claim_actor=NULL,claim_at=NULL,"
                "updated_at=? WHERE id=?",
                (db.now(), current.id),
            )
        return result


if __name__ == "__main__":
    try:
        runtime = Paths.from_env()
        # The stable release and dev refresh both use this lock to drain access.
        fd = maintenance.acquire_access(runtime)
        try:
            if maintenance.paused(runtime):
                raise ValueError("VM maintenance is in progress")
            print(json.dumps(transfer(*sys.argv[1:])))
        finally:
            os.close(fd)
    except (
        maintenance.UpdateError,
        OSError,
        ValueError,
        RuntimeError,
        tasks.TaskError,
        worktrees.WorktreeError,
        subprocess.SubprocessError,
    ) as exc:
        sys.exit(str(exc))
