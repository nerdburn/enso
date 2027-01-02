"""Operator-side selection and delivery of a pinned workflow release."""

import hashlib
import json
import os
import re
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import __version__, fleet, locks
from . import fleet_target as target


def assignment(a: fleet.Agent) -> Path:
    return fleet.directory() / "workflows" / f"{a.name}.json"


def assignments(a: fleet.Agent) -> dict[str, dict[str, str]]:
    """Bind local deployment authority to this particular inventory destination."""
    path = assignment(a)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"no workflow assignment for {a.name}")
    raw = json.loads(path.read_bytes())
    # A single project keeps the original on-disk representation.
    docs = raw["projects"] if isinstance(raw, dict) and set(raw) == {"projects"} else [raw]
    if not isinstance(docs, list):
        raise ValueError("invalid workflow assignment")
    result = {}
    for doc in docs:
        validate(a, doc)
        if doc["project"] in result:
            raise ValueError("duplicate project key for installation")
        result[doc["project"]] = doc
    if not result:
        raise ValueError("empty workflow assignment")
    return result


def validate(a: fleet.Agent, doc: dict[str, str]) -> None:
    """A saved pin must still belong to this installation."""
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


def settings(a: fleet.Agent, project: str = "") -> dict[str, str]:
    """Select exactly one target. Never guess on a shared installation."""
    docs = assignments(a)
    if project:
        if project not in docs:
            raise ValueError("unknown project, inspect fleet drift")
        return docs[project]
    if len(docs) != 1:
        raise ValueError("multiple workflows, specify --project: " + ", ".join(docs))
    return next(iter(docs.values()))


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


def request(
    a: fleet.Agent, action: str, *, project: str = "", apply: bool = False, adopt: str = ""
) -> dict[str, Any]:
    """Run the same standard-library receiver on local and SSH homes."""
    if a.phase not in ("ready", "enrolled"):
        raise ValueError("finish agent setup first")
    doc = settings(a, project)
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
    return {"name": a.name, "workspace": doc["workspace"], "project": doc["project"], **row}


def pin(agent: fleet.Agent, workspace: str, project: str, release: str) -> dict[str, str]:
    """Select a reviewed, local manifest. No writes to the target."""
    target.scope(workspace, project)
    if not fleet.NAME.fullmatch(release):
        raise ValueError("invalid workflow release name")
    root = fleet.directory() / "workflows"
    alias = root / "aliases" / release
    if alias.is_symlink() or (alias.exists() and (root / "releases" / release).exists()):
        raise ValueError("unsafe or ambiguous release alias")
    if alias.exists():
        if not alias.is_file() or alias.stat().st_size > 128:
            raise ValueError("invalid release alias")
        release = alias.read_text().strip()
        if not fleet.NAME.fullmatch(release):
            raise ValueError("invalid release alias")
    path = root / "releases" / release / "manifest.json"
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
    docs = assignments(agent) if assignment(agent).exists() else {}
    if project in docs:
        old = docs[project]
        if (old["workspace"], old["project"]) != (workspace, project):
            raise ValueError("assignment is for another project")
        if old["release"] == release and old["sha256"] != doc["sha256"]:
            raise ValueError("release changed without a version bump")
    docs[project] = doc
    fleet.maintenance.write_json(
        assignment(agent), doc if len(docs) == 1 else {"projects": list(docs.values())}
    )
    return doc


# Explicit allowlist. The wheel may contain caches or unrelated coding assets.
CODING_SCRIPTS = (
    "ci_failure.py",
    "ci_shared.py",
    "client_previews.py",
    "common.sh",
    "lore-bridge.sh",
    "merge-pr.sh",
    "merged_tickets.py",
    "notify.sh",
    "pick.py",
    "preview_db.py",
    "publish-pr.sh",
    "reconcile_merge.py",
    "refresh-branch.sh",
    "rules-review.sh",
    "shopify_theme.py",
    "signoff-route.sh",
    "signoff_sent.py",
    "slack-upload.py",
    "stage_output.py",
    "worker_health.py",
)


def prepare_coding(name: str, version: str = __version__) -> dict[str, str]:
    """Package the installed standard scripts. No private files or current pins are read."""
    if not fleet.NAME.fullmatch(name):
        raise ValueError("invalid workflow release name")
    if version not in {__version__, "0.10.1", "0.11.0"}:
        raise ValueError("unsupported coding runtime")
    return _store_release(name, version, coding_scripts())


