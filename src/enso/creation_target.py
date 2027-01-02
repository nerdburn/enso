"""Shared receiver for local and SSH creation, using only a fresh or claimed home."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from . import (
    __version__,
    db,
    extensions,
    initialization,
    layout,
    locks,
    maintenance,
    migrations,
    service,
    workspaces,
)
from .config import Paths, load_config, read_raw_config
from .connection_setup import initial_config
from .creation import Data, ai, digest, validate
from .creation_projects import configure, script_version
from .providers import PROVIDER_CLASSES
from .transports.connection import PairedIdentity


def native_config(spec: Data, credentials: Data) -> Data:
    chat = spec["chat"]
    transport = chat["transport"]
    user = chat["owner"]
    channel = chat.get("notify", user if transport == "telegram" else "")
    raw = initial_config(transport, credentials, PairedIdentity(user, channel))
    defaults = ai(spec["config"])
    name = defaults["provider"]
    cls = PROVIDER_CLASSES[name]
    raw.update(
        defaults=defaults,
        providers={
            name: dict(
                path=shutil.which(name) or name,
                models=list(cls.models),
                args=list(cls.unattended_args),
            )
        },
    )
    if transport == "slack":
        raw["transports"]["slack"].update(mention_required=True, thread_mention_required=True)
        for ws, w in spec["workspaces"].items():
            for dest in w.get("channels", []):
                raw["bindings"]["slack:" + dest] = ws
    return raw


def seed(paths: Paths, spec: Data, credentials: Data) -> None:
    if not initialization.initialize_home(paths)["ok"]:
        raise ValueError("home initialization failed. Check enso init --json on the destination")
    for ws, content in spec["workspaces"].items():
        root = paths.workspace(ws)
        if not root.exists():
            workspaces.create_workspace(paths, ws)
        if root.is_symlink() or not root.is_dir():
            raise ValueError("invalid workspace destination")
        instructions = content.get("instructions")
        if instructions:
            file = root / "AGENTS.md"
            base = workspaces.workspace_template(ws)
            desired = base + "\n" + instructions.strip() + "\n"
            if file.is_symlink() or file.read_text() not in (base, desired):
                raise ValueError("workspace instructions changed")
            maintenance.write_bytes(file, desired.encode())
    raw = native_config(spec, credentials)
    if paths.config.exists():
        if paths.config.is_symlink() or read_raw_config(paths) != raw:
            raise ValueError("configuration changed. Review before continuing")
    elif not initialization.apply_config(paths, raw, expected_hash="missing")["ok"]:
        raise ValueError("configuration rejected. Check transport credentials and bindings")
    db.initialize(paths)


def fresh(paths: Paths) -> bool:
    if initialization.is_fresh_home(paths):
        return True
    # A fresh managed install has already stamped its schema revision.
    marker = paths.home / migrations.MARKER
    return (
        marker.is_file()
        and not marker.is_symlink()
        and all(
            p.name in {"runtime", migrations.MARKER, *layout.IGNORED} for p in paths.home.iterdir()
        )
        and maintenance.read_json(marker) == {"revision": migrations.latest_revision()}
    )


def claim(paths: Paths, request: Data, receipt: Path) -> Data:
    state = maintenance.read_json(receipt)
    owner = {"identity": request["identity"], "definition": digest(request["spec"])}
    if state:
        if state.get("configured") and (
            paths.config.is_symlink()
            or digest(read_raw_config(paths)) != state.get("configuration")
        ):
            raise ValueError(
                "native configuration changed since creation. Review before continuing"
            )
        if any(state.get(k) != v for k, v in owner.items()):
            raise ValueError("creation belongs to a different plan")
    else:
        if not fresh(paths) or request["step"] != "configure":
            raise ValueError("existing home must be enrolled or managed separately")
        state = owner
        maintenance.write_json(receipt, state)
    return state


def installed(paths: Paths) -> Data:
    rows = extensions.status(paths)
    if any(r.get("error") not in (None, "service stopped") for r in rows):
        raise ValueError("review extension drift before resuming")
    return {r["name"]: r["digest"] for r in rows}


def logged_in(provider: str) -> bool:
    """Never send a turn or include CLI output in the receipt."""
    commands = {"claude": ["auth", "status", "--json"], "codex": ["login", "status"]}
    binary = shutil.which(provider)
    if not binary or provider not in commands:
        return False
    try:
        result = subprocess.run(
            [binary, *commands[provider]],
            capture_output=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
            env=service.environment(Paths.from_env(), None, binary),
        )
        return result.returncode == 0 and (
            provider == "codex" or json.loads(result.stdout).get("loggedIn") is True
        )
    except OSError, subprocess.SubprocessError, ValueError, AttributeError:
        return False


def finish(paths: Paths, state: Data, request: Data, receipt: Path) -> Data:
    if not state.get("configured") or installed(paths) != request["extensions"]:
        raise ValueError("incomplete or changed extension selection")
    config = load_config(paths)
    todo = list(state["todo"])
    if not request["service"]:
        return dict(state="configured", pending=[*todo, "service installation disabled"])
    if not logged_in(config.defaults.provider):
        return dict(
            state="waiting", pending=["install and authenticate " + config.defaults.provider, *todo]
        )
    if not state.get("installing"):
        if service.status().installed or service.status().loaded:
            raise ValueError("refusing to replace an existing user service")
        state["installing"] = True
        maintenance.write_json(receipt, state)
    if not service.status().installed:
        service.install(paths, config)
    daemon = maintenance.read_json(paths.runtime_dir / "daemon.json")
    pid = service.status().pid
    live = bool(
        pid
        and daemon.get("pid") == pid
        and daemon.get("ready")
        and abs(time.time() - daemon.get("updated_at", 0)) <= 5
    )
    if not live:
        return dict(
            state="waiting", pending=["verify service and chat connection, then resume", *todo]
        )
    if not state.get("checked"):
        import asyncio

        for name in request["extensions"]:
            asyncio.run(extensions.check(paths, name))
        state["checked"] = True
        maintenance.write_json(receipt, state)
    return dict(
        state="ready" if not todo else "configured",
        pending=todo,
        service="connected",
        provider_login="verified",
    )


def receive(paths: Paths, request: Data) -> Data:
    if request["runtime"] != __version__:
        raise ValueError("operator and target versions differ")
    spec = request["spec"]
    validate(spec)
    if request.get("bundle") and request["bundle"] != script_version():
        raise ValueError("target coding scripts differ from the reviewed bundle")
    if paths.home.is_symlink() or paths.runtime_dir.is_symlink() or maintenance.paused(paths):
        raise ValueError("unsafe home or maintenance in progress")
    # Resolve platform aliases above the home (macOS /var and /tmp). Continue
    # rejecting symlinks at the home, runtime and each managed destination.
    paths = Paths(paths.home.resolve())
    paths.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = locks.acquire(paths.runtime_dir / "creation.lock")
    try:
        receipt = paths.runtime_dir / "creation.json"
        state = claim(paths, request, receipt)
        if request["step"] == "configure":
            if not state.get("configured"):
                seed(paths, spec, request["credentials"])
                state["todo"] = configure(load_config(paths), spec)
                state["configuration"] = digest(read_raw_config(paths))
                state["configured"] = True
                maintenance.write_json(receipt, state)
            load_config(paths)
            return dict(state="configured", installed=installed(paths))
        if request["step"] != "finish":
            raise ValueError("unknown creation step")
        return finish(paths, state, request, receipt)
    finally:
        os.close(lock)
