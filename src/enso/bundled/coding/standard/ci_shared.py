#!/usr/bin/env python3
"""One repair for a CI failure that several pull requests share.

    ci_shared.py                  the maintenance pass (lore-bridge.sh maintain)
    ci_shared.py verdict REF SHA  merge-pr.sh: what to do about failed CI on REF's head
    ci_shared.py linked REF       exit 0 while REF waits for a shared repair (rules-review.sh)

When CI breaks for a reason no feature caused (a runner limit, a flaky shared test), every
open pull request fails the same way, and each task would patch CI itself and ask the
operator to approve the same edit. Instead:

- The failure on each task's published head is read down to its first failing job, command
  and error (`ci_failure.py`). Only that evidence is compared: a red aggregate check or a
  bare exit code never links two tasks.
- The same evidence on two tasks' pull requests is one incident. One task owns the repair:
  a "CI repair: …" task, created once (enso refuses a second with the same `ci:` ref).
- A task whose only failures belong to an open incident is parked (blocked) until the repair
  is done, then resumed with instructions to take the fix from the base branch. A task that also
  fails for a reason of its own keeps working and is told which failure is its own.
- While a task waits, its own copy of the CI edit is not sent to the operator for approval.

WORKFLOW_SHARED_CI: on, shadow (default: log what it would do, change nothing) or off.
State: state/ci-shared.json (checked heads, incidents).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ci_failure  # type: ignore[import-not-found]  # Deployed sibling.

HERE = Path(__file__).resolve().parent
STATE = HERE / "state" / "ci-shared.json"
WAIT = "Waiting for the shared CI repair"
REPAIR = "CI repair: "
# Stages a task can be parked from: those that wait on the published head's CI. Not signoff
# (a person's). Before them (build, review, publish) only a task sent back for that CI run:
# one returned for other work still has it to do.
PARKABLE = ("qa", "route", "merge")
RETURNED = ("build", "review", "publish")
KEEP_DAYS = 14


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def mode() -> str:
    value = env("WORKFLOW_SHARED_CI", "shadow")
    return value if value in ("on", "shadow", "off") else "shadow"


def enso(*args: str) -> tuple[int, str]:
    """Run enso as the operator's standing policy, not as the calling run."""
    clean = {k: v for k, v in os.environ.items() if k != "ENSO_RUN_ID"}
    done = subprocess.run(
        [env("ENSO_BIN", "enso"), *args, "--workspace", env("ENSO_WORKSPACE")],
        capture_output=True,
        text=True,
        env=clean,
        timeout=120,
    )
    return done.returncode, done.stdout if done.returncode == 0 else done.stdout + done.stderr


def enso_json(*args: str) -> Any:
    code, out = enso(*args, "--json")
    try:
        return json.loads(out) if code == 0 else None
    except ValueError:
        return None


def log(text: str) -> None:
    print(text, file=sys.stderr)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load() -> dict:
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        state = {}
    state.setdefault("heads", {})
    state.setdefault("incidents", {})
    return state


def save(state: dict) -> None:
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=KEEP_DAYS)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    state["heads"] = {
        sha: seen for sha, seen in state["heads"].items() if seen.get("checked", "") >= cutoff
    }
    state["incidents"] = {
        key: inc
        for key, inc in state["incidents"].items()
        if inc["status"] == "open" or inc.get("closed", "") >= cutoff
    }
    STATE.parent.mkdir(exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE)


def published(ref: str) -> dict:
    """publish-pr.sh's record for a task: pr, head, branch."""
    try:
        return json.loads((HERE / "state" / f"{ref}.json").read_text())
    except (OSError, ValueError):
        return {}


