"""Validate, install, and resume a project's workflow preset without losing user files."""

from __future__ import annotations

import contextlib
import hashlib
import os
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import db, frontmatter, jobs, locks, maintenance, tasks, workflows, worktrees
from .config import (
    Agent,
    Config,
    Paths,
    ProjectConfig,
    config_lock,
    load_config,
    parse_project,
    resolve_workspace,
)
from .jobs.runner import acquire_all_locks
from .providers import PROVIDER_CLASSES


@dataclass(frozen=True)
class Change:
    path: Path
    before: bytes | None
    after: bytes
    mode: int = 0o600


def _digest(data: bytes | None) -> str | None:
    return hashlib.sha256(data).hexdigest() if data is not None else None


def _safe_path(paths: Paths, relative: str) -> Path:
    path = paths.home / relative
    if Path(relative).is_absolute() or ".." in Path(relative).parts:
        raise ValueError("workflow operation contains an invalid path")
    current = path
    while current != paths.home:
        if current.is_symlink():
            raise ValueError(f"workflow migration will not replace a symbolic link: {current}")
        current = current.parent
    return path


def _change(paths: Paths, path: Path, after: bytes, mode: int = 0o600) -> Change:
    _safe_path(paths, str(path.relative_to(paths.home)))
    return Change(path, path.read_bytes() if path.exists() else None, after, mode)


def _review_agent(config: Config, agent: Agent) -> dict[str, str]:
    """A different provider reviews what another built, when one is configured."""
    for name, provider in config.providers.items():
        if name == agent.provider or not provider.models:
            continue
        levels = PROVIDER_CLASSES[name].effort_levels
        effort = agent.effort if agent.effort in levels else "high"
        if effort in levels:
            return {"provider": name, "model": provider.models[0], "effort": effort}
    return {"provider": agent.provider, "model": agent.model, "effort": agent.effort}


def _job_text(path: Path, fields: dict[str, Any], prompt: str, config: Config) -> bytes:
    complete = {"schedule": None, **fields}
    for key, cls in (
        ("agent", jobs.JobAgent),
        ("gate", jobs.JobHook),
        ("postrun", jobs.JobHook),
        ("concurrency", jobs.JobConcurrency),
    ):
        if key in complete:
            complete[key] = cls(**complete[key])
    job = jobs.Job(
        dir_name=path.parent.name,
        workspace=path.parents[2].name,
        path=path,
        prompt=prompt,
        **complete,
    )
    problems = jobs.validate(job, config)
    if problems:
        raise ValueError("; ".join(problems))
    return jobs.render(fields, prompt).encode()


def _idle(paths: Paths, key: str) -> list[tasks.Task]:
    existing = tasks.list_tasks(paths, project=key, all=True)
    summaries = workflows.current_summaries(paths, [t.ref for t in existing])
    if any(t.claim_run_id for t in existing) or any(
        t["status"] in workflows.ACTIVE for t in summaries.values()
    ):
        raise ValueError("stop active project runs before changing the workflow")
    if any(
        event["status"] in workflows.PENDING_EVENTS
        for task in existing
        for event in workflows.event_history(paths, task.ref)
    ):
        raise ValueError("complete or retry pending project lifecycle hooks before migration")
    return existing


