"""Explicit, local extension lifecycle and hosted workflow events."""

import json
import os
from pathlib import Path
from typing import Any

import typer

from .. import extensions
from ..config import Paths
from ..transports.connection import PairingError
from .common import JSON_FLAG, InputError, echo_json, fail, read_input, run

extension_app = typer.Typer(no_args_is_help=True, help="Manage trusted local extension packages.")


def _show(value: dict[str, Any], as_json: bool) -> None:
    if as_json:
        echo_json(value)
    else:
        typer.echo(json.dumps(value, indent=2))


@extension_app.command()
def inspect(source: Path, as_json: bool = JSON_FLAG) -> None:
    """Validate a local package without running or installing it."""
    try:
        package = extensions.inspect(source)
    except extensions.ERRORS as exc:
        fail([str(exc)], as_json=as_json)
    _show(
        {
            "name": package.name,
            "digest": package.digest,
            "events": [hook["event"] for hook in package.manifest.get("hooks", [])],
            "services": list(package.manifest.get("services", {})),
        },
        as_json,
    )


@extension_app.command()
def install(source: Path, expect_digest: str | None = None, as_json: bool = JSON_FLAG) -> None:
    """Install a reviewed directory with the receiver stopped."""
    try:
        name = extensions.install(Paths.from_env(), source, expect_digest=expect_digest)
    except (*extensions.ERRORS, PairingError) as exc:
        fail([str(exc)], as_json=as_json)
    _show({"installed": name}, as_json)


@extension_app.command()
def remove(name: str, as_json: bool = JSON_FLAG) -> None:
    """Remove an installed package and its unchanged workspace content."""
    try:
        extensions.remove(Paths.from_env(), name)
    except (*extensions.ERRORS, PairingError) as exc:
        fail([str(exc)], as_json=as_json)
    _show({"removed": name}, as_json)


@extension_app.command()
def status(as_json: bool = JSON_FLAG) -> None:
    """Check manifests, file drift and service state without invoking any commands."""
    entries = extensions.status(Paths.from_env())
    ok = not any("error" in row for row in entries)
    _show({"ok": ok, "extensions": entries}, as_json)
    if not ok:
        raise typer.Exit(1)


@extension_app.command()
def check(name: str, as_json: bool = JSON_FLAG) -> None:
    """Run the extension's optional health command."""
    run(extensions.check(Paths.from_env(), name), as_json=as_json)
    _show({"ok": True, "name": name}, as_json)


@extension_app.command()
def emit(
    event: str,
    project: str = typer.Option(...),
    stage: str = typer.Option(...),
    task: str = "",
    data: str | None = typer.Option(None, help="JSON file or - for stdin."),
    as_json: bool = JSON_FLAG,
) -> None:
    """Run matching hooks for a trusted workflow. A refusal exits nonzero."""
    try:
        payload = json.loads(read_input(data, limit=65536)) if data else {}
        if not isinstance(payload, dict):
            raise ValueError("event data must be a JSON object")
    except (InputError, ValueError, OSError) as exc:
        fail([str(exc)], as_json=as_json)
    reason = run(
        extensions.emit(
            Paths.from_env(), event, project=project, stage=stage, task=task, data=payload
        ),
        as_json=as_json,
    )
    if reason:
        fail([reason], as_json=as_json)
    if event == "before-merge" and (run_id := os.environ.get("ENSO_IOS_MERGE")):
        from .. import ios_gate

        try:
            ios_gate.before_merge(Paths.from_env(), project, task, run_id, payload)
        except ios_gate.EvidenceError as exc:
            fail([str(exc)], as_json=as_json)
    _show({"ok": True, "event": event}, as_json)
