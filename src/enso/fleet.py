"""Operator-owned fleet inventory and resumable setup. No daemon or provider SDK."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import tarfile
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import extensions, locks, maintenance

NAME = re.compile(r"[a-z][a-z0-9-]{0,47}")
SSH = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*")
HOME_NAME = re.compile(r"\.[A-Za-z0-9][A-Za-z0-9_.-]*")
INSTALLER = "https://github.com/nerdburn/enso/releases/latest/download/install.sh"


def directory() -> Path:
    return Path(os.environ.get("ENSO_FLEET_DIR", "~/.config/enso/fleet")).expanduser()


def initialize() -> Path:
    root = directory()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with editing(create=True):
        pass
    return root


@dataclass
class Agent:
    name: str
    host: str
    home: str = ".enso"
    provider: str = ""
    identity: str = ""
    preset: str = ""
    phase: str = "enrolled"
    pending: str = ""

    def __post_init__(self) -> None:
        if not NAME.fullmatch(self.name) or not SSH.fullmatch(self.host):
            raise ValueError("invalid agent name or SSH destination")
        if not HOME_NAME.fullmatch(self.home) or self.provider not in {"", "exe.dev"}:
            raise ValueError("invalid Enso home directory or fleet provider")
        if self.preset and not NAME.fullmatch(self.preset):
            raise ValueError("use a simple name for the preset")
        if self.identity and not re.fullmatch("[a-f0-9]{32}", self.identity):
            raise ValueError("invalid installation identity")


def inventory(*, create: bool = False) -> dict[str, Agent]:
    path = directory() / "inventory.json"
    if not path.exists():
        if create:
            return {}
        raise ValueError("run enso fleet init first")
    doc = maintenance.read_json(path)
    if doc.get("version") != 1 or not isinstance(doc.get("agents"), list):
        raise ValueError("unsupported fleet inventory")
    rows = [Agent(**row) for row in doc["agents"]]
    agents = {a.name: a for a in rows}
    if len(agents) != len(rows):
        raise ValueError("duplicate fleet name in inventory")
    return agents


def save(agents: dict[str, Agent]) -> None:
    maintenance.write_json(
        directory() / "inventory.json",
        {"version": 1, "agents": [asdict(agents[name]) for name in sorted(agents)]},
    )


@contextlib.contextmanager
def editing(*, create: bool = False) -> Iterator[dict[str, Agent]]:
    root = directory()
    if not root.is_dir():
        raise ValueError("run enso fleet init first")
    try:
        fd = locks.acquire(root / "inventory.lock")
    except BlockingIOError:
        raise ValueError("another fleet change is in progress") from None
    try:
        agents = inventory(create=create)
        yield agents
        save(agents)
    finally:
        os.close(fd)


def execute(argv: list[str], *, timeout: int = 45) -> str:
    result = subprocess.run(
        argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout
    )
    if result.returncode:
        raise ValueError(result.stderr.strip()[-500:] or f"command exited {result.returncode}")
    return result.stdout.strip()


def ssh(host: str) -> list[str]:
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "--", host]


def remote(a: Agent, script: str, *, timeout: int = 45) -> str:
    env = f'export ENSO_HOME="$HOME/{a.home}" PATH="$HOME/.local/bin:$PATH"; '
    command = ["sh", "-c", env + script]
    if a.host == "local":
        return execute(command, timeout=timeout)
    return execute([*ssh(a.host), shlex.join(command)], timeout=timeout)


def health(a: Agent) -> dict[str, Any]:
    path, version = remote(a, 'cd "$ENSO_HOME" && pwd -P && enso --version').splitlines()
    if a.identity and a.phase not in {"install", "allocate"}:
        verify_owner(a)
    report = json.loads(remote(a, 'enso doctor --json || test "$?" = 1'))
    if report.get("home") != path:
        raise ValueError("launcher did not inspect the requested Enso home")
    clock, _, data = remote(
        a,
        'date +%s; file="$ENSO_HOME/runtime/daemon.json"; if [ -f "$file" ]; then cat "$file"; fi',
    ).partition("\n")
    daemon = json.loads(data or "{}")
    sections = {s["name"]: s for s in report.get("sections", [])}
    service = sections.get("service", {}).get("details", {})
    config_ok = sections.get("config", {}).get("status") in {"ok", "warning"}
    live = bool(
        service.get("pid")
        and service["pid"] == daemon.get("pid")
        and abs(int(clock) - daemon.get("updated_at", 0)) <= 5
    )
    return {
        "name": a.name,
        "host": a.host,
        "version": version,
        "configured": config_ok,
        "running": bool(config_ok and service.get("pid")),
        "service_installed": bool(service.get("installed")),
        "ready": live and bool(daemon.get("ready")),
        "active": daemon.get("active") if live else None,
        "healthy": report.get("ok") is True,
        "extensions": sections.get("extensions", {}).get("details", {}).get("extensions", []),
        "workspaces": sorted(sections.get("workspaces", {}).get("details", {})),
    }


def check_target(agents: dict[str, Agent], a: Agent) -> None:
    if any(x.name != a.name and (x.host, x.home) == (a.host, a.home) for x in agents.values()):
        raise ValueError("this destination and Enso home are already enrolled")


def add(a: Agent) -> dict[str, Any]:
    with editing() as agents:
        if a.name in agents and agents[a.name] != a:
            raise ValueError("name already belongs to another inventory entry")
        check_target(agents, a)
        result = health(a)
        if not result["configured"]:
            raise ValueError("existing installation has no valid configuration")
        agents[a.name] = a
    return result


def allocate(a: Agent) -> None:
    tag = f"enso-{a.identity}"
    control = ssh("exe.dev")
    rows = json.loads(execute([*control, "ls --json"]))["vms"]
    vm = next((v for v in rows if v["vm_name"] == a.name), None)
    if vm is None:
        execute([*control, f"new --name={a.name} --tag={tag} --no-email --json"], timeout=240)
    elif tag not in vm["tags"]:
        raise ValueError("VM name already exists outside this creation; use fleet add")


def install(a: Agent, *, version: str | None = None) -> None:
    if version and not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("invalid install version")
    installer = (
        INSTALLER.replace("latest/download", "download/v" + version) if version else INSTALLER
    )
    # Claim a fresh home before downloading. Noclobber and the persistent random
    # identity distinguish a retry from another operator's existing installation.
    script = f"""
