"""Fleet workflow receiver. Sent over stdin's companion command, stdlib only (Python 3.10+)."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any

MAX_SIZE = 2 * 1024 * 1024
Data = dict[str, Any]


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def fingerprint(value: Data) -> str:
    return digest(json.dumps(value, sort_keys=True).encode())


def scope(workspace: str, project: str) -> None:
    if not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]*", workspace) or not re.fullmatch(
        "[A-Z][A-Z0-9]{1,9}", project
    ):
        raise ValueError("invalid workspace or project")


def filename(name: str) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*\.(sh|py)", name):
        raise ValueError("expected a top-level workflow script")


def safe(path: Path) -> Path:
    if path.resolve() != path:
        raise ValueError("workflow path contains a symlink")
    return path


def read(path: Path, limit: int = MAX_SIZE) -> bytes | None:
    if not os.path.lexists(path):
        return None
    info = safe(path).stat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
        or info.st_size > limit
    ):
        raise ValueError("expected an owned regular workflow file within the size limit")
    return path.read_bytes()


def write(path: Path, body: bytes | None, mode: int = 0o600) -> None:
    safe(path)
    if body is None:
        path.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(body)
        out.flush()
        os.fchmod(out.fileno(), mode)
        os.fsync(out.fileno())
    os.replace(out.name, path)


def metadata(body: bytes, mode: int) -> Data:
    return {"sha256": digest(body), "mode": mode}


def inspect_files(folder: Path, names: set[str]) -> Data:
    files: Data = {}
    for name in sorted(names):
        filename(name)
        body = read(folder / name)
        files[name] = (
            None if body is None else metadata(body, stat.S_IMODE((folder / name).stat().st_mode))
        )
    return files


def changes(a: Data, b: Data) -> list[str]:
    return sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))


def observe(folder: Path) -> Data:
    """Track project policy separately without capturing its contents."""
    ws = folder.parents[1]
    files = [folder / name for name in ("PROJECT.md", "workflow.env", "lore_bridge.py")]
    jobs = safe(ws / "jobs")
    files.extend(jobs.glob(folder.name.lower() + "-*/JOB.md"))
    return {str(p.relative_to(ws)): digest(data) for p in files if (data := read(p)) is not None}


def check_script(name: str, body: bytes) -> None:
    if name.endswith(".py"):
        try:
            compile(body, name, "exec")
        except SyntaxError:
            raise ValueError(f"invalid Python in {name}") from None
    else:
        proc = subprocess.run(["bash", "-n"], input=body, capture_output=True, timeout=10)
        if proc.returncode:
            raise ValueError(f"invalid shell script in {name}")


def health(home: Path, version: str) -> None:
    env = dict(os.environ, ENSO_HOME=str(home))
    binary = str(Path.home() / ".local/bin/enso")
    for args in [["--version"], ["config", "check", "--json"], ["doctor", "--json"]]:
        proc = subprocess.run([binary, *args], env=env, cwd=home, capture_output=True, timeout=18)
        if proc.returncode:
            raise ValueError("Enso health check failed")
        if args == ["--version"]:
            if proc.stdout.decode().strip().split()[-1] != version:
                raise ValueError("workflow requires Enso " + version)
        else:
            report = json.loads(proc.stdout)
            if report.get("ok") is not True or (
                args[0] == "doctor" and report.get("home") != str(home)
            ):
                raise ValueError("Enso health or home mismatch")


def idle(home: Path, workspace: str) -> None:
    if os.path.lexists(home / "runtime/maintenance.json"):
        raise ValueError("Enso maintenance in progress")
    db = safe(home / "enso.db")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        if (
            conn.execute(
                "SELECT 1 FROM runs WHERE workspace=? AND status='running' "
                "AND kind!='agent' LIMIT 1",
                (workspace,),
            ).fetchone()
            or conn.execute(
                "SELECT 1 FROM _enso_workflow_events WHERE status='running' LIMIT 1"
            ).fetchone()
        ):
            raise ValueError("workflow command or hook busy, retry between runs")


class Install:
    """Only the release's script names are writable. Settings and jobs remain local."""

    def __init__(self, req: Data) -> None:
        self.req = req
        self.workspace = req["workspace"]
        project = req["project"]
        scope(self.workspace, project)
        if not re.fullmatch(r"\.[A-Za-z0-9][A-Za-z0-9_.-]*", req["home"]):
            raise ValueError("invalid home")
        self.home = safe(Path.home().resolve() / req["home"])
        self.folder = safe(self.home / "workspaces" / self.workspace / "projects" / project)
        if not read(self.folder / "PROJECT.md"):
            raise ValueError("project not installed")
        self.root = safe(self.home / "runtime/fleet-workflows" / self.workspace / project)
        self.receipt = self.root / "installed.json"
        self.pending = self.root / "pending.json"
        self.previous = self.root / "previous.json"

    def record(self, path: Path) -> Data:
        return json.loads(read(path, MAX_SIZE * 6) or b"{}")

    def runtime(self) -> str:
        proc = subprocess.run(
            [str(Path.home() / ".local/bin/enso"), "--version"],
            env=dict(os.environ, ENSO_HOME=str(self.home)),
            cwd=self.home,
            capture_output=True,
            timeout=15,
        )
        version = proc.stdout.decode().strip().split()
        if proc.returncode or not version or not re.fullmatch(r"\d+\.\d+\.\d+", version[-1]):
            raise ValueError("cannot identify Enso runtime")
        return version[-1]

    def supports_queue(self, scripts: Data) -> bool:
        # A development snapshot can report the previous tag's version. An
        # unchanged version string alone cannot prove that its CLI has this API.
        source = scripts.get("queue_health.py", "")
        if "# enso-native-queue-v1" not in source.splitlines():
            return True
        result = subprocess.run(
            [str(Path.home() / ".local/bin/enso"), "workflow", "asset", "queue-adapter"],
            cwd=self.home,
            env=dict(os.environ, ENSO_HOME=str(self.home)),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=18,
        )
        return result.returncode == 0 and result.stdout == source.encode()

    def plan(self) -> Data:
        release = self.req["release"]
        version = release["version"]
        current = self.record(self.receipt)
        names = set(release["scripts"])
        if set(current.get("files", {})) - names:
            raise ValueError("release drops managed files, explicit migration required")
        live = inspect_files(self.folder, names)
        wanted = {
            name: metadata(
                script.encode(), 0o700 if name.endswith(".sh") and name != "common.sh" else 0o600
            )
            for name, script in release["scripts"].items()
        }
        policy = observe(self.folder)
        target = dict(version=version, enso=release["enso"], files=wanted, policy=policy)
        drift = changes(current.get("files", {}), live)
        local = changes(current.get("policy", policy), policy)
        changed = changes(live, wanted)
        state = "current"
        if not current:
            state = "unmanaged"
        elif drift or local:
            state = "drift"
        elif current != target:
            state = "upgrade"
        if self.record(self.pending):
            state = "interrupted"
        elif current.get("version") == version and (
            current["files"] != wanted or current["enso"] != release["enso"]
        ):
            raise ValueError("release contents changed without a version bump")
        review = fingerprint(
            dict(
                home=self.req["home"],
                workspace=self.workspace,
                project=self.req["project"],
                host=self.req["host"],
                live=live,
                policy=policy,
                target=target,
            )
        )
        running = self.runtime()
        if state != "interrupted" and (
            running != release["enso"] or not self.supports_queue(release["scripts"])
        ):
            state = "incompatible"
        result = dict(
            runtime=running,
            state=state,
            installed=current.get("version"),
            desired=version,
            enso=release["enso"],
            changed=changed,
            drift=drift if current else [],
            policy_changes=local,
            review=review,
        )
        if not self.req["apply"] or state == "current":
            return result
        if state == "incompatible":
            raise ValueError(
                "incompatible runtime or queue adapter, workflow requires Enso " + release["enso"]
            )
        if state == "interrupted":
            raise ValueError("interrupted deployment, run fleet rollback first")
        if (state in ("unmanaged", "drift") or self.req["adopt"]) and self.req["adopt"] != review:
            raise ValueError("inspect drift and supply --adopt with the exact review digest")
        self.upgrade(current, target, live, changed)
        return {**result, "state": "upgraded", "installed": version}

    def upgrade(self, current: Data, target: Data, live: Data, changed: list[str]) -> None:
        scripts = self.req["release"]["scripts"]
        backup = {}
        for name in changed:
            check_script(name, scripts[name].encode())
            old = read(self.folder / name)
            backup[name] = None if old is None else base64.b64encode(old).decode()
        undo = dict(receipt=current, live=live, target=target, backup=backup)
        data = json.dumps(undo).encode()
        if len(data) > MAX_SIZE * 6:
            raise ValueError("backup too large")
        health(self.home, target["enso"])
        idle(self.home, self.workspace)
        if (
            live != inspect_files(self.folder, set(live))
            or observe(self.folder) != target["policy"]
        ):
            raise ValueError("workflow changed during preflight")
        # Accepting a reviewed settings change on the same release should
        # retain the last script backup. Only the receipt needs to change.
        if not changed and current and {**current, "policy": target["policy"]} == target:
            write(self.receipt, json.dumps(target).encode())
            return
        write(self.pending, data)
        try:
            for name in changed:
                if inspect_files(self.folder, {name})[name] != live[name]:
                    raise ValueError("script changed during deployment")
                write(self.folder / name, scripts[name].encode(), target["files"][name]["mode"])
            if (
                inspect_files(self.folder, set(live)) != target["files"]
                or observe(self.folder) != target["policy"]
            ):
                raise ValueError("workflow changed during deployment")
            health(self.home, target["enso"])
            write(self.receipt, json.dumps(target).encode())
            os.replace(self.pending, self.previous)
        except BaseException:
            self.restore(undo)
            raise

    def restore(self, undo: Data) -> None:
        files = undo["live"]
        actual = inspect_files(self.folder, set(files))
        restored: Data = {}
        for name, encoded in undo["backup"].items():
            filename(name)
            if actual[name] not in (files[name], undo["target"]["files"][name]):
                raise ValueError("newer edits prevent automatic rollback")
            body = None if encoded is None else base64.b64decode(encoded, validate=True)
            if (None if body is None else metadata(body, files[name]["mode"])) != files[name]:
                raise ValueError("invalid rollback backup")
            restored[name] = body
        for name, body in restored.items():
            if actual[name] != files[name]:
                write(self.folder / name, body, files[name]["mode"] if body is not None else 0o600)
        if inspect_files(self.folder, set(files)) != files:
            raise ValueError("rollback verification failed")
        write(self.receipt, json.dumps(undo["receipt"]).encode() if undo["receipt"] else None)
        self.pending.unlink(missing_ok=True)

    def rollback(self) -> Data:
        undo = self.record(self.pending) or self.record(self.previous)
        if not undo:
            raise ValueError("no workflow backup")
        result = dict(
            state="rollback",
            installed=undo["target"]["version"],
            desired=undo["receipt"].get("version"),
            changed=sorted(undo["backup"]),
        )
        if self.req["apply"]:
            if not self.record(self.pending):
                if {**self.record(self.receipt), "policy": undo["target"]["policy"]} != undo[
                    "target"
                ] or inspect_files(self.folder, set(undo["live"])) != undo["target"]["files"]:
                    raise ValueError("workflow changed since install, rollback refused")
                idle(self.home, self.workspace)
                os.replace(self.previous, self.pending)
            else:
                idle(self.home, self.workspace)
            self.restore(undo)
            health(self.home, undo["target"]["enso"])
            result.update(state="rolled back", installed=result["desired"])
        return result

    def run(self) -> Data:
        action = self.req["action"]
        operation = self.rollback if action == "rollback" else self.plan
        if not self.req["apply"]:
            return operation()
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        lock = os.open(
            safe(self.root / "lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
        try:
            if not stat.S_ISREG(os.fstat(lock).st_mode):
                raise ValueError("invalid workflow lock")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return operation()
        finally:
            os.close(lock)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(Install(json.load(sys.stdin)).run()))
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}))
    except Exception as exc:
        print(json.dumps({"error": "workflow operation failed (" + type(exc).__name__ + ")"}))
