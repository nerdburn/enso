#!/usr/bin/env python3
"""One Vercel sandbox access check per Enso home and worker pool.

A gate runs before Enso claims a task. A closed gate returns no_work. Maintenance
checks recovery independently, even when there are no runnable tasks. Never pass
worker diagnostics, credential values or command output through to notifications.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

PROBE_TIMEOUT = 40
CACHE = 60
BACKOFF = 240
AUTH = re.compile(
    r"vercel sandbox list failed \(\d+\):.{0,700}?(?:\b40[13]\b|not authorized|"
    r"not logged in|login required)",
    re.I | re.S,
)


def pool() -> str:
    keys = ("WORKER_SCOPE", "WORKER_PROJECT")
    settings = {}
    for line in (Path.home() / ".config/enso-agent/worker.env").read_text().splitlines():
        key, _, value = line.strip().removeprefix("export ").partition("=")
        if key.strip() in keys:
            settings[key.strip()] = value.strip().strip("'\"")
    names = [os.environ.get(k) or settings[k] for k in keys]
    if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", n) for n in names):
        raise ValueError("invalid worker pool")
    return "/".join(names)


def probe() -> str:
    try:
        r = subprocess.run(
            [str(Path.home() / ".local/bin/enso-worker"), "ls", "--probe"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=PROBE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    except OSError:
        return "unavailable"
    if r.returncode == 0:
        return "ok"
    return "authorization" if AUTH.search(r.stderr.decode(errors="replace")) else "unavailable"


def save(path: Path, state: dict) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        json.dump(state, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def evidence(home: Path, jobs: set[str]) -> dict[str, str]:
    """Only Enso's own worker startup error, scoped to the most recent handoff."""
    found = {}
    with closing(sqlite3.connect((home / "enso.db").as_uri() + "?mode=ro", uri=True)) as db:
        for ref, job, run, msg in db.execute("""
            SELECT t.ref, r.workspace||':'||r.job, r.id, e.message
            FROM _enso_tasks t JOIN _enso_task_events e ON e.task_id=t.id
            JOIN runs r ON r.id=e.run_id
            WHERE t.stage='blocked' AND t.claim_run_id IS NULL AND e.actor='enso'
              AND e.to_stage='blocked' AND e.id=(SELECT max(x.id) FROM _enso_task_events x
                  WHERE x.task_id=t.id AND x.kind='moved')
              AND e.message LIKE '%ended (error): enso-worker: vercel sandbox list failed%'
        """):
            if re.sub(r"-\d+$", "", job) in jobs and AUTH.search(msg):
                found[ref] = run
    return found


def update(state: dict, result: str, now: float) -> None:
    state.update(checked=now, result=result)
    if result == "ok":
        if "since" in state:
            state["last_incident"] = dict(
                since=state.pop("since"),
                recovered=now,
                reason=state["reason"],
                tasks=state.get("tasks", {}),
            )
        state.update(failures=0, notified=False)
        return
    if not state.get("failures"):
        state.update(since=now, reason=result, notified=False)
    state["failures"] = state.get("failures", 0) + 1
    if result == "authorization":
        state["reason"] = result


def notify(home: Path, state: dict) -> bool:
    target_file = home / "runtime/fleet-maintenance-dm"
    target = (
        target_file.read_text().strip()
        if target_file.exists()
        else json.loads((home / "config.json").read_text())["transports"]["slack"].get("notify", "")
    )
    if not re.fullmatch(r"D[A-Z0-9]+", target):
        print("Worker incident needs an operator DM destination", file=sys.stderr)
        return False
    action = (
        "Check the VM's Vercel login and team access."
        if state["reason"] == "authorization"
        else "Check Vercel availability and connectivity from the VM."
    )
    message = (
        f"Sandbox workers paused for {state['pool']}. Repeated sandbox listing checks failed "
        f"({state['reason']}). {action} Maintenance will recheck access and release the hold "
        "when listing succeeds. Existing retry limits still apply."
    )
    result = subprocess.run(
        [
            os.environ["ENSO_BIN"],
            "message",
            "send",
            "-",
            "--workspace",
            "default",
            "--to",
            "slack:" + target,
        ],
        input=message,
        text=True,
        capture_output=True,
        timeout=25,
    )
    return result.returncode == 0


def fresh(state: dict, now: float) -> bool:
    ttl = BACKOFF if state.get("failures", 0) >= 2 else CACHE
    return 0 <= now - state.get("checked", 0) < ttl


def cached_gate(path: Path) -> int | None:
    if path.exists():
        cached = json.loads(path.read_text())
        if fresh(cached, time.time()):
            return int(cached["result"] != "ok")
    return None


def main(command: str) -> int:
    mode = os.environ.get("WORKFLOW_WORKER_HEALTH", "shadow")
    if mode == "off" or (command == "gate" and mode == "shadow"):
        return 0
    if mode not in ("on", "shadow") or command not in ("gate", "maintain", "status"):
        raise ValueError("invalid worker health mode or command")
    home = Path(os.environ["ENSO_HOME"]).resolve()
    name = pool()
    root = home / "runtime/worker-health"
    root.mkdir(mode=0o700, exist_ok=True)
    key = hashlib.sha256((mode + ":" + name).encode()).hexdigest()[:20]
    path = root / (key + ".json")
    if command == "status":
        print(path.read_text() if path.exists() else "No checks yet")
        return 0
    if command == "gate":
        decision = cached_gate(path)
        if decision is not None:
            return decision
    with (root / (key + ".lock")).open("a") as lock:
        try:
            # Maintenance must see the completed check to own alerting and recovery.
            flags = fcntl.LOCK_EX if command == "maintain" else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(lock, flags)
        except BlockingIOError:
            # Ready jobs arrive together. Share this tick's probe without starting
            # another one or waiting for any operator DM to finish.
            # Cover the full shared probe deadline within the 55s job gate.
            for _ in range((PROBE_TIMEOUT + 3) * 4):
                time.sleep(0.25)
                decision = cached_gate(path)
                if decision is not None:
                    return decision
            return 1
        state: dict = (
            json.loads(path.read_text()) if path.exists() else {"pool": name, "mode": mode}
        )
        now = time.time()
        if command == "maintain":
            registered = {k: v for k, v in state.get("jobs", {}).items() if now - v < 900}
            for job in os.environ["WORKFLOW_HEALTH_JOBS"].split():
                registered[job] = now
            state["jobs"] = registered
            state["tasks"] = evidence(home, set(registered))
        if not fresh(state, now):
            update(state, probe(), time.time())
        save(path, state)
        if command == "maintain":
            print(
                f"Worker health ({mode}) {name} {state['result']}, "
                f"{state.get('failures', 0)} failures, {len(state['tasks'])} affected tasks",
                file=sys.stderr,
            )
            if (
                mode == "on"
                and state["failures"] >= 2
                and not state.get("notified")
                and notify(home, state)
            ):
                state["notified"] = True
                save(path, state)
        return int(mode == "on" and state["result"] != "ok")


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1]))
    except Exception as exc:
        print(f"Worker health unavailable ({type(exc).__name__})", file=sys.stderr)
        sys.exit(2)