def coding_scripts() -> dict[str, str]:
    root = Path(__file__).parent / "bundled/coding"
    scripts = {key: (root / "standard" / key).read_text(encoding="utf-8") for key in CODING_SCRIPTS}
    scripts["queue_health.py"] = (root / "queue-adapter").read_text(encoding="utf-8")
    return scripts


def prepare_queue(source: str, name: str) -> dict[str, Any]:
    """Build a private successor from an exact release without touching inventory or pins."""
    if not fleet.NAME.fullmatch(source) or not fleet.NAME.fullmatch(name):
        raise ValueError("expected two release names")
    root = fleet.directory() / "workflows"
    releases = root / "releases"
    manifest = releases / source / "manifest.json"
    if (
        not manifest.is_file()
        or manifest.is_symlink()
        or manifest.stat().st_size > 16384
        or (releases / source).is_symlink()
        or releases.is_symlink()
        or root.is_symlink()
    ):
        raise ValueError("missing or unsafe source release")
    data = package(dict(release=source, sha256=target.digest(manifest.read_bytes())))
    scripts = data["scripts"]
    if "queue_health.py" not in scripts:
        raise ValueError("source workflow does not use queue_health.py")
    scripts["queue_health.py"] = (
        Path(__file__).parent / "bundled/coding/queue-adapter"
    ).read_text()
    return {"source": source, **_store_release(name, __version__, scripts)}


def package_workflow(
    name: str, source: Path, filenames: list[str], version: str = __version__
) -> dict[str, str]:
    """Package only reviewed filenames, independent of the source's version control."""
    if not fleet.NAME.fullmatch(name):
        raise ValueError("invalid workflow release name")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("expected an exact Enso version")
    if not 1 <= len(filenames) <= 64 or len(set(filenames)) != len(filenames):
        raise ValueError("expected 1 to 64 distinct workflow scripts")
    if not source.is_dir() or source.is_symlink():
        raise ValueError("expected a workflow source directory, not a link")
    folder = source.resolve(strict=True)
    scripts = {}
    remaining = target.MAX_SIZE
    for key in sorted(filenames):
        target.filename(key)
        body = target.read(folder / key, remaining)
        if body is None:
            raise ValueError(f"missing workflow script: {key}")
        remaining -= len(body)
        scripts[key] = body.decode()
    return _store_release(name, version, scripts)


def _store_release(name: str, version: str, scripts: dict[str, str]) -> dict[str, str]:
    """Validate the captured bytes and publish the complete directory in one rename."""
    root = fleet.directory() / "workflows"
    releases = root / "releases"
    if root.is_symlink() or releases.is_symlink() or (root / "aliases").is_symlink():
        raise ValueError("unsafe workflow directory")
    files = {key: target.digest(text.encode()) for key, text in scripts.items()}
    if sum(len(text.encode()) for text in scripts.values()) > target.MAX_SIZE:
        raise ValueError("workflow exceeds the size limit")
    dest = releases / name
    receipt = dict(format=1, version=name, enso=version, files=files)
    fleet.directory().mkdir(mode=0o700, parents=True, exist_ok=True)
    root.mkdir(mode=0o700, exist_ok=True)
    releases.mkdir(mode=0o700, exist_ok=True)
    try:
        fd = locks.acquire(fleet.directory() / "inventory.lock")
    except BlockingIOError:
        raise ValueError("another fleet change is in progress") from None
    try:
        if os.path.lexists(dest) or os.path.lexists(root / "aliases" / name):
            raise ValueError("choose a new release name")
        with tempfile.TemporaryDirectory(dir=releases) as tmp:
            staging = Path(tmp)
            for key, text in scripts.items():
                target.check_script(key, text.encode())
                fleet.maintenance.write_bytes(staging / key, text.encode())
            fleet.maintenance.write_json(staging / "manifest.json", receipt)
            if (staging / "manifest.json").stat().st_size > 16384:
                raise ValueError("workflow manifest exceeds the size limit")
            staging.rename(dest)
    finally:
        os.close(fd)
    return dict(
        release=name,
        enso=version,
        sha256=target.digest((dest / "manifest.json").read_bytes()),
    )