def _plan(
    paths: Paths,
    config: Config,
    key: str,
    stages: list[str | dict],
    prompts: dict[str, str],
    *,
    hooks: dict[str, str],
    scripts: dict[str, str],
    development: bool,
    migrate: bool,
    base: str | None,
    worktree_root: str | None,
) -> tuple[list[Change], dict[str, Any], list[jobs.Job]]:
    project = config.projects[key]
    if development and project.repo is None:
        raise ValueError("the development preset requires a repository")
    existing = _idle(paths, key)
    names = [stage if isinstance(stage, str) else stage["name"] for stage in stages]
    invalid = [
        t.ref
        for t in existing
        if t.workflow_version == 2
        and (
            t.stage not in (*names, *tasks.BUILTIN_STAGES)
            or (t.previous_stage and t.previous_stage not in names)
        )
    ]
    if invalid:
        raise ValueError(
            "replacement workflow does not contain existing task stages: " + ", ".join(invalid)
        )
    path = paths.project(project.workspace, key) / "PROJECT.md"
    project_document = frontmatter.read(path)
    entry = dict(project_document.fields)
    entry.update(stages=stages, workflow=2, enabled=False, max_concurrency=3 if development else 1)
    entry.pop("paths", None)
    entry.pop("default_path", None)
    if hooks:
        # The project's own hooks win; the preset only fills in the ones it lacks.
        entry["hooks"] = {**hooks, **dict(entry.get("hooks") or {})}
    if base is not None:
        entry["base"] = base
    if worktree_root is not None:
        entry["worktree_root"] = worktree_root
    problems: list[str] = []
    replacement = parse_project(paths, project.workspace, key, entry, problems)
    if problems:
        raise ValueError("; ".join(problems))
    changed = replace(config, projects={**config.projects, key: replacement})
    all_jobs, faults = jobs.load_jobs(paths, config)
    old_jobs = [job for job in all_jobs if job.project == key]
    if old_jobs and not migrate:
        raise ValueError("project has stage jobs; use --migrate to preserve and retire them")
    if any(job.ref in faults for job in old_jobs):
        raise ValueError("repair invalid project jobs before migration")
    changes: dict[Path, Change] = {}
    for job in old_jobs:
        original = job.path.read_bytes()
        backup = job.path.with_name("JOB.md.pre-workflow")
        if backup.exists() and backup.read_bytes() != original:
            raise ValueError(f"preserving an existing migration backup: {backup}")
        changes[backup] = _change(paths, backup, original)
        document, error = frontmatter.parse(original.decode())
        if document is None:
            raise ValueError(f"cannot archive {job.path}: {error}")
        fields = dict(document.fields)
        fields.update(enabled=False, workflow=1)
        changes[job.path] = _change(
            paths,
            job.path,
            jobs.render(fields, document.body).encode(),
        )
    changes.update(_script_changes(paths, paths.project(project.workspace, key), entry, scripts))
    targets = []
    for path, change in _job_changes(paths, config, replacement, prompts, old_jobs, changed):
        changes[path] = change
        targets.append(str(path))
    project_path = paths.project(project.workspace, key) / "PROJECT.md"
    changes[project_path] = _change(
        paths, project_path, frontmatter.render(entry, project_document.body).encode()
    )
    return (
        list(changes.values()),
        {
            "project": key,
            "workspace": project.workspace,
            "stages": names,
            "jobs": targets,
            "enabled": False,
        },
        old_jobs,
    )


def _script_changes(
    paths: Paths, directory: Path, entry: dict[str, Any], scripts: dict[str, str]
) -> dict[Path, Change]:
    """Executable preset scripts that a hook runs; never replace a different existing file."""
    changes = {}
    for name, text in scripts.items():
        if f"./{name}" not in dict(entry.get("hooks") or {}).values():
            continue  # the project's own hooks replaced the one that runs it
        script = directory / name
        if script.exists() and script.read_bytes() != text.encode():
            raise ValueError(f"preserving existing {script}; remove it or edit its hooks")
        changes[script] = _change(paths, script, text.encode(), 0o700)
    return changes


