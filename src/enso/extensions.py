"""Trusted local extensions. Only installed packages can execute, always out of process."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import Any

from . import __version__, execution, maintenance, secrets
from .config import PROJECT_KEY_RE, STAGE_NAME_RE, Paths, require_workspace, valid_workspace_name

log = logging.getLogger(__name__)
NAME = re.compile(r"[a-z][a-z0-9-]{0,47}")
EVENTS = (
    "task-created",
    "before-stage",
    "after-stage",
    "before-publish",
    "after-publish",
    "before-merge",
    "after-merge",
    "task-blocked",
    "maintenance",
    "incident-opened",
    "incident-closed",
    "release-requested",
)
LIMIT = 16 * 1024 * 1024
ERRORS = (
    ValueError,
    OSError,
    RecursionError,
    sqlite3.Error,
    maintenance.UpdateError,
    secrets.SecretError,
)


@dataclass(frozen=True)
class Package:
    root: Path
    name: str
    digest: str
    manifest: dict[str, Any]


def _name(value: Any) -> str:
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError("invalid extension or service name")
    return value


def _directory(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        raise ValueError("expected a real directory")


def _tree(root: Path) -> str:
    """Bounded digest of a regular tree, including paths and executable bits."""
    _directory(root)
    digest = hashlib.sha256()
    size = 0
    for i, path in enumerate(sorted(islice(root.rglob("*"), 513))):
        mode = path.lstat().st_mode
        if i >= 512 or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise ValueError("package must contain at most 512 ordinary files and directories")
        data = b""
        if stat.S_ISREG(mode):
            size += path.stat().st_size
            if size > LIMIT:
                raise ValueError("extension exceeds 16 MiB")
            data = hashlib.sha256(path.read_bytes()).digest()
        digest.update(os.fsencode(path.relative_to(root)) + b"\0")
        digest.update(bytes([stat.S_ISDIR(mode), bool(mode & 0o100)]) + data)
    return digest.hexdigest()


def _command(root: Path, value: Any) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", value):
        raise ValueError("command must name an executable at the extension root")
    if not (root / value).is_file() or not os.access(root / value, os.X_OK):
        raise ValueError("missing extension executable")


def _hook(hook: Any) -> None:
    if not isinstance(hook, dict) or hook.keys() - {
        "event",
        "command",
        "project",
        "stage",
        "required",
        "reason",
    }:
        raise ValueError("invalid extension hook")
    event = hook.get("event")
    if event not in EVENTS or not isinstance(hook.get("required", False), bool):
        raise ValueError("invalid hook event or required flag")
    if hook.get("required") and not event.startswith("before-"):
        raise ValueError("only before hooks may be required")
    for key, pattern in (("project", PROJECT_KEY_RE), ("stage", STAGE_NAME_RE)):
        if key in hook and (not isinstance(hook[key], str) or not pattern.fullmatch(hook[key])):
            raise ValueError("invalid hook scope")
    reason = hook.get("reason", "refused by extension")
    if (
        not isinstance(reason, str)
        or not reason.strip()
        or len(reason) > 240
        or not reason.isprintable()
    ):
        raise ValueError("invalid hook reason")


def inspect(root: Path, *, removing: bool = False) -> Package:
    """Validate metadata and executable paths without running the package."""
    digest = _tree(root)
    raw = maintenance.read_json(root / "extension.json")
    allowed = {
        "version",
        "name",
        "requires",
        "hooks",
        "services",
        "environment",
        "secrets",
        "timeout",
        "check",
        "workspace",
    }
    if type(raw.get("version")) is not int or raw["version"] != 1 or raw.keys() - allowed:
        raise ValueError("expected a version 1 extension manifest with supported fields")
    name = _name(raw.get("name"))
    requires = raw.get("requires")
    if (
        not isinstance(requires, list)
        or not all(isinstance(v, str) for v in requires)
        or (not removing and __version__ not in requires)
    ):
        raise ValueError(f"extension does not declare support for Enso {__version__}")
    timeout = raw.get("timeout", 15)
    if type(timeout) is not int or not 1 <= timeout <= 120:
        raise ValueError("timeout must be 1 to 120 seconds")
    hooks, services = raw.get("hooks", []), raw.get("services", {})
    if (
        not isinstance(hooks, list)
        or len(hooks) > 32
        or not isinstance(services, dict)
        or len(services) > 8
    ):
        raise ValueError("expected up to 32 hooks and 8 services")
    for hook in hooks:
        _hook(hook)
        _command(root, hook.get("command"))
    for service, cmd in services.items():
        _name(service)
        _command(root, cmd)
    if "check" in raw:
        _command(root, raw["check"])
    _validate_environment(raw)
    if "workspace" in raw and not valid_workspace_name(raw["workspace"]):
        raise ValueError("workspace must be a name")
    if (
        any((root / part).exists() for part in ("skills", "jobs", "instructions.md"))
        and "workspace" not in raw
    ):
        raise ValueError("workspace content requires a workspace name")
    if (root / "instructions.md").exists() and not (root / "instructions.md").is_file():
        raise ValueError("expected an instructions file")
    return Package(root, name, digest, raw)


def _validate_environment(raw: dict[str, Any]) -> None:
    env = raw.get("environment", {})
    keys = raw.get("secrets", [])
    if (
        not isinstance(env, dict)
        or not isinstance(keys, list)
        or not all(isinstance(k, str) for k in keys)
    ):
        raise ValueError("invalid extension environment or secret references")
    for key, value in env.items():
        if not re.fullmatch(r"EXT_[A-Z0-9_]+", key) or not isinstance(value, str) or "\0" in value:
            raise ValueError("environment requires EXT_ names and text values")
    for key in keys:
        secrets.validate_name(key)
        if key in env:
            raise ValueError("secret conflicts with extension environment")


def _registry(paths: Paths) -> dict[str, Any]:
    root = paths.extensions
    exists = os.path.lexists(root)
    if exists:
        _directory(root)
    path = paths.runtime_dir / "extensions.json"
    data = maintenance.read_json(path)
    if not data and not os.path.lexists(path) and (not exists or not any(root.iterdir())):
        return {}
    if data.get("version") != 1 or not isinstance(data.get("installed"), dict):
        raise ValueError("extension registry missing or invalid")
    entries = data["installed"]
    for name, row in entries.items():
        _name(name)
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("hooks"), list)
            or not isinstance(row.get("digest"), str)
        ):
            raise ValueError("extension receipt is invalid")
        for hook in row["hooks"]:
            _hook(hook)
    return entries


def _save(paths: Paths, entries: dict[str, Any]) -> None:
    data = {"version": 1, "installed": entries}
    if len(json.dumps(data, indent=2)) > 250000:
        raise ValueError("extension registry is full")
    maintenance.write_json(paths.runtime_dir / "extensions.json", data)


def _load(paths: Paths, name: str, row: dict[str, Any], *, removing: bool = False) -> Package:
    package = inspect(paths.extensions / name, removing=removing)
    if (
        package.name != name
        or package.digest != row["digest"]
        or package.manifest.get("hooks", []) != row["hooks"]
    ):
        raise ValueError("installed files differ from receipt")
    return package


def _contributions(paths: Paths, package: Package) -> list[tuple[Path, Path]]:
    """Only complete new skills and jobs in the declared workspace may be copied."""
    items = []
    for category, entry in (("jobs", "JOB.md"), ("skills", "SKILL.md")):
        folder = package.root / category
        if not folder.exists():
            continue
        _directory(folder)
        workspace = require_workspace(paths, package.manifest.get("workspace", ""))
        parent = workspace / category
        if os.path.lexists(parent):
            _directory(parent)
        for child in sorted(folder.iterdir()):
            _name(child.name)
            _directory(child)
            if not (child / entry).is_file():
                raise ValueError(f"missing {entry}")
            items.append((child, parent / child.name))
    return items


def _instructions(
    paths: Paths, package: Package, *, installed: bool
) -> tuple[Path, bytes, bytes] | None:
    source = package.root / "instructions.md"
    if not source.exists():
        return None
    target = require_workspace(paths, package.manifest.get("workspace", "")) / "AGENTS.md"
    if target.is_symlink() or not target.is_file() or source.stat().st_size > 65536:
        raise ValueError("expected workspace instructions and an extension snippet up to 64 KiB")
    marker = f"<!-- enso-extension:{package.name} -->".encode()
    block = (
        b"\n"
        + marker
        + b"\n"
        + source.read_text(encoding="utf-8").encode()
        + b"\n"
        + marker
        + b"\n"
    )
    original = target.read_bytes()
    if (
        block.count(marker) != 2
        or original.count(marker) != (2 if installed else 0)
        or (installed and block not in original)
    ):
        raise ValueError("extension instructions conflict or were edited")
    return target, original, original.replace(block, b"", 1) if installed else original + block


def _write_instructions(
    paths: Paths, package: Package, undo: contextlib.ExitStack, *, installed: bool
) -> None:
    if edits := _instructions(paths, package, installed=installed):
        target, old, new = edits
        mode = stat.S_IMODE(target.stat().st_mode)
        maintenance.write_bytes(target, new, mode)
        undo.callback(maintenance.write_bytes, target, old, mode)


def install(paths: Paths, source: Path, *, expect_digest: str | None = None) -> str:
    """Publish a reviewed local directory under an exclusive receiver lock."""
    package = inspect(source)
    if expect_digest is not None and package.digest != expect_digest:
        raise ValueError("package digest differs from expected source")
    root = paths.extensions
    if root.resolve().is_relative_to(source.resolve()):
        raise ValueError("extension source must not contain the installation")
    from .connection_setup import service_receiver

    with service_receiver(paths):
        entries = _registry(paths)
        dest = root / package.name
        if package.name in entries or os.path.lexists(dest):
            raise ValueError("extension already exists")
        items = _contributions(paths, package)
        if any(os.path.lexists(target) for _, target in items):
            raise ValueError("workspace contribution already exists")
        root.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as tmp, contextlib.ExitStack() as undo:
            stage = Path(tmp) / "package"
            shutil.copytree(source, stage, symlinks=True)
            if inspect(stage).digest != package.digest:
                raise ValueError("extension changed during install")
            stage.rename(dest)
            undo.callback(shutil.rmtree, dest)
            for i, (src, target) in enumerate(items):
                target.parent.mkdir(mode=0o700, exist_ok=True)
                folder = Path(tmp) / str(i)
                shutil.copytree(dest / src.relative_to(source), folder)
                if os.path.lexists(target):
                    raise ValueError("workspace contribution already exists")
                folder.rename(target)
                undo.callback(shutil.rmtree, target)
            _write_instructions(paths, inspect(dest), undo, installed=False)
            entries[package.name] = {
                "digest": package.digest,
                "hooks": package.manifest.get("hooks", []),
            }
            _save(paths, entries)
            undo.pop_all()
    return package.name


def remove(paths: Paths, name: str) -> None:
    """Only remove owned, unchanged content. Roll back the moves on write failure."""
    _name(name)
    from .connection_setup import service_receiver

    with service_receiver(paths):
        entries = _registry(paths)
        if name not in entries:
            raise ValueError("unknown extension")
        package = _load(paths, name, entries.pop(name), removing=True)
        items = _contributions(paths, package)
        if any(_tree(src) != _tree(target) for src, target in items):
            raise ValueError("workspace contribution changed, preserve edits before removal")
        with (
            tempfile.TemporaryDirectory(dir=paths.extensions) as tmp,
            contextlib.ExitStack() as undo,
        ):
            _write_instructions(paths, package, undo, installed=True)
            for i, item in enumerate([*(target for _, target in items), package.root]):
                trash = Path(tmp) / str(i)
                item.rename(trash)
                undo.callback(trash.rename, item)
            state = _health_file(paths, name)
            if os.path.lexists(state):
                if state.is_symlink() or not state.is_file():
                    raise ValueError("invalid health check receipt")
                state.rename(Path(tmp) / "check")
                undo.callback((Path(tmp) / "check").rename, state)
            _save(paths, entries)
            undo.pop_all()


def _environment(paths: Paths, package: Package) -> dict[str, str]:
    """Pass only declared values and a small, deterministic execution environment."""
    raw = package.manifest
    return {
        "HOME": str(Path.home()),
        "PATH": f"{Path.home()}/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "ENSO_HOME": str(paths.home),
        "ENSO_EXTENSION": package.name,
        "PYTHONDONTWRITEBYTECODE": "1",
        **raw.get("environment", {}),
        **secrets.resolve(paths, raw.get("secrets", [])),
    }


async def _invoke(
    paths: Paths, package: Package, command: str, payload: dict[str, Any]
) -> int | None:
    environment = await asyncio.to_thread(_environment, paths, package)
    environment["ENSO_EVENT"] = payload["event"]
    _, _, code, timed_out = await execution.run_process(
        [str((package.root / command).absolute())],
        cwd=package.root,
        env=environment,
        label=f"extension {package.name}",
        timeout=package.manifest.get("timeout", 15),
        stdin=json.dumps(payload).encode(),
        merge_stderr=True,
        output_keep=1024,
    )
    return None if timed_out else code


async def emit(
    paths: Paths,
    event: str,
    *,
    project: str,
    stage: str,
    task: str = "",
    data: dict[str, Any] | None = None,
) -> str | None:
    """Return a safe refusal for before events. Never relay subprocess output."""
    if (
        event not in EVENTS
        or not PROJECT_KEY_RE.fullmatch(project)
        or not STAGE_NAME_RE.fullmatch(stage)
    ):
        raise ValueError("unknown event or invalid project or stage")
    before = event.startswith("before-")
    payload = {"event": event, "project": project, "stage": stage, "task": task, "data": data or {}}
    try:
        entries = await asyncio.to_thread(_registry, paths)
    except ERRORS:
        log.error("extension registry unavailable")
        return "Extension registry unavailable" if before else None
    for name, row in sorted(entries.items()):
        matches = [
            h
            for h in row["hooks"]
            if h["event"] == event
            and h.get("project", project) == project
            and h.get("stage", stage) == stage
        ]
        if not matches:
            continue
        try:
            package = await asyncio.to_thread(_load, paths, name, row)
        except ERRORS:
            log.error("extension %s could not be loaded", name)
            if any(h.get("required") for h in matches):
                return f"Required extension {name} unavailable for {event}"
            continue
        for hook in matches:
            try:
                code = await _invoke(paths, package, hook["command"], payload)
            except ERRORS:
                code = None
            if code == 0:
                continue
            if code == 3 and before:
                return f"{name}: {hook.get('reason', 'refused by extension')}"
            log.warning("extension %s failed during %s", name, event)
            if hook.get("required"):
                return f"Required extension {name} failed or timed out during {event}"
    return None


def _state(paths: Paths, name: str, service: str) -> Path:
    root = paths.runtime_dir / "extensions"
    for folder in (root, root / name):
        if os.path.lexists(folder):
            _directory(folder)
    return root / name / (service + ".json")


def _health_file(paths: Paths, name: str) -> Path:
    # A dot cannot occur in a service name.
    return _state(paths, name, "last.check")


def _last_check(paths: Paths, package: Package) -> dict[str, str]:
    if "check" not in package.manifest:
        return {}
    receipt = maintenance.read_json(_health_file(paths, package.name))
    if receipt.get("digest") != package.digest or receipt.get("version") != __version__:
        return {"check": "not run"}
    if not isinstance(receipt.get("at"), str) or type(receipt.get("ok")) is not bool:
        raise ValueError("invalid extension check receipt")
    result = {"check": "passed" if receipt["ok"] else "failed", "checked_at": receipt["at"]}
    if not receipt["ok"]:
        result["error"] = "last health check failed"
    return result


def status(paths: Paths) -> list[dict[str, Any]]:
    """Inspect files and current process state without executing extension code."""
    rows = []
    try:
        entries = _registry(paths)
        if paths.extensions.exists():
            for path in sorted(paths.extensions.iterdir()):
                if path.name not in entries:
                    rows.append(
                        {
                            "name": path.name if NAME.fullmatch(path.name) else "unknown",
                            "error": "unregistered extension directory",
                        }
                    )
    except ERRORS:
        return [{"name": "registry", "error": "unreadable extension registry"}]
    for name, entry in sorted(entries.items()):
        row: dict[str, Any] = {
            "name": name,
            "digest": entry["digest"],
            "hooks": [
                {k: v for k, v in h.items() if k in ("event", "required", "project", "stage")}
                for h in entry["hooks"]
            ],
        }
        rows.append(row)
        try:
            package = _load(paths, name, entry)
            items = _contributions(paths, package)
            row["content"] = [str(target.relative_to(paths.home)) for _, target in items]
            if edit := _instructions(paths, package, installed=True):
                row["content"].append(str(edit[0].relative_to(paths.home)))
            if any(_tree(src) != _tree(target) for src, target in items):
                raise ValueError("workspace content changed")
            services = {}
            for service in package.manifest.get("services", {}):
                record = maintenance.read_json(_state(paths, name, service))
                daemon = maintenance.read_json(paths.daemon_state)
                running = False
                if (
                    record.get("owner")
                    and record["owner"] == daemon.get("pid")
                    and type(record.get("pid")) is int
                    and record["pid"] > 0
                ):
                    with contextlib.suppress(ProcessLookupError):
                        running = os.getpgid(record["pid"]) == record["pid"]
                services[service] = "running" if running else "stopped"
            row["services"] = services
            row.update(_last_check(paths, package))
            if "stopped" in services.values():
                row["error"] = "service stopped"
        except ERRORS:
            row["error"] = "incompatible, missing or modified extension files"
    return rows


async def check(paths: Paths, name: str) -> None:
    """Explicit operator health check. Doctor never executes arbitrary package checks."""
    entries = await asyncio.to_thread(_registry, paths)
    if _name(name) not in entries:
        raise ValueError("unknown extension")
    package = await asyncio.to_thread(_load, paths, name, entries[name])
    command = package.manifest.get("check")
    if not command:
        await asyncio.to_thread(_environment, paths, package)
        return
    try:
        ok = await _invoke(paths, package, command, {"event": "check"}) == 0
    except ERRORS:
        ok = False
    receipt = {
        "digest": package.digest,
        "version": __version__,
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "ok": ok,
    }
    await asyncio.to_thread(maintenance.write_json, _health_file(paths, name), receipt)
    if not ok:
        raise ValueError("extension check failed or timed out")


async def _service(paths: Paths, package: Package, service: str, command: str) -> None:
    label = f"extension {package.name}/{service}"
    process = None
    try:
        state = _state(paths, package.name, service)
        environment = await asyncio.to_thread(_environment, paths, package)
        environment["ENSO_EXTENSION_SERVICE"] = service
        process = await execution.spawn_process(
            str((package.root / command).absolute()),
            label=label,
            cwd=package.root,
            env=environment,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        maintenance.write_json(state, {"owner": os.getpid(), "pid": process.pid})
        await process.wait()
        log.error("%s stopped", label)
    except ERRORS:
        log.error("%s unavailable", label)
    finally:
        if process is not None:
            await execution.finish_cleanup(execution.terminate_background_process(process, label))
            with contextlib.suppress(OSError):
                state.unlink(missing_ok=True)


async def supervise(paths: Paths) -> None:
    """Contain failures here. A dead extension never terminates the receiver."""
    children = []
    try:
        try:
            entries = await asyncio.to_thread(_registry, paths)
        except ERRORS:
            log.error("could not load extension registry")
            return
        for name, row in sorted(entries.items()):
            try:
                package = await asyncio.to_thread(_load, paths, name, row)
            except ERRORS:
                log.error("extension %s unavailable", name)
                continue
            for service, command in package.manifest.get("services", {}).items():
                children.append(
                    asyncio.create_task(
                        _service(paths, package, service, command),
                        name=f"extension:{name}:{service}",
                    )
                )
        if children:
            await asyncio.Event().wait()
    finally:
        for child in children:
            child.cancel()
        await asyncio.gather(*children, return_exceptions=True)
