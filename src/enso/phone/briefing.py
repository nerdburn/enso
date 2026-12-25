"""A workspace's task board as short spoken text, for a call's opening and its status tool.

Everything here reads the database and the config; no model runs, so a call never waits
on one for the state of the work.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .. import tasks
from ..config import Config, PhoneCaller
from ..formatting import preview
from ..tasks import Task

LISTED = 5  # tasks named per group; a caller hears the rest as a count
TITLE_WIDTH = 70
RECENT = timedelta(hours=24)
MESSAGE_WIDTH = 240
SUMMARY_LIMIT = 3000  # characters of the summary command's output a briefing carries
SUMMARY_TIMEOUT = 120.0

log = logging.getLogger(__name__)


def run_summary(config: Config) -> str | None:
    """The configured summary command's output, or ``None`` when it failed.

    The command runs from the Enso home with the service's environment. A failure is
    logged and returns ``None`` so the caller keeps the last summary it had.
    """
    command = config.phone.summary
    if not command:
        return ""
    try:
        done = subprocess.run(
            command,
            cwd=config.paths.home,
            capture_output=True,
            text=True,
            timeout=SUMMARY_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("phone summary command failed: %s", exc)
        return None
    if done.returncode != 0:
        log.warning(
            "phone summary command exited %s: %s", done.returncode, preview(done.stderr, 300)
        )
        return None
    text = done.stdout.strip()
    if len(text) > SUMMARY_LIMIT:
        text = text[:SUMMARY_LIMIT].rsplit("\n", 1)[0].rstrip() + "\n…"
    return text


def with_summary(summary: str, status: str) -> str:
    return f"{summary}\n\nTask board: {status}" if summary else status


@dataclass(frozen=True)
class Board:
    """One workspace's unfinished tasks by who they wait on, plus what finished recently."""

    person: tuple[Task, ...]  # flagged for attention, blocked, or in a human stage
    running: tuple[Task, ...]  # held by a run
    queued: tuple[Task, ...]
    finished: tuple[Task, ...]


def workspace_of(config: Config, caller: PhoneCaller) -> str | None:
    """Where a caller's requests run: ``phone.workspace``, else their chat identity's.

    The identity must still be bound either way; it is what admits the caller.
    """
    bound = config.bindings.get(caller.identity)
    return (config.phone.workspace or bound) if bound else None


def board(config: Config, workspace: str) -> Board:
    person: list[Task] = []
    running: list[Task] = []
    queued: list[Task] = []
    for task in tasks.list_tasks(config.paths, workspace=workspace):
        project = config.projects.get(task.project)
        stage = next((s for s in project.stages if s.name == task.stage), None) if project else None
        if task.attention or task.stage == "blocked" or (stage is not None and stage.human):
            person.append(task)
        elif task.claim_run_id:
            running.append(task)
        else:
            queued.append(task)
    since = datetime.now(UTC) - RECENT
    cutoff = since.isoformat(timespec="microseconds")
    finished = tuple(
        task
        for task in tasks.finished_tasks(
            config.paths, since=since, limit=LISTED, stage="done", workspace=workspace
        ).rows
        if task.entered_stage_at >= cutoff
    )
    return Board(tuple(person), tuple(running), tuple(queued), finished)


def _named(task: Task) -> str:
    return f"{task.ref} {preview(task.title, TITLE_WIDTH)} ({task.stage})"


def _group(label: str, found: tuple[Task, ...]) -> list[str]:
    if not found:
        return []
    lines = [f"{label}: {len(found)}"]
    lines += [f"- {_named(task)}" for task in found[:LISTED]]
    if len(found) > LISTED:
        lines.append(f"- and {len(found) - LISTED} more")
    return lines


def status_text(workspace: str, found: Board) -> str:
    """The board as plain lines, most urgent group first."""
    lines = [
        *_group("Waiting on a person", found.person),
        *_group("In progress", found.running),
        *_group("Queued", found.queued),
        *_group("Finished in the last day", found.finished),
    ]
    if not lines:
        return f"Workspace {workspace} has no open tasks and nothing finished in the last day."
    return "\n".join([f"Workspace {workspace}.", *lines])


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def first_message(name: str, found: Board, summary: str = "") -> str:
    """The line the voice agent opens with, so the caller hears the state before asking."""
    parts = []
    if found.person:
        parts.append(f"{_count(len(found.person), 'task is', 'tasks are')} waiting on a person")
    if found.running:
        parts.append(f"{_count(len(found.running), 'is', 'are')} in progress")
    if found.finished:
        parts.append(f"{len(found.finished)} finished in the last day")
    if parts:
        state = ", ".join(parts)
    elif summary:
        state = "I have the latest project summary"
    else:
        state = "Nothing is waiting on you"
    return preview(f"Hi {name}. {state}. What do you need?", MESSAGE_WIDTH)


def task_text(config: Config, workspace: str, ref: str) -> str:
    """One task for the ``ticket`` tool; ``TaskError`` when it is not in this workspace."""
    task = tasks.get(config.paths, tasks.parse_ref(ref), workspace=workspace)
    lines = [f"{task.ref}: {task.title}", f"Stage: {task.stage}"]
    if task.claim_run_id:
        lines.append("An agent run is working on it now.")
    if task.attention:
        lines.append("It is flagged for a person.")
    for event in tasks.events(config.paths, task.ref, limit=3):
        if event.message:
            lines.append(f"{event.kind} by {event.actor}: {preview(event.message, 300)}")
    return "\n".join(lines)


def callers(config: Config, summary: str = "") -> dict[str, dict[str, str]]:
    """What the broker serves at the start of a call, for every caller with a workspace."""
    boards: dict[str, Board] = {}
    payload: dict[str, dict[str, str]] = {}
    for number, caller in config.phone.callers.items():
        workspace = workspace_of(config, caller)
        if workspace is None:
            continue
        if workspace not in boards:
            boards[workspace] = board(config, workspace)
        payload[number] = {
            "name": caller.name,
            "briefing": with_summary(summary, status_text(workspace, boards[workspace])),
            "first_message": first_message(caller.name, boards[workspace], summary),
        }
    return payload
