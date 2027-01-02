"""One agent creation command, optionally attaching to an operator inventory."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import typer

from .. import creation, extensions, maintenance, provision, service
from ..config import ConfigError, Paths
from ..creation import Data
from ..creation_target import fresh, receive
from .common import JSON_FLAG, echo_json, fail

ERRORS = (
    *extensions.ERRORS,
    TypeError,
    KeyError,
    ConfigError,
    subprocess.SubprocessError,
    service.ServiceError,
)


def receiver() -> None:
    """Internal SSH receiver. Never include submitted credentials in errors."""
    try:
        raw = sys.stdin.buffer.read(524289)
        if len(raw) > 524288:
            raise ValueError("creation request too large")
        echo_json(receive(Paths.from_env(), json.loads(raw, object_pairs_hook=creation.unique)))
    except ERRORS:
        fail(["target configuration failed"], as_json=True)


def _settings(
    name: str,
    attached: bool,
    file: Path | None,
    template: str | None,
    destination: Data,
    install: bool,
    interactive: bool,
) -> Data:
    if file is None:
        candidate = creation.operator_root() / "agents" / (name + ".json")
        if os.path.lexists(candidate):
            file = candidate
    if (
        attached
        and not destination
        and not creation.options(True).get("destination")
        and interactive
    ):
        choice = typer.prompt("Destination (local, ssh or exe.dev)")
        if choice == "ssh":
            destination = {"ssh": typer.prompt("SSH host")}
        elif choice == "local":
            destination = {"local": True}
        else:
            destination = {"provider": choice}
    return dict(
        file=str(file.absolute()) if file else None,
        template=template,
        destination=destination,
        service=install,
    )


def _plan(
    name: str, attached: bool, settings: Data, interactive: bool, identity: str
) -> creation.Plan:
    raw = creation.read(Path(settings["file"])) if settings["file"] else {}
    if settings["template"]:
        raw["template"] = settings["template"]
    if settings.get("owner"):
        raw.setdefault("chat", {})["owner"] = settings["owner"]
    defaults = creation.options(attached)
    if interactive and not identity:
        if not raw.get("chat", {}).get("owner") and not defaults.get("chat", {}).get("owner"):
            settings["owner"] = typer.prompt("Owner chat user ID")
            raw.setdefault("chat", {})["owner"] = settings["owner"]
        template = raw.get("template", defaults.get("template"))
        shopify = template in ("shopify-coding", creation.SHOPIFY)
        if (
            (template == "coding@1" or shopify)
            and not raw.get("workspaces")
            and not defaults.get("workspaces")
        ):
            key = typer.prompt("Project key").upper()
            project: Data = dict(
                workflow=creation.SHOPIFY if shopify else "coding@1",
                repository=typer.prompt("GitHub owner/repo"),
                base=typer.prompt("Base branch", default="main" if shopify else "develop"),
            )
            if shopify:
                project["settings"] = {
                    "shopifyStore": typer.prompt("Shopify store (.myshopify.com)")
                }
            else:
                project["checks"] = {"tests": typer.prompt("Test command")}
            settings["guided"] = dict(
                team=dict(
                    channels=[typer.prompt("Slack project channel ID")], projects={key: project}
                )
            )
    if settings.get("guided"):
        raw["workspaces"] = settings["guided"]
    return creation.resolve(name, attached, settings["destination"], raw, identity=identity)


def _credentials(plan: creation.Plan, interactive: bool) -> Data:
    result = {}
    for field, key in creation.inputs(plan.spec["chat"]).items():
        value = os.environ.get(key)
        if not value and interactive:
            value = typer.prompt(key, hide_input=True)
        if not value:
            raise ValueError("missing credential reference " + key)
        result[field] = value
    return result


def _authorize(preview: Data, reviewed: Path | None, as_json: bool) -> None:
    if reviewed:
        if maintenance.read_json(reviewed) != preview:
            raise ValueError("reviewed preview differs. Generate a fresh dry run")
        return
    if as_json or not sys.stdin.isatty():
        raise ValueError("use --dry-run --json then --reviewed FILE for noninteractive creation")
    echo_json(preview)
    typer.echo("Bound channels share workspace tool access. Projects start paused.")
    typer.confirm(
        "Allocate a billable VM and apply?" if preview["billable"] else "Create this installation?",
        abort=True,
    )


DEFINITION = typer.Option(None, "--file", help="Private version 1 agent definition.")
REVIEWED = typer.Option(None, help="Apply the exact reviewed --dry-run --json file.")


def create(
    name: str,
    fleet: bool = typer.Option(
        False, "--fleet", help="Attach to the selected fleet and use its defaults."
    ),
    file: Path | None = DEFINITION,
    template: str | None = None,
    provider: str | None = typer.Option(None, help="VM provider (exe.dev)."),
    ssh: str | None = None,
    local: bool = typer.Option(False, "--local"),
    service_install: bool = typer.Option(True, "--service/--no-service"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview only, with no target changes."),
    reviewed: Path | None = REVIEWED,
    resume: bool = typer.Option(False, "--resume", help="Continue the approved creation by name."),
    as_json: bool = JSON_FLAG,
) -> None:
    """Create one agent locally, over SSH or on a new VM."""
    try:
        path = provision.record(name, fleet)
        state = maintenance.read_json(path)
        dest = {
            k: v
            for k, v in {"ssh": ssh, "provider": provider, "local": local or None}.items()
            if v is not None
        }
        interactive = not (as_json or dry_run or reviewed) and sys.stdin.isatty()
        if resume:
            if not state or file or template or dest or reviewed or dry_run:
                raise ValueError("resume needs an existing creation and no new options")
            if state["phase"] == "done":
                echo_json(state["result"])
                return
            settings = state["settings"]
        else:
            if state and not dry_run:
                raise ValueError("creation exists. Use --resume")
            settings = _settings(name, fleet, file, template, dest, service_install, interactive)
        plan = _plan(name, fleet, settings, interactive, state.get("identity", ""))
        preview = plan.preview() | {"service": settings["service"]}
        if dry_run:
            if reviewed:
                raise ValueError("choose preview or apply")
            echo_json(preview)
            return
        if not plan.spec["chat"].get("owner"):
            raise ValueError("set chat.owner to the owner's chat ID")
        if not resume:
            if plan.agent.host == "local" and not fresh(Paths.from_env()):
                raise ValueError("existing home. Use fleet add for enrollment")
            _authorize(preview, reviewed, as_json)
        credentials = (
            _credentials(plan, interactive)
            if state.get("phase") not in ("finish", "attach")
            else {}
        )
        echo_json(provision.apply(plan, settings, credentials, resume=resume))
    except (
        TypeError,
        KeyError,
        AttributeError,
        ConfigError,
        subprocess.SubprocessError,
        RecursionError,
    ):
        fail(
            ["invalid input or incomplete setup. Check the private definition and target"],
            as_json=as_json,
        )
    except ERRORS as exc:
        fail([str(exc)], as_json=as_json)