set -eu
umask 077
marker="$HOME/.local/state/enso-fleet/owner"
mkdir -p "$(dirname "$marker")"
if [ ! -f "$marker" ]; then
    if [ -e "$ENSO_HOME" ] || command -v enso >/dev/null; then
        echo 'Existing installation: enroll it with fleet add.' >&2; exit 1
    fi
    (set -C; printf '%s\\n' {a.identity} > "$marker")
fi
if [ "$(cat "$marker")" != {a.identity} ]; then
    echo 'Installation belongs to another creation.' >&2; exit 1
fi
if ! "$HOME/.local/bin/enso" --version >/dev/null 2>&1; then
    file=$(mktemp)
    trap 'rm -f "$file"' EXIT
    curl -fsSL {installer} -o "$file"
    sh "$file" --home "$ENSO_HOME" --bin-dir "$HOME/.local/bin"
fi"""
    remote(a, script, timeout=900)


def verify_owner(a: Agent) -> None:
    owner = remote(a, 'cat "$HOME/.local/state/enso-fleet/owner"')
    if owner != a.identity:
        raise ValueError("installation identity changed; inspect the SSH destination")


def preset_path(a: Agent) -> Path:
    path = directory() / "presets" / a.preset
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"install an executable setup preset at {path}")
    return path.resolve()


def setup_step(a: Agent) -> str:
    return f"ssh -t {a.host} '~/.local/bin/enso setup'"


def selected(a: Agent) -> dict[str, extensions.Package]:
    """Read only the reviewed packages explicitly assigned to this installation."""
    path = directory() / "agents" / f"{a.name}.json"
    if not os.path.lexists(path):
        return {}
    try:
        config = maintenance.read_json(path)
        names = config.get("extensions", [])
        if (
            type(config.get("version")) is not int
            or config["version"] != 1
            or config.keys() - {"version", "extensions"}
            or not isinstance(names, list)
            or not all(isinstance(name, str) and NAME.fullmatch(name) for name in names)
            or len(names) != len(set(names))
        ):
            raise ValueError("expected version 1 and distinct extension names")
        packages = {}
        for name in names:
            package = extensions.inspect(directory() / "extensions" / name)
            if package.name != name:
                raise ValueError("extension folder and manifest name differ")
            packages[name] = package
        return packages
    except extensions.ERRORS as exc:
        raise ValueError(f"invalid fleet extensions for {a.name}: {exc}") from exc


def extension_checks(a: Agent, report: dict[str, Any]) -> dict[str, dict[str, str]]:
    try:
        packages = selected(a)
    except ValueError as exc:
        return {"Extensions": {"state": "error", "detail": str(exc)}}
    installed = {row["name"]: row for row in report.get("extensions", [])}
    checks = {}
    for name in sorted(packages.keys() | installed.keys()):
        row = installed.get(name)
        if row is None:
            status, detail = "pending", "not installed"
        elif row.get("error"):
            status, detail = "error", row["error"]
        elif name not in packages:
            status, detail = "off", "installed outside fleet settings"
        elif row.get("digest") != packages[name].digest:
            status, detail = "error", "installed files differ from operator source"
        else:
            status, detail = "ready", "source matches and services are healthy"
        if row and "check" in row:
            detail += f" · last check {row['check']}"
            if row.get("checked_at"):
                detail += f" at {row['checked_at']}"
        checks[f"Extension {name}"] = {"state": status, "detail": detail}
    return checks


def transfer(a: Agent, package: extensions.Package) -> None:
    """Stream one validated tree to an owned installation, never a preset or enrollment."""
    if not a.identity or a.host == "local":
        raise ValueError("only fleet-created remote homes can receive extensions")
    verify_owner(a)
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w", dereference=True) as archive:
        for path in sorted(package.root.rglob("*")):
            name = path.relative_to(package.root).as_posix()
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise ValueError("extension changed before transfer")
            archive.add(path, arcname=name, recursive=False)
    if extensions.inspect(package.root).digest != package.digest:
        raise ValueError("extension changed before transfer")
    script = f"""
