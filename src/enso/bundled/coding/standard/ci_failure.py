#!/usr/bin/env python3
"""What failed in CI on a commit: the first failing job, its command and the error.

    ci_failure.py REPO SHA          one line per failing check, most telling first

A red check name or an exit code says little: `verify` fails whenever any job it waits
for fails, and exit 134 is every abort. So each failing GitHub Actions job is read down to
its failing step and the first line of real evidence in that step's log, for example

    Code checks → @example/web:type-check → JavaScript heap out of memory

A failure with such evidence is *specific* and has a `key`, the same on every pull request
that fails the same way; `ci_shared.py` compares keys across pull requests. A job with no
evidence of its own (an aggregate that only reports other jobs, a bare exit code, a check
from another service) is listed but never compared.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys

OK = ("success", "neutral", "skipped")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ")
# An exit code or "command exited" names no cause.
BARE = re.compile(
    r"exit(ed)? (code )?\(?\d+\)?\.?$|Command failed with exit code|run failed: command", re.I
)
# Evidence, strongest first; the earliest line of the strongest kind found wins.
EVIDENCE = (
    re.compile(
        r"heap out of memory|ENOSPC|No space left on device|ENOMEM|Killed$|"
        r"ETIMEDOUT|ECONNRESET|EAI_AGAIN|API rate limit exceeded",
        re.I,
    ),
    re.compile(r"^\s*FAIL\s+\S"),
    re.compile(r"^\s*(✗|\u00d7)\s+\S|error TS\d+|^\S+:\d+:\d+ +error ", re.I),
    re.compile(r"^##\[error\]|AssertionError|^\w*Error: "),
)
KNOWN = (
    ("heap out of memory", "JavaScript heap out of memory"),
    ("no space left on device", "No space left on device"),
)


def gh(*args: str) -> str:
    return subprocess.run(
        ["gh", *args], check=True, capture_output=True, text=True, timeout=120
    ).stdout


def job_log(repo: str, job: int) -> str:
    """A job's log. Newer gh refuses output with colour codes unless told to allow it."""
    path = f"repos/{repo}/actions/jobs/{job}/logs"
    try:
        return gh("api", "--allow-escape-sequences", path)
    except subprocess.CalledProcessError:
        return gh("api", path)  # an older gh does not know the flag


def clean(line: str) -> str:
    return STAMP.sub("", ANSI.sub("", line)).rstrip()


def step_lines(log: str, step: str) -> list[str]:
    """The log lines of the failing step: from its `##[group]Run …` to the next step's."""
    lines = [clean(line) for line in log.splitlines()]
    first = step.removeprefix("Run ").splitlines()[0].strip() if step else ""
    start = next(
        (
            i
            for i, line in enumerate(lines)
            if first and line.startswith("##[group]Run ") and first in line
        ),
        None,
    )
    if start is None:
        return lines
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("##[group]Run ")),
        len(lines),
    )
    return lines[start:end]


def evidence(lines: list[str]) -> tuple[str, str]:
    """(error, unit): the first telling line and the package task or test file it belongs to."""
    error = ""
    for pattern in EVIDENCE:
        error = next((line for line in lines if pattern.search(line) and not BARE.search(line)), "")
        if error:
            break
    if not error:
        return "", ""
    error = error.removeprefix("##[error]").strip()
    low = error.lower()
    for needle, plain in KNOWN:
        if needle in low:
            error = plain
    unit = ""
    for line in lines:  # Turbo's summary names the package task that failed
        if found := re.match(r"\s*Failed:\s+(\S+)#(\S+)", line):
            unit = f"{found[1]}:{found[2]}"
            break
    if not unit and (found := re.match(r"\s*FAIL\s+(\S+)", error)):
        unit = found[1]
    return " ".join(error.split())[:200], unit


def key_of(job: str, command: str, unit: str, error: str) -> str:
    stable = re.sub(r"\d+", "N", error.lower())
    return hashlib.sha1("\n".join((job, command, unit, stable)).encode()).hexdigest()[:12]


def scan(repo: str, sha: str) -> dict | None:
    """{"at", "failures": [...]} for a commit whose checks have all finished, else None.

    Each failure: job, command, unit, error, key (empty unless specific), text.
    """
    runs = json.loads(
        gh(
            "api",
            f"repos/{repo}/commits/{sha}/check-runs?per_page=100",
            "--jq",
            "[.check_runs[] | {id, name, status, conclusion, completed_at, app: .app.slug}]",
        )
    )
    statuses = json.loads(
        gh(
            "api",
            f"repos/{repo}/commits/{sha}/status",
            "--jq",
            "[.statuses[] | {context, state, updated_at}]",
        )
    )
    if (
        not runs
        or any(r["status"] != "completed" for r in runs)
        or any(s["state"] == "pending" for s in statuses)
    ):
        return None
    failures = []
    for run in sorted(runs, key=lambda r: r.get("completed_at") or ""):
        if run["conclusion"] in OK:
            continue
        item = {"job": run["name"], "command": "", "unit": "", "error": "", "key": ""}
        if run.get("app") == "github-actions":
            try:
                job = json.loads(gh("api", f"repos/{repo}/actions/jobs/{run['id']}"))
                step = next(
                    (s["name"] for s in job.get("steps") or [] if s.get("conclusion") == "failure"),
                    "",
                )
                item["command"] = step.removeprefix("Run ").splitlines()[0][:80] if step else ""
                item["error"], item["unit"] = evidence(step_lines(job_log(repo, run["id"]), step))
            except (subprocess.SubprocessError, ValueError, OSError):
                pass  # logs expire; the job name still stands
        if item["error"]:
            item["key"] = key_of(item["job"], item["command"], item["unit"], item["error"])
        item["text"] = " → ".join(
            part
            for part in (
                item["job"],
                item["unit"] or item["command"],
                item["error"] or "no cause in its own log",
            )
            if part
        )
        failures.append(item)
    failures += [
        {
            "job": s["context"],
            "command": "",
            "unit": "",
            "error": "",
            "key": "",
            "text": f"{s['context']} → no log to read",
        }
        for s in statuses
        if s["state"] in ("failure", "error")
    ]
    # Specific failures first: they are the cause; the rest usually only repeat them.
    failures.sort(key=lambda f: not f["key"])
    at = max(
        [r.get("completed_at") or "" for r in runs] + [s.get("updated_at") or "" for s in statuses]
    )
    return {"at": at, "failures": failures}


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    found = scan(sys.argv[1], sys.argv[2])
    if found is None:
        print("checks are still running")
        return 0
    for failure in found["failures"]:
        print(failure["text"] + (f"  [{failure['key']}]" if failure["key"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
