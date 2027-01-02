"""Persist one approved operation, independent of inventory membership."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import uuid
from dataclasses import replace
from pathlib import Path

from . import (
    __version__,
    creation_projects,
    creation_target,
    extensions,
    fleet,
    fleet_target,
    fleet_workflow,
    locks,
    maintenance,
)
from .config import Paths
from .creation import Data, Plan, digest, projects


def record(name: str, attached: bool) -> Path:
    if not fleet.NAME.fullmatch(name):
        raise ValueError("invalid installation name")
    scope = digest(str(fleet.directory().absolute()))[:16] if attached else "single"
    return Path.home() / ".local/state/enso/create" / scope / (name + ".json")


def _release() -> None:
    """A development checkout can have the same version as an older published CLI."""
    tag = "v" + __version__
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise ValueError("remote creation requires a published Enso version")
    try:
        repo = "repos/nerdburn/enso/"
        assets = fleet.execute(
            ["gh", "api", repo + "releases/tags/" + tag, "--jq", ".assets[].name"]
        )
        if not {"release.json", "install.sh"} <= set(assets.splitlines()):
            raise ValueError("missing release assets")
        fleet.execute(
            ["gh", "api", repo + "contents/src/enso/cli/create.py?ref=" + tag, "--jq", ".sha"]
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError(
            "verify a published release with create support and gh access before allocating"
        ) from exc


def _send(a: fleet.Agent, request: Data) -> Data:
    if a.host == "local":
        return creation_target.receive(Paths.from_env(), request)
    fleet.verify_owner(a)
    command = f"""export ENSO_HOME="$HOME/{a.home}" PATH="$HOME/.local/bin:$PATH"
test "$(cat "$HOME/.local/state/enso-fleet/owner")" = {a.identity} &&
exec "$HOME/.local/bin/enso" _create-home"""
    result = subprocess.run(
        [*fleet.ssh(a.host), shlex.join(["sh", "-c", command])],
        input=json.dumps(request),
        text=True,
        capture_output=True,
        timeout=900,
    )
    if result.returncode:
        raise ValueError("remote setup incomplete. Check destination access and resume")
    return json.loads(result.stdout)


def _install(plan: Plan, installed: Data) -> None:
    for name, package in plan.packages.items():
        if name in installed:
            if installed[name] != package.digest:
                raise ValueError("extension content changed")
        elif plan.agent.host == "local":
            extensions.install(Paths.from_env(), package.root, expect_digest=package.digest)
        else:
            fleet.transfer(plan.agent, package)


def _attach(plan: Plan, ready: bool) -> None:
    a = plan.agent
    keys = [
        (ws, key) for ws, key, p in projects(plan.spec) if p["workflow"] in ("coding@1", "mobile@1")
    ]
    release = creation_projects.script_version()
    if keys and not (fleet.directory() / "workflows/releases" / release).exists():
        fleet_workflow.prepare_coding(release)
    if keys:
        path = fleet.directory() / "workflows/releases" / release / "manifest.json"
        package = fleet_workflow.package(
            dict(release=release, sha256=fleet_target.digest(path.read_bytes()))
        )
        if package["enso"] != __version__ or package["scripts"] != fleet_workflow.coding_scripts():
            raise ValueError("existing workflow release differs from the installed bundle")
    with fleet.editing() as agents:
        fleet.check_target(agents, a)
        previous = agents.get(a.name)
        if (
            previous
            and previous.identity != a.identity
            and not (a.host == "local" and previous == replace(a, identity=""))
        ):
            raise ValueError("new inventory collision. Review before attaching")
        for ws, key in keys:
            fleet_workflow.pin(a, ws, key, release)
        if plan.packages:
            path = fleet.directory() / "agents" / (a.name + ".json")
            maintenance.write_json(path, dict(version=1, extensions=sorted(plan.packages)))
        if a.host == "local":
            agents[a.name] = replace(a, phase="enrolled", identity="")
        else:
            agents[a.name] = replace(a, phase="ready" if ready else "configure", pending="")


def _prepare(plan: Plan, state: Data, path: Path) -> None:
    a = plan.agent
    if state["phase"] == "plan":
        if plan.attached:
            with fleet.editing() as agents:
                fleet.check_target(agents, a)
                old = agents.get(a.name)
                if old and old.identity != a.identity:
                    raise ValueError("inventory name collision")
                agents[a.name] = replace(
                    a,
                    phase="allocate" if a.provider else "install",
                    pending=f"enso create {a.name} --fleet --resume",
                )
        state["phase"] = "allocate"
        maintenance.write_json(path, state)
    if state["phase"] == "allocate":
        if a.provider:
            fleet.allocate(a)
        state["phase"] = "install"
        maintenance.write_json(path, state)
    if state["phase"] == "install":
        if a.host != "local":
            fleet.install(a, version=__version__)
            fleet.verify_owner(a)
        state["phase"] = "configure"
        maintenance.write_json(path, state)


def apply(plan: Plan, settings: Data, credentials: Data, *, resume: bool) -> Data:
    path = record(plan.agent.name, plan.attached)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = locks.acquire(path.with_suffix(".lock"))
    try:
        state = maintenance.read_json(path)
        preview = plan.preview() | {"service": settings["service"]}
        if state:
            if not resume or state["preview"] != preview:
                raise ValueError("existing creation or changed plan. Inspect before resuming")
        else:
            if resume:
                raise ValueError("no creation to resume")
            if plan.agent.host != "local":
                _release()
            state = dict(
                identity=uuid.uuid4().hex, preview=preview, settings=settings, phase="plan"
            )
            maintenance.write_json(path, state)
        if state["phase"] == "done":
            return state["result"]
        a = plan.agent
        a.identity = state["identity"]
        _prepare(plan, state, path)
        req = dict(
            identity=a.identity,
            runtime=__version__,
            spec=plan.spec,
            bundle=next((p["bundle"] for p in preview["projects"] if p["bundle"]), None),
            extensions=preview["extensions"],
            service=settings["service"],
        )
        if state["phase"] == "configure":
            result = _send(a, dict(req, step="configure", credentials=credentials))
            _install(plan, result["installed"])
            state["phase"] = "finish"
            maintenance.write_json(path, state)
        if state["phase"] == "finish":
            result = _send(a, dict(req, step="finish"))
            result.update(name=a.name, host=a.host, fleet=plan.attached)
            if result["state"] == "waiting":
                return result
            state.update(result=result, phase="attach")
            maintenance.write_json(path, state)
        if plan.attached:
            try:
                _attach(
                    plan,
                    state["result"].get("service") == "connected"
                    or state["result"]["state"] == "ready",
                )
            except (OSError, ValueError, maintenance.UpdateError) as exc:
                raise ValueError(
                    f"{a.name} configured. Fleet attachment pending. "
                    f"Inspect the fleet, then run enso create {a.name} --fleet --resume. {exc}"
                ) from exc
        state["phase"] = "done"
        maintenance.write_json(path, state)
        return state["result"]
    finally:
        os.close(fd)
