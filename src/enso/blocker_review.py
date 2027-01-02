"""Inspect coding blockers using project-owned evidence. Never execute a task's text."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from . import maintenance, recovery_probes, tasks
from .config import Paths, ProjectConfig
from .recovery_probes import Request

INTERVAL = 900
GITHUB = {"pr-dependency", "ci-pending"}
# Accept the older single-dependency request only when it explicitly asks to
# resume after this merge. Other prose, including multiple conditions, stays put.
_KEY = r"[A-Z][A-Z0-9]*-[1-9][0-9]*"
_LEGACY = re.compile(
    rf"Operator: [\w -]+ \((?P<own>{_KEY})\) needs (?P<key>{_KEY}) "
    r"\(PR #(?P<number>[1-9][0-9]*)\) merged into (?P<base>[\w./-]+) first"
    r"(?:, and #(?P=number) is still open with merge conflicts against (?P=base)"
    r" in [0-9]+ files since #[1-9][0-9]* landed)?\. "
    r"Please get #(?P=number) updated and merged, then resume this task"
    r"(?:; nothing has been built yet)?\."
)
_WAITING = re.compile(
    rf"Operator: [Ww]aiting for (?P<key>{_KEY}) \(PR #(?P<number>[1-9][0-9]*)\) "
    r"to merge into (?P<base>[\w./-]+?)\.?"
)
_EXPLICIT = re.compile(
    rf"Operator: \[merged-pr\] (?P<key>{_KEY}) #(?P<number>[1-9][0-9]*) into (?P<base>[\w./-]+)"
)
_CI = re.compile(
    r"CI still running on ([0-9a-f]{8}) after [0-9]+ minutes \(.+\)\. "
    r"Resume the task to wait again\."
)


def dependency(message: str) -> re.Match[str] | None:
    text = message.strip()
    return _EXPLICIT.fullmatch(text) or _LEGACY.fullmatch(text) or _WAITING.fullmatch(text)


def ci_timeout(event: tasks.TaskEvent) -> bool:
    return event.payload.get("block") == "decision" and bool(_CI.fullmatch(event.message))


@dataclass(frozen=True)
class Target:
    url: str
    base: str
    head: str = ""  # Only CI checks have a published candidate.


def target(
    con: sqlite3.Connection, paths: Paths, project: ProjectConfig, r: Request
) -> Target | None:
    repo = os.environ.get("WORKFLOW_REPO", "")
    base = project.base
    if (
        not base
        or os.environ.get("WORKFLOW_BASE", base) != base
        or not re.fullmatch(r"[a-zA-Z0-9_-][\w.-]*/[a-zA-Z0-9_-][\w.-]*", repo, re.ASCII)
    ):
        return None
    prefix = "https://github.com/" + repo + "/pull/"
    if r.kind == "ci-pending":
        state = paths.project(project.workspace, project.key) / "state" / (r.task.ref + ".json")
        try:
            saved = maintenance.read_json(state)
        except OSError, ValueError, maintenance.UpdateError:
            return None
        url, head = saved.get("pr"), saved.get("head")
        match = _CI.fullmatch(r.event.message)
        if (
            match
            and isinstance(url, str)
            and isinstance(head, str)
            and re.fullmatch(re.escape(prefix) + r"[1-9][0-9]*", url)
            and re.fullmatch(match[1] + r"[0-9a-f]{32}", head)
        ):
            return Target(url, base, head)
        return None
    match = dependency(r.event.message)
    if not match or match["base"] != base:
        return None
    own = match.groupdict().get("own")
    if own and not any(
        x["kind"] == "lore" and x["value"] == own for x in tasks._refs(con, r.task.id)
    ):
        return None
    # A completed task in this exact workflow must corroborate the ticket and PR.
    parents = con.execute(
        "SELECT t.id,t.stage FROM _enso_tasks t JOIN _enso_task_refs x ON x.task_id=t.id "
        "WHERE t.workspace=? AND t.project=? AND x.kind='lore' AND x.value=?",
        (project.workspace, project.key, match["key"]),
    ).fetchall()
    if len(parents) != 1 or parents[0]["stage"] != "done":
        return None
    urls = [
        x["value"]
        for x in tasks._refs(con, parents[0]["id"])
        if x["kind"] == "url" and "/pull/" in x["value"]
    ]
    url = prefix + match["number"]
    return Target(url, base) if urls == [url] else None


async def inspect(paths: Paths, item: Target) -> str:
    """An open dependency waits. A CI result only wakes the ordinary merge gate."""
    repo = os.environ["WORKFLOW_REPO"]

    async def gh(*args: str) -> Any:
        output = await recovery_probes._run(["gh", *args], paths.home, timeout=12)
        if "--paginate" in args:
            return [json.loads(line) for line in output.splitlines()]
        return json.loads(output)

    try:
        pr = await gh(
            "pr",
            "view",
            item.url,
            "--repo",
            repo,
            "--json",
            "url,state,baseRefName,mergeCommit,headRefOid,reviewDecision,labels,isDraft",
        )
        if (
            pr["url"] != item.url
            or pr["baseRefName"] != item.base
            or pr["reviewDecision"] == "CHANGES_REQUESTED"
            or any(
                x["name"].lower().replace(" ", "-")
                in {"hold", "paused", "needs-human", "no-agent", "do-not-merge"}
                for x in pr["labels"]
            )
        ):
            return "unverified"
        if item.head:
            if pr["headRefOid"] != item.head or pr["state"] not in {"OPEN", "MERGED"}:
                return "unverified"
            if pr["state"] == "MERGED":
                return "ready"
            pages = await gh(
                "api",
                "--paginate",
                f"repos/{repo}/commits/{item.head}/check-runs?per_page=100",
                "--jq",
                "{total_count, states: [.check_runs[].status]}",
            )
            states = [state for page in pages for state in page["states"]]
            if not states or any(page["total_count"] != len(states) for page in pages):
                return "unverified"
            if any(state != "completed" for state in states):
                return "waiting"
            # A failed result also needs the merge stage's CI diagnosis and repair route.
            status = await gh(
                "api", f"repos/{repo}/commits/{item.head}/status", "--jq", "{state, total_count}"
            )
            return "waiting" if status["total_count"] and status["state"] == "pending" else "ready"
        if pr["state"] == "OPEN":
            return "waiting"
        if pr["state"] != "MERGED":
            return "unverified"
        oid = pr["mergeCommit"]["oid"]
        if not re.fullmatch("[0-9a-f]{40}", oid):
            return "unverified"
        comparison = await gh(
            "api",
            f"repos/{repo}/compare/{oid}...{item.base}",
            "--jq",
            "{status, ancestor: .merge_base_commit.sha}",
        )
        if comparison["status"] in {"identical", "ahead"} and comparison["ancestor"] == oid:
            return "ready"
    except OSError, ValueError, TypeError, KeyError, AttributeError:
        pass
    return "unverified"


async def inspect_all(paths: Paths, targets: list[Target]) -> dict[Target, str]:
    # One read per distinct prerequisite. Bound the whole pass as well as each invocation.
    workers = asyncio.Semaphore(3)
    results: dict[Target, str] = {}

    async def check(item: Target) -> None:
        async with workers:
            results[item] = await inspect(paths, item)

    try:
        async with asyncio.timeout(60):
            await asyncio.gather(*(check(item) for item in dict.fromkeys(targets)))
    except TimeoutError:
        pass
    return results


def due(previous: dict[str, Any]) -> bool:
    stamp = previous.get("checked_at")
    return not isinstance(stamp, (int, float)) or not 0 <= time.time() - stamp < INTERVAL


def failure_cause(event: tasks.TaskEvent) -> str:
    """Group diagnostics by category, without forwarding a worker's message."""
    if event.message.startswith("Stage return limit exhausted"):
        return "return-limit"
    if event.message.startswith("Required check "):
        return "check-failed"
    return "stage-failure"