def failures_of(state: dict, sha: str) -> list[dict] | None:
    """The failures on a head whose checks finished (cached), else None."""
    if sha in state["heads"]:
        return state["heads"][sha]["failures"]
    try:
        found = ci_failure.scan(env("WORKFLOW_REPO"), sha)
    except (subprocess.SubprocessError, ValueError, OSError) as error:
        log(f"ci-shared: could not read CI for {sha[:8]}: {error}")
        return None
    if found is None:
        return None
    state["heads"][sha] = {"checked": now(), "at": found["at"], "failures": found["failures"]}
    return found["failures"]


def split(
    state: dict, failures: list[dict]
) -> tuple[list[dict], list[tuple[dict, dict]], list[tuple[dict, dict]]]:
    """(own, waiting, fixed): failures that are the task's, in an open incident, in a fixed one."""
    own, waiting, fixed = [], [], []
    specific = [f for f in failures if f["key"]]
    for failure in (
        specific or failures
    ):  # jobs with no cause of their own only repeat the specific ones
        incident = state["incidents"].get(failure["key"]) if failure["key"] else None
        if incident and incident["status"] == "open":
            waiting.append((failure, incident))
        elif incident and incident["status"] == "fixed":
            fixed.append((failure, incident))
        else:
            own.append(failure)
    return own, waiting, fixed


def wait_message(incident: dict) -> str:
    base = env("WORKFLOW_BASE")
    return (
        f"{WAIT} {incident['repair']}: {incident['text']}. "
        f"Other pull requests fail the same way, so one "
        f"task repairs it. Nothing to fix in this branch for "
        f"it. When this task resumes: merge origin/{base}, "
        "remove any copy of that fix this branch added (keep "
        "the feature's own changes), and hand off again."
    )


def verdict(ref: str, sha: str) -> dict:
    """What merge-pr.sh should do about failed CI on REF at SHA."""
    state = load()
    failures = failures_of(state, sha) or []
    own, waiting, fixed = split(state, failures)
    base = env("WORKFLOW_BASE")
    if mode() == "on" and waiting and not own and not fixed:
        incident = waiting[0][1]
        incident["waiting"][ref] = {"head": sha, "since": now()}
        save(state)
        return {"outcome": "block", "message": wait_message(incident)}
    parts = (
        [f"CI failed on {sha[:8]}: " + "; ".join(f["text"] for f in own or failures) + "."]
        if own or not (waiting or fixed)
        else [f"CI failed on {sha[:8]}."]
    )
    for failure, incident in fixed:
        parts.append(
            f"Already fixed on {base} by {incident['repair']}: {failure['text']}. "
            f"Merge origin/{base}; do not patch it here."
        )
    if mode() == "on":
        for failure, incident in waiting:
            parts.append(
                f"Being repaired in {incident['repair']}: {failure['text']}. "
                f"Leave CI alone for that one."
            )
    parts.append(
        "Fix it in Build: read the first failing job and its "
        "command, not the exit code or an aggregate check."
    )
    save(state)
    return {"outcome": "return", "message": " ".join(parts)}


def repair_body(incident: dict, tasks: dict[str, dict]) -> str:
    base, repo = env("WORKFLOW_BASE"), env("WORKFLOW_REPO")
    lines = [
        f"CI fails the same way on {len(tasks)} pull requests "
        f"against {base}, so no single feature caused it.",
        "",
        f"Evidence: {incident['text']}",
        "",
        "Pull requests showing it:",
        *[f"- {ref}: {item['pr']} at {item['head'][:8]}" for ref, item in sorted(tasks.items())],
        "",
        "## Do",
        f"- Find the cause from the failing job's log (`gh run view "
        f"--log-failed`, `python3 ci_failure.py {repo} <sha>`).",
        f"- Make the smallest change that fixes it for every pull request, "
        f"on its own branch from {base}. No feature work.",
        "- If one of the branches above already carries a fix "
        "for exactly this, check its diff and reuse it.",
        "- This usually edits CI or check configuration, so expect "
        "the protected-file review: say plainly what "
        "changes and why it loosens nothing.",
        "- Done when the failing job passes on this task's pull request.",
        "",
        "The tasks above wait for this one and take the fix from the base branch when it merges.",
    ]
    return "\n".join(lines)


