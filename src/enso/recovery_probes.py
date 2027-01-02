"""Trusted project checks and the optional coding worker's isolated database probe."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import execution, maintenance, tasks, worktrees
from .config import Paths, ProjectConfig


@dataclass(frozen=True)
class Request:
    task: tasks.Task
    event: tasks.TaskEvent
    kind: str

    def identifiers(self) -> dict[str, Any]:
        return dict(
            workspace=self.task.workspace,
            project=self.task.project,
            ref=self.task.ref,
            stage=self.event.from_stage,
            kind=self.kind,
            event=self.event.id,
        )


def adapter(paths: Paths, request: Request, *, coding: bool) -> Path | None:
    """Prefer an explicit home-local check, including when it is broken."""
    task = request.task
    roots = [paths.home / "recovery"]
    if coding:
        roots.append(Path.home() / ".config/enso-agent/recovery")
    for root in roots:
        path = root / task.workspace / task.project / request.kind
        if path.exists() or path.is_symlink():
            return path
    return None


def builtin(request: Request) -> bool:
    """The worker registry names base jobs; numbered stage copies share their entry."""
    if request.kind != "worker-access" and not (
        request.kind == "sandbox-db"
        and request.event.from_stage == "qa"
        and os.environ.get("WORKFLOW_SANDBOX_DB") == "postgres"
    ):
        return False
    jobs = Path.home() / ".config/enso-agent/worker-jobs"
    job = re.sub(r"-\d+$", "", request.event.actor.removeprefix("job:"))
    return jobs.is_file() and job in jobs.read_text().splitlines()


def _environment() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if k not in {"ENSO_JOB", "ENSO_TASK", "ENSO_TASK_DIR"} and not k.startswith("ENSO_RUN_")
    }


async def _run(
    cmd: list[str],
    cwd: Path,
    *,
    timeout: int = 30,
    data: bytes | None = None,
    limit: int = 65536,
    extra: dict[str, str] | None = None,
) -> str:
    output, _, code, expired = await execution.run_process(
        cmd,
        cwd=cwd,
        env=_environment() | (extra or {}),
        timeout=timeout,
        label="workflow prerequisite",
        stdin=data,
        merge_stderr=False,
        output_keep=limit + 1,
    )
    if expired or code != 0 or len(output.encode()) > limit:
        raise ValueError("prerequisite not verified")
    return output


async def _external(handler: Path, request: Request) -> str | None:
    for directory in handler.parents[:3]:
        parent = directory.lstat()
        if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
            return None
    info = handler.lstat()
    if (
        handler.resolve() != handler
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o022
        or not info.st_mode & 0o100
    ):
        return None
    answer = json.loads(
        await _run(
            [str(handler)],
            handler.parent,
            timeout=90,
            limit=4096,
            data=json.dumps(request.identifiers()).encode(),
        )
    )
    if not isinstance(answer, dict) or answer.get("ready") is not True:
        return None
    handoff = answer.get("handoff")
    if (
        type(answer.get("event")) is int
        and answer["event"] == request.event.id
        and isinstance(handoff, str)
        and tasks.clean_text(handoff).strip()
    ):
        return tasks.clean_text(handoff).strip()
    return None


# This program runs inside the worker. It never exports the seed file or a password.
_SEED = """import json,os,subprocess,sys
if os.environ['PGHOST'] != '127.0.0.1' or os.environ['PGDATABASE'] != 'worker':
    sys.exit(1)
with open(os.environ['ENSO_TEST_ACCOUNTS']) as f:
    accounts=json.load(f)
if not accounts or not all(v.get('email') and v.get('password') for v in accounts.values()):
    sys.exit(1)
if not set(sys.argv[1:]).issubset(accounts):
    sys.exit(1)
