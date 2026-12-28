"""Operator-side selection and delivery of a pinned workflow release."""

import hashlib
import json
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

from . import fleet
from . import fleet_target as target


def assignment(a: fleet.Agent) -> Path:
    return fleet.directory() / "workflows" / f"{a.name}.json"


def settings(a: fleet.Agent) -> dict[str, str]:
    """Bind local deployment authority to this particular inventory destination."""
    path = assignment(a)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"no workflow assignment for {a.name}")
    doc = json.loads(path.read_bytes())
    fields = {"host", "home", "workspace", "project", "release", "sha256"}
    if (
        not isinstance(doc, dict)
        or set(doc) != fields
        or not all(isinstance(v, str) for v in doc.values())
    ):
        raise ValueError("invalid workflow assignment")
    if (doc["host"], doc["home"]) != (a.host, a.home):
        raise ValueError("workflow assignment belongs to another installation")
    if not fleet.NAME.fullmatch(doc["release"]) or not re.fullmatch("[a-f0-9]{64}", doc["sha256"]):
        raise ValueError("invalid release name or digest")
    target.scope(doc["workspace"], doc["project"])
    return doc


def package(doc: dict[str, str]) -> dict[str, Any]:
    """Read only explicitly listed scripts. Never archive the surrounding checkout."""
    root = fleet.directory() / "workflows" / "releases" / doc["release"]
    manifest = root / "manifest.json"
    if root.is_symlink() or manifest.is_symlink() or not manifest.is_file():
        raise ValueError("missing or unsafe workflow manifest")
    raw = manifest.read_bytes()
    if target.digest(raw) != doc["sha256"]:
        raise ValueError("workflow manifest does not match the assigned digest")
    data = json.loads(raw)
    if not isinstance(data, dict) or set(data) != {"format", "version", "enso", "files"}:
        raise ValueError("invalid workflow manifest")
    if type(data["format"]) is not int or data["format"] != 1 or data["version"] != doc["release"]:
        raise ValueError("unexpected workflow version or format")
    if not isinstance(data["enso"], str) or not re.fullmatch(r"\d+\.\d+\.\d+", data["enso"]):
        raise ValueError("expected an exact Enso version")
    files = data["files"]
    if not isinstance(files, dict) or not 1 <= len(files) <= 64:
        raise ValueError("expected 1 to 64 workflow scripts")
    scripts = {}
    size = 0
    for name, expected in files.items():
        target.filename(name)
        path = root / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > target.MAX_SIZE:
            raise ValueError(f"missing, oversized or unsafe workflow script: {name}")
        body = path.read_bytes()
        size += len(body)
        if size > target.MAX_SIZE or hashlib.sha256(body).hexdigest() != expected:
            raise ValueError(f"release size limit or checksum failed: {name}")
        scripts[name] = body.decode()
    return {"version": data["version"], "enso": data["enso"], "scripts": scripts}


def request(a: fleet.Agent, action: str, *, apply: bool = False, adopt: str = "") -> dict[str, Any]:
    """Run the same standard-library receiver on local and SSH homes."""
    if a.phase not in ("ready", "enrolled"):
        raise ValueError("finish agent setup first")
    doc = settings(a)
    if a.identity:
        fleet.verify_owner(a)
    release = {} if action == "rollback" else package(doc)
    packet = dict(
        action=action,
        apply=apply,
        adopt=adopt,
        release=release,
        workspace=doc["workspace"],
        project=doc["project"],
        home=a.home,
        host=a.host,
    )
    command = ["python3", "-I", "-B", "-c", Path(target.__file__).read_text()]
    if a.host != "local":
        command = [*fleet.ssh(a.host), shlex.join(command)]
    result = subprocess.run(
        command, input=json.dumps(packet), text=True, capture_output=True, timeout=150
    )
    if result.returncode or len(result.stdout) > 131072:
        raise ValueError(f"{a.name}: workflow receiver unavailable, check drift before retrying")
    row = json.loads(result.stdout)
    if not isinstance(row, dict) or "error" in row:
        raise ValueError(row.get("error") if isinstance(row, dict) else "invalid workflow response")
    return {"name": a.name, **row}


def pin(agent: fleet.Agent, workspace: str, project: str, release: str) -> dict[str, str]:
    """Select a reviewed, local manifest. No writes to the target."""
    target.scope(workspace, project)
    if not fleet.NAME.fullmatch(release):
        raise ValueError("invalid workflow release name")
    path = fleet.directory() / "workflows" / "releases" / release / "manifest.json"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
        raise ValueError("missing or unsafe release manifest")
    doc = dict(
        host=agent.host,
        home=agent.home,
        workspace=workspace,
        project=project,
        release=release,
        sha256=target.digest(path.read_bytes()),
    )
    package(doc)
    if assignment(agent).exists():
        old = settings(agent)
        if (old["workspace"], old["project"]) != (workspace, project):
            raise ValueError("assignment is for another project")
        if old["release"] == release and old["sha256"] != doc["sha256"]:
            raise ValueError("release changed without a version bump")
    fleet.maintenance.write_json(assignment(agent), doc)
    return doc