def ensure_repair(incident: dict, tasks: dict[str, dict], open_tasks: list[dict]) -> str:
    """The task that owns the repair: an existing one, or a new one."""
    title = REPAIR + incident["text"]
    for task in open_tasks:
        if task.get("title") == title:
            return task["ref"]
    code, out = enso(
        "task",
        "add",
        title,
        "--project",
        env("ENSO_PROJECT"),
        "--priority",
        "10",
        "--unique-ref",
        f"ci:{incident['key']}",
        "--body",
        repair_body(incident, tasks),
        "--json",
    )
    try:
        return json.loads(out)["ref"] if code == 0 else ""
    except (ValueError, KeyError, TypeError):
        return ""


def maintain() -> int:
    how = mode()
    if how == "off":
        return 0
    live = how == "on"
    state = load()
    open_tasks = enso_json("task", "list", "--project", env("ENSO_PROJECT")) or []
    by_ref = {task["ref"]: task for task in open_tasks}

    failing = failing_heads(state, open_tasks)
    open_incidents(state, failing, open_tasks, live)
    if live:
        park(state, failing, by_ref)
        release(state, by_ref)
    save(state)
    return 0


def failing_heads(state: dict, open_tasks: list[dict]) -> dict[str, dict]:
    # 1. What fails on each task's published head.
    failing: dict[str, dict] = {}
    for task in open_tasks:
        if task.get("title", "").startswith(REPAIR) or task.get("stage") in ("backlog", "pm"):
            continue
        record = published(task["ref"])
        if not record.get("head") or not record.get("pr"):
            continue
        failures = failures_of(state, record["head"])
        if failures:
            failing[task["ref"]] = {
                **record,
                "failures": failures,
                "at": state["heads"][record["head"]]["at"],
            }

    return failing


def open_incidents(state: dict, failing: dict, open_tasks: list[dict], live: bool) -> None:
    # 2. The same evidence on two pull requests opens an incident with one repair.
    keys: dict[str, dict[str, dict]] = {}
    for ref, item in failing.items():
        for failure in item["failures"]:
            if failure["key"]:
                keys.setdefault(failure["key"], {})[ref] = {**item, "failure": failure}
    for key, tasks in keys.items():
        known = state["incidents"].get(key)
        if known and known["status"] == "open":
            continue
        if known:  # fixed before: only heads checked after the fix can reopen it
            tasks = {
                ref: item for ref, item in tasks.items() if item["at"] > known.get("closed", "")
            }
        if len({item["pr"] for item in tasks.values()}) < 2:
            continue
        text = next(iter(tasks.values()))["failure"]["text"]
        incident = {
            "key": key,
            "text": text,
            "status": "open",
            "opened": now(),
            "repair": "",
            "waiting": {},
        }
        if not live:
            said = state.setdefault("shadow", {})
            if said.get(key) == sorted(tasks):
                continue  # said once for this set of tasks
            said[key] = sorted(tasks)
            log(
                f"ci-shared (shadow): {len(tasks)} tasks share "
                f'"{text}" ({", ".join(sorted(tasks))}); '
                "would create one CI repair task and park those with no other failure"
            )
            continue
        incident["repair"] = ensure_repair(incident, tasks, open_tasks)
        if not incident["repair"]:
            log(f'ci-shared: could not create the repair task for "{text}"; retrying next run')
            continue
        state["incidents"][key] = incident
        log(
            f'{incident["repair"]}: owns the CI repair for "{text}", '
            f"shared by {', '.join(sorted(tasks))}"
        )