def _job_changes(
    paths: Paths,
    config: Config,
    project: ProjectConfig,
    prompts: dict[str, str],
    old_jobs: list[jobs.Job],
    changed: Config,
    *,
    allow_identical: bool = False,
) -> list[tuple[Path, Change]]:
    """One disabled job per stage a job serves: models for agent stages, none for the engine's."""
    workspace = config.workspaces.get(project.workspace)
    agent = workspace.agent if workspace and workspace.agent else config.defaults
    retired = {job.path for job in old_jobs}
    result = []
    for stage in project.stages:
        if stage.human:
            continue  # a person moves it; no job serves a human stage
        path = paths.workspace_jobs(project.workspace) / f"{project.key.lower()}-{stage.name}"
        path = path / "JOB.md"
        if path.exists() and path not in retired and not allow_identical:
            raise ValueError(
                f"preserving existing {path}; choose another job name or edit it directly"
            )
        fields: dict[str, Any] = {
            "name": f"{project.name}: {stage.name}",
            "project": project.key,
            "stage": stage.name,
            "workflow": 2,
            "enabled": False,
            "timeout": 3600 if stage.checks and not stage.integrate else 1800,
        }
        if not stage.integrate and stage.command is None:
            fields["agent"] = (
                _review_agent(config, agent)
                if stage.name == "review"
                else {"provider": agent.provider, "model": agent.model, "effort": agent.effort}
            )
        text = _job_text(path, fields, prompts[stage.name], changed)
        if allow_identical and path.exists() and path.read_bytes() != text:
            raise ValueError("job changed while resuming creation")
        result.append((path, _change(paths, path, text)))
    return result


def _record(paths: Paths, changes: list[Change], result: dict[str, Any]) -> tuple[Path, dict]:
    operation = uuid.uuid4().hex
    directory = paths.runtime_dir / "workflow-migrations" / operation
    directory.mkdir(parents=True, mode=0o700)
    entries = []
    for number, change in enumerate(changes):
        name = str(number)
        maintenance.write_bytes(directory / f"{name}.after", change.after)
        if change.before is not None:
            maintenance.write_bytes(directory / f"{name}.before", change.before)
        entries.append(
            {
                "path": str(change.path.relative_to(paths.home)),
                "snapshot": name,
                "mode": change.mode,
                "before": _digest(change.before),
                "after": _digest(change.after),
            }
        )
    manifest = {
        "operation_id": operation,
        "kind": "workflow-init",
        "status": "prepared",
        "result": result,
        "files": entries,
    }
    maintenance.write_json(directory / "manifest.json", manifest)
    return directory, manifest


def _resume(paths: Paths, key: str) -> tuple[Path, dict] | None:
    if not maintenance.paused(paths):
        return None
    gate = maintenance.read_json(paths.maintenance)
    if gate.get("kind") != "workflow-init" or gate.get("project") != key:
        raise ValueError("another maintenance operation is in progress")
    operation = gate.get("operation_id", "")
    if (
        not isinstance(operation, str)
        or len(operation) != 32
        or not all(c in "0123456789abcdef" for c in operation)
    ):
        raise ValueError("invalid workflow migration operation")
    directory = paths.runtime_dir / "workflow-migrations" / operation
    manifest = maintenance.read_json(directory / "manifest.json")
    if (
        manifest.get("operation_id") != operation
        or manifest.get("result", {}).get("project") != key
    ):
        raise ValueError("workflow migration manifest does not match its admission gate")
    return directory, manifest


def _apply(paths: Paths, directory: Path, manifest: dict) -> dict[str, Any]:
    result = manifest["result"]
    _idle(paths, result["project"])
    # Refuse to overwrite edits made while an interrupted migration was being inspected.
    for entry in manifest["files"]:
        path = _safe_path(paths, entry["path"])
        current = path.read_bytes() if path.exists() else None
        desired = (directory / f"{entry['snapshot']}.after").read_bytes()
        if _digest(desired) != entry["after"]:
            raise ValueError("workflow migration snapshot checksum mismatch")
        if _digest(current) not in (entry["before"], entry["after"]):
            raise ValueError(
                f"{path} changed since migration began; "
                "restore its recorded snapshot before retrying"
            )
    manifest["status"] = "applying"
    maintenance.write_json(directory / "manifest.json", manifest)
    for entry in manifest["files"]:
        path = _safe_path(paths, entry["path"])
        desired = (directory / f"{entry['snapshot']}.after").read_bytes()
        if not path.exists() or _digest(path.read_bytes()) != entry["after"]:
            maintenance.write_bytes(path, desired, entry.get("mode", 0o600))
    manifest["status"] = "complete"
    maintenance.write_json(directory / "manifest.json", manifest)
    paths.maintenance.unlink()
    maintenance.sync_directory(paths.maintenance.parent)
    return result | {
        "backup": str(directory),
        "resumed": manifest.pop("resumed", False),
    }