subprocess.run(['psql','-XAtqc','SELECT 1'],check=True,stdout=subprocess.DEVNULL)
"""


async def _database(
    paths: Paths, project: ProjectConfig, request: Request, worker: str
) -> str | None:
    task = request.task
    tree = worktrees.worktree_path(paths, project, task.ref)
    state = paths.project(task.workspace, task.project) / "state" / f"{task.ref}.json"
    repo = os.environ.get("WORKFLOW_REPO", "")
    base = os.environ.get("WORKFLOW_BASE", project.base or "")
    if (
        not base
        or (project.base and project.base != base)
        or tree.resolve() != tree
        or not tree.is_dir()
    ):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        return None
    saved = maintenance.read_json(state)
    head = saved.get("head", "")
    match = re.fullmatch(
        r"https://github[.]com/" + re.escape(repo) + r"/pull/([1-9][0-9]*)",
        saved.get("pr", ""),
        re.I,
    )
    if not match or not re.fullmatch("[0-9a-f]{40}", head):
        return None
    number = match[1]

    async def matches() -> bool:
        pr = json.loads(
            await _run(
                [
                    "gh",
                    "pr",
                    "view",
                    number,
                    "--repo",
                    repo,
                    "--json",
                    "state,isDraft,headRefOid,baseRefName,reviewDecision,labels",
                ],
                tree,
            )
        )
        held = {"hold", "no-agent", "do-not-merge", "needs-human", "paused"}
        return (
            pr["state"] == "OPEN"
            and pr["isDraft"] is False
            and pr["headRefOid"] == head
            and pr["baseRefName"] == base
            and pr["reviewDecision"] != "CHANGES_REQUESTED"
            and not any(label["name"].lower() in held for label in pr["labels"])
            and maintenance.read_json(state) == saved
            and (await _run(["git", "rev-parse", "HEAD"], tree)).strip() == head
        )

    if not await matches():
        return None
    roles = ["admin"] if re.search(r"\badmin\b", request.event.message, re.I) else []
    await _run(
        [worker, "check", "--", "python3", "-c", _SEED, *roles],
        tree,
        timeout=900,
        extra=dict(ENSO_TASK=task.ref, ENSO_TASK_DIR=str(tree), ENSO_CANDIDATE=head),
    )
    if not await matches():
        return None
    return (
        f"Database setup and synthetic accounts verified at {head[:12]}. "
        "Run the candidate locally with ENSO_TEST_ACCOUNTS and loopback services. "
        "Mock external effects. Keep all acceptance checks and report hosted-only gaps. "
        "Never use production accounts or data."
    )


async def verify(
    paths: Paths, project: ProjectConfig, request: Request, *, coding: bool
) -> str | None:
    """Return only verified instructions, never diagnostic output from a failed command."""
    try:
        handler = adapter(paths, request, coding=coding)
        if handler is not None:
            return await _external(handler, request)
        if coding and builtin(request):
            worker = str(Path.home() / ".local/bin/enso-worker")
            await _run([worker, "ls", "--probe"], paths.home, timeout=45)
            if request.kind == "worker-access":
                return "Sandbox listing succeeded. Recheck the original action before proceeding."
            return await _database(paths, project, request, worker)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        maintenance.UpdateError,
        worktrees.WorktreeError,
    ):
        return None
    return None


async def already_merged(paths: Paths, project: ProjectConfig, request: Request) -> bool:
    """Only wake the trusted reconciliation stage. It must still prove delivery."""
    folder = paths.project(project.workspace, project.key)
    repo = os.environ.get("WORKFLOW_REPO", "")
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
        or not project.base
        or not (folder / "reconcile_merge.py").is_file()
    ):
        return False
    try:
        state = maintenance.read_json(folder / "state" / f"{request.task.ref}.json")
        pr = state.get("pr", "")
        if not re.fullmatch(r"https://github.com/" + re.escape(repo) + r"/pull/[1-9][0-9]*", pr):
            return False
        output = await _run(
            ["gh", "pr", "view", pr, "-R", repo, "--json", "state,baseRefName,mergeCommit"],
            paths.home,
            timeout=15,
        )
        row = json.loads(output)
        return (
            row["state"] == "MERGED"
            and row["baseRefName"] == project.base
            and bool(re.fullmatch("[0-9a-f]{40}", row["mergeCommit"]["oid"]))
        )
    except OSError, ValueError, KeyError, TypeError, maintenance.UpdateError:
        return False


async def occupied(paths: Paths, refs: set[str]) -> set[str]:
    """Check the worker pool once per maintenance tick before assigning replacement work."""
    worker = Path.home() / ".local/bin/enso-worker"
    if not refs or not worker.exists():
        return set()
    try:
        lines = await _run([str(worker), "ls"], paths.home, timeout=15)
    except OSError, ValueError:
        return refs
    running = [
        line.split()[0].lower()
        for line in lines.splitlines()
        if line.strip() and line.split()[-1].lower() == "running"
    ]
    return {ref for ref in refs if any(name.startswith(f"w-{ref.lower()}-") for name in running)}