set -eu
umask 077
export ENSO_HOME="$HOME/{a.home}"
test "$(cat "$HOME/.local/state/enso-fleet/owner")" = {a.identity}
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
tar -xf - -C "$dir"
"$HOME/.local/bin/enso" extension install "$dir" --expect-digest {package.digest} --json
"""
    result = subprocess.run(
        [*ssh(a.host), shlex.join(["sh", "-c", script])],
        input=payload.getvalue(),
        capture_output=True,
        timeout=120,
    )
    if result.returncode or json.loads(result.stdout).get("installed") != package.name:
        raise ValueError(f"could not install {package.name}; check receiver, version and workspace")


def provision(a: Agent, packages: dict[str, extensions.Package], report: dict[str, Any]) -> None:
    installed = {row["name"]: row for row in report.get("extensions", [])}
    for name in packages.keys() & installed.keys():
        row = installed[name]
        if row.get("digest") != packages[name].digest or row.get("error") not in (
            None,
            "service stopped",
        ):
            raise ValueError(f"review drift before replacing extension {name}")
    missing = [package for name, package in packages.items() if name not in installed]
    if missing and report["running"]:
        raise ValueError("drain and stop the receiver before installing extensions")
    for package in missing:
        transfer(a, package)


def readiness(a: Agent, report: dict[str, Any]) -> dict[str, Any]:
    result = {**report, "state": state(a, report)}
    checks = {
        "Chat": {
            "state": "ready" if report["ready"] else "pending",
            "detail": "Enso transport readiness",
        }
    }
    if a.preset:
        try:
            # Resolve registration symlinks before looking for an optional sibling.
            probe = preset_path(a).with_suffix(".status")
            if probe.exists():
                data = json.loads(execute([str(probe), a.name, a.host], timeout=180))
                if not isinstance(data, dict) or not data:
                    raise ValueError("empty preset status")
                for label, row in data.items():
                    if (
                        label == "Chat"
                        or not isinstance(row, dict)
                        or row.get("state") not in {"ready", "off", "pending", "error"}
                        or not isinstance(row.get("detail"), str)
                    ):
                        raise ValueError("invalid preset check")
                    checks[label] = row
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            checks["Preset"] = {"state": "error", "detail": str(exc)}
    checks.update(extension_checks(a, report))
    result["checks"] = checks
    if (
        any(row["state"] in {"error", "pending"} for row in checks.values())
        and result["state"] == "ready"
    ):
        result["state"] = "needs attention"
    return result


def progress_path(a: Agent) -> Path:
    return directory() / f".{a.identity}.progress"


def status(a: Agent) -> dict[str, Any]:
    if a.phase in {"allocate", "install", "preset"}:
        step = a.pending
        if a.phase == "preset" and not step:
            try:
                with progress_path(a).open() as stream:
                    step = stream.readline(512).strip()
            except FileNotFoundError:
                pass
        checks = {}
        if a.phase == "preset" and a.pending:
            try:
                report = health(a)
                if report["configured"]:
                    checks = readiness(a, report)["checks"]
            except ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError:
                pass  # Keep the actionable setup instruction if the target is still offline.
        return {
            "name": a.name,
            "host": a.host,
            "state": a.phase,
            "next": step or f"Rerun fleet create to complete {a.phase}.",
            **({"checks": checks} if checks else {}),
        }
    report = health(a)
    result = readiness(a, report)
    if not report["configured"]:
        result["next"] = setup_step(a)
    elif result["state"] == "needs attention":
        result["next"] = "Inspect the reported checks and enso doctor on the target."
    return result


def run_preset(a: Agent, agents: dict[str, Agent]) -> None:
    # The preset can supply one operator-facing instruction independently of its logs.
    progress = progress_path(a)
    progress.unlink(missing_ok=True)
    a.pending = ""
    save(agents)  # Readers can see the retry while the preset is still running.
    with tempfile.TemporaryDirectory() as scratch:
        pending = Path(scratch) / "next"
        try:
            result = subprocess.run(
                [str(preset_path(a)), a.name, a.host],
                env={
                    **os.environ,
                    "ENSO_FLEET_NEXT": str(pending),
                    "ENSO_FLEET_PROGRESS": str(progress),
                },
                timeout=1800,
                stdout=2,
            )
        finally:
            progress.unlink(missing_ok=True)
        if result.returncode:
            if pending.is_file():
                with pending.open() as stream:
                    a.pending = stream.readline(512).strip()
            save(agents)
            raise ValueError(a.pending or f"preset {a.preset} exited {result.returncode}")
        a.pending = ""


def create(a: Agent, *, reconfigure: bool = False) -> dict[str, Any]:
    packages = selected(a)
    if reconfigure and not a.preset and not packages:
        raise ValueError("--reconfigure requires --preset or assigned extensions")
    with editing() as agents:
        existing = agents.get(a.name)
        if existing:
            if existing.pending.startswith("enso create "):
                raise ValueError("creation in progress. Use " + existing.pending)
            if not existing.identity or (existing.host, existing.provider, existing.preset) != (
                a.host,
                a.provider,
                a.preset,
            ):
                raise ValueError("this name has a different target or setup; inspect fleet list")
            a = existing
        else:
            check_target(agents, a)
            if a.preset:
                preset_path(a)
            a.identity = uuid.uuid4().hex
            a.phase = "allocate" if a.provider else "install"
            agents[a.name] = a
            save(agents)
        if a.phase == "allocate":
            allocate(a)
            a.phase = "install"
            save(agents)
        if a.phase == "install":
            install(a)
            a.phase = "preset" if a.preset else "configure"
            save(agents)
        verify_owner(a)
        if reconfigure and a.preset and a.phase in {"ready", "configure"}:
            a.phase = "preset"
        if a.phase == "preset":
            run_preset(a, agents)
            a.phase = "configure"
            save(agents)
        if remote(a, '[ -f "$ENSO_HOME/config.json" ] && echo yes || echo no') == "no":
            return {
                "name": a.name,
                "state": "configure",
                "next": setup_step(a),
            }
        report = health(a)
        configuring = a.phase != "ready" or reconfigure
        if configuring and packages and report["configured"]:
            provision(a, packages, report)
        if configuring and report["configured"] and not report["running"]:
            remote(
                a, "enso service start" if report["service_installed"] else "enso service install"
            )
            report = health(a)
        result = readiness(a, report)
        if result["state"] == "ready":
            a.phase = "ready"
        return result


def state(a: Agent, report: dict[str, Any]) -> str:
    if a.phase not in {"ready", "configure", "enrolled"}:
        return a.phase
    if not report["configured"]:
        return "configure"
    return "ready" if report["ready"] and report["healthy"] else "needs attention"