def park(state: dict, failing: dict, by_ref: dict) -> None:
    # 3. Park tasks that only wait for an open incident; tell the others which failure is theirs.
    for ref, item in failing.items():
        task = by_ref[ref]
        own, waiting, _fixed = split(state, item["failures"])
        if not waiting:
            continue
        incident = waiting[0][1]
        if ref == incident["repair"]:
            continue
        handoff = (
            str(((enso_json("task", "show", ref) or {}).get("handoff") or {}).get("message", ""))
            if task["stage"] == "blocked" or task["stage"] in RETURNED
            else ""
        )
        if task["stage"] == "blocked":
            # Already stopped, e.g. on its own copy of the CI edit: hold it for the repair too.
            if handoff.startswith(("Changed tests or check files need approval", WAIT)):
                incident["waiting"].setdefault(ref, {"head": item["head"], "since": now()})
            continue
        for_this_ci = task["stage"] in RETURNED and handoff.startswith(
            f"CI failed on {item['head'][:8]}"
        )
        if task.get("claim_run_id") or not (task["stage"] in PARKABLE or for_this_ci):
            continue
        if own:
            note = (
                f'CI on {item["head"][:8]}: "{waiting[0][0]["text"]}" '
                f"is shared with other pull requests and is "
                f"being repaired in {incident['repair']}; leave "
                f"CI alone for it. Still this task's own: "
                + "; ".join(f["text"] for f in own)
                + "."
            )
            marks = incident.setdefault("noted", {})
            if marks.get(ref) != item["head"] and enso("task", "note", ref, note)[0] == 0:
                marks[ref] = item["head"]
                log(f"{ref}: told which CI failure is its own")
            continue
        if enso("task", "block", ref, "--message", wait_message(incident))[0] == 0:
            incident["waiting"][ref] = {"head": item["head"], "since": now()}
            log(f"{ref}: parked for the shared CI repair {incident['repair']}")


def release(state: dict, by_ref: dict) -> None:
    # 4. A finished repair releases its waiting tasks.
    for incident in state["incidents"].values():
        if incident["status"] != "open":
            continue
        repair = enso_json("task", "show", incident["repair"]) or {}
        if repair.get("stage") not in ("done", "cancelled"):
            continue
        fixed = repair["stage"] == "done"
        base = env("WORKFLOW_BASE")
        message = (
            f"Resumed automatically: the shared CI failure "
            f"({incident['text']}) is fixed on {base} by "
            f"{incident['repair']}. Merge origin/{base} into this "
            f"branch, remove any copy of that fix this branch "
            "added (keep the feature's own changes and fixes), and hand off again."
            if fixed
            else f"Resumed automatically: the shared CI repair "
            f"{incident['repair']} was cancelled, so "
            f'"{incident["text"]}" is not fixed on {base}. Treat '
            f"it as this task's failure and say what you find."
        )
        left = {}
        for ref, item in incident["waiting"].items():
            task = by_ref.get(ref)
            if not task or task["stage"] != "blocked":
                continue  # moved on by itself or by a person
            # Back to the stage it was parked from (enso allows no other). From merge, the
            # stage sees the old head's failure, names the fix and returns the task to Build.
            if enso("task", "resume", ref, "--message", message)[0] == 0:
                log(
                    f"{ref}: resumed (shared CI repair {incident['repair']} "
                    f"{'done' if fixed else 'cancelled'})"
                )
            else:
                left[ref] = item  # e.g. its block hooks are still pending: next run
        incident["waiting"] = left
        if not left:
            incident["status"] = "fixed" if fixed else "cancelled"
            incident["closed"] = now()
            if not fixed:
                log(
                    f"The CI repair {incident['repair']} was cancelled; "
                    f'"{incident["text"]}" is still failing.'
                )


def linked(ref: str) -> bool:
    return mode() == "on" and any(
        inc["status"] == "open" and ref in inc["waiting"] for inc in load()["incidents"].values()
    )


def main() -> int:
    args = sys.argv[1:]
    if not args:
        return maintain()
    if args[0] == "verdict" and len(args) == 3:
        print(json.dumps(verdict(args[1], args[2])))
        return 0
    if args[0] == "linked" and len(args) == 2:
        return 0 if linked(args[1]) else 1
    print(__doc__.split("\n\n")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