def initialize(
    paths: Paths,
    key: str,
    stages: list[str | dict],
    prompts: dict[str, str],
    *,
    hooks: dict[str, str] | None = None,
    scripts: dict[str, str] | None = None,
    development: bool,
    migrate: bool,
    base: str | None,
    worktree_root: str | None,
    workspace: str | None = None,
) -> dict[str, Any]:
    """Install one prevalidated plan; an interrupted plan resumes behind its admission gate."""
    workflows._operator()
    selected = resolve_workspace(paths, workspace)
    with maintenance.lock(paths), config_lock(paths), contextlib.ExitStack() as held:
        db.initialize(paths)
        pending = _resume(paths, key)
        if pending is not None:
            directory, manifest = pending
            if manifest["result"]["workspace"] != selected:
                raise ValueError("pending workflow belongs to another workspace")
            manifest["resumed"] = True
            return _apply(paths, directory, manifest)
        config = load_config(paths)
        if key not in config.projects:
            raise ValueError(f"unknown project {key}; create it with enso project add first")
        if config.projects[key].workspace != selected:
            raise ValueError(
                f"project {key} belongs to workspace {config.projects[key].workspace}; "
                "select it with --workspace"
            )
        changes, result, old_jobs = _plan(
            paths,
            config,
            key,
            stages,
            prompts,
            hooks=hooks or {},
            scripts=scripts or {},
            development=development,
            migrate=migrate,
            base=base,
            worktree_root=worktree_root,
        )
        for job in sorted(old_jobs, key=lambda job: job.ref):
            locks_held = acquire_all_locks(paths, job.ref)
            if locks_held is None:
                raise ValueError(f"stop running project job {job.ref} before migration")
            for lock in locks_held:
                held.callback(lock.close)
        for task in _idle(paths, key):
            held.enter_context(worktrees.execution_context(paths, task.ref))
        try:
            event_lock = locks.acquire(paths.lock("workflow-events"))
        except BlockingIOError:
            raise ValueError(
                "lifecycle delivery is active; retry migration after it finishes"
            ) from None
        held.callback(os.close, event_lock)
        directory, manifest = _record(paths, changes, result)
        maintenance.write_json(
            paths.maintenance,
            {"kind": "workflow-init", "project": key, "operation_id": manifest["operation_id"]},
        )
        try:
            return _apply(paths, directory, manifest)
        except (OSError, ValueError, tasks.TaskError, maintenance.UpdateError) as exc:
            raise ValueError(
                f"workflow migration paused safely: {exc}; rerun enso workflow init {key} "
                f"to resume the recorded operation. Backups: {directory}"
            ) from exc


def enable(paths: Paths, key: str, workspace: str | None) -> dict[str, Any]:
    """Explicit activation of a validated new definition; legacy tasks/jobs stay inert."""
    workflows._operator()
    with config_lock(paths):
        config = load_config(paths)
        selected = resolve_workspace(paths, workspace)
        project = tasks._project(config, key, selected)
        if project.workflow != 2:
            raise ValueError("author a workflow: 2 definition before enabling it")
        _idle(paths, key)
        all_jobs, faults = jobs.load_jobs(paths, config)
        for job in all_jobs:
            if job.project == key and job.workflow == 2 and job.ref in faults:
                raise ValueError("; ".join(faults[job.ref]))
        path = paths.project(selected, key) / "PROJECT.md"
        document = frontmatter.read(path)
        maintenance.write_bytes(
            path, frontmatter.render({**document.fields, "enabled": True}, document.body).encode()
        )
        return {"project": key, "workspace": selected, "enabled": True}