def summarize(rows: list[dict[str, Any]], previous: dict[str, Any]) -> dict[str, Any]:
    """Persist identifiers and dispositions only. Don't copy diagnostics or worker output."""
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    prior = {event: g for g in previous.get("groups", []) for event in g["events"]}
    for row in rows:
        event, kind, status = row["event"], row["kind"], row["status"]
        cause = row.get("cause", kind)
        old = prior.get(str(event), {})
        recurring = old and (old["kind"], old["status"], old["cause"]) == (kind, status, cause)
        rounds = old["rounds"] + 1 if recurring else 1
        group = groups.setdefault(
            (kind, status, cause),
            dict(
                kind=kind,
                cause=cause,
                status=status,
                events={},
                rounds=rounds,
                incident=old["incident"] if recurring else event,
            ),
        )
        group["events"][str(event)] = row["ref"]
        group["rounds"] = max(group["rounds"], rounds)
        if recurring:
            group["incident"] = old["incident"]
    return {"checked_at": time.time(), "groups": list(groups.values())}


def alerts(report: dict[str, Any], items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only unresolved, current incidents need one operator message."""
    current = {str(row["event"]): row for row in items if row["status"] != "held"}
    notices = []
    for group in report.get("groups", []):
        status = group["status"]
        if status != "escalated" and not (
            status in ("unverified", "needs-adapter", "waiting") and group["rounds"] >= 3
        ):
            continue
        refs = [
            ref
            for event, ref in group["events"].items()
            if event in current
            and current[event]["kind"] == group["kind"]
            and (
                current[event]["status"] == status
                or (group["kind"] == "failure" and current[event]["status"] == "blocked")
                or (status in ("unverified", "waiting") and current[event]["status"] == "review")
                or (group["cause"] == "worker-busy" and current[event]["status"] == "retry")
            )
        ]
        if refs:
            notices.append(
                dict(incident=group["incident"], status=status, cause=group["cause"], refs=refs)
            )
    return notices
