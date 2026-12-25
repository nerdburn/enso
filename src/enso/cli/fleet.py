"""Optional laptop-side fleet commands. No fleet inventory is read at import time."""

import subprocess
from typing import Any, NoReturn

import typer

from .. import fleet, maintenance
from .common import JSON_FLAG, columns, echo_json, fail

fleet_app = typer.Typer(
    no_args_is_help=True, help="Manage your optional inventory of Enso installations."
)
ERRORS = (
    ValueError,
    KeyError,
    TypeError,
    OSError,
    subprocess.SubprocessError,
    maintenance.UpdateError,
)


def error(exc: Exception, as_json: bool) -> NoReturn:
    fail([str(exc)], as_json=as_json)


def check_lines(checks: dict[str, Any]) -> list[str]:
    return [f"  {label}: {row['state']} — {row['detail']}" for label, row in checks.items()]


def show(data: dict[str, Any], as_json: bool) -> None:
    if as_json:
        echo_json(data)
    else:
        for k, v in data.items():
            if k == "checks":
                typer.echo("\n".join(check_lines(v)))
            else:
                typer.echo(f"{k}: {v}")


@fleet_app.command("init")
def init(as_json: bool = JSON_FLAG) -> None:
    """Create an empty local inventory, preserving an existing fleet."""
    try:
        show({"inventory": str(fleet.initialize() / "inventory.json")}, as_json)
    except ERRORS as exc:
        error(exc, as_json)


@fleet_app.command("add")
def add(
    name: str,
    ssh: str | None = None,
    local: bool = False,
    home: str = ".enso",
    as_json: bool = JSON_FLAG,
) -> None:
    """Enroll an existing home via --local or --ssh HOST."""
    try:
        if bool(ssh) == local or ssh == "local":
            raise ValueError("choose one of --local or --ssh HOST")
        show(fleet.add(fleet.Agent(name, ssh or "local", home)), as_json)
    except ERRORS as exc:
        error(exc, as_json)


@fleet_app.command("create")
def create(
    name: str,
    ssh: str | None = None,
    provider: str | None = None,
    preset: str = "",
    reconfigure: bool = typer.Option(
        False, help="Reapply the selected preset on its existing target."
    ),
    as_json: bool = JSON_FLAG,
) -> None:
    """Create or resume an agent on an SSH host or a new provider VM."""
    try:
        if bool(ssh) == bool(provider) or ssh == "local":
            raise ValueError("choose one of --ssh HOST or --provider exe.dev")
        agent = fleet.Agent(name, ssh or f"{name}.exe.xyz", provider=provider or "", preset=preset)
        if reconfigure and not preset:
            raise ValueError("--reconfigure requires --preset")
        show(fleet.create(agent, reconfigure=reconfigure), as_json)
    except ERRORS as exc:
        error(exc, as_json)


@fleet_app.command("list")
def list_agents(as_json: bool = JSON_FLAG) -> None:
    """List inventory entries offline."""
    try:
        agents = fleet.inventory()
    except ERRORS as exc:
        error(exc, as_json)
    rows = [
        {"name": a.name, "host": a.host, "home": a.home, "phase": a.phase} for a in agents.values()
    ]
    if as_json:
        echo_json(rows)
    else:
        typer.echo(columns([["NAME", "HOST", "HOME", "SETUP"], *[list(r.values()) for r in rows]]))


@fleet_app.command("status")
def status(name: str | None = typer.Argument(None), as_json: bool = JSON_FLAG) -> None:
    """Read current service health without enrolling or modifying agents."""
    try:
        agents = fleet.inventory()
        selected = [agents[name]] if name else list(agents.values())
    except ERRORS as exc:
        error(exc, as_json)
    rows = []
    for a in selected:
        try:
            rows.append(fleet.status(a))
        except ERRORS as exc:
            rows.append(
                {
                    "name": a.name,
                    "host": a.host,
                    "state": "unavailable",
                    "phase": a.phase,
                    "error": str(exc),
                }
            )
    if as_json:
        echo_json(rows)
    else:
        typer.echo(
            columns(
                [
                    ["NAME", "HOST", "STATE", "VERSION", "NEXT / ISSUE"],
                    *[
                        [
                            r["name"],
                            r["host"],
                            r["state"],
                            r.get("version", ""),
                            r.get("next", r.get("error", "")),
                        ]
                        for r in rows
                    ],
                ]
            )
        )
        for row in rows:
            if row.get("checks"):
                typer.echo(row["name"])
                typer.echo("\n".join(check_lines(row["checks"])))


@fleet_app.command("remove")
def remove(name: str, as_json: bool = JSON_FLAG) -> None:
    """Forget an inventory entry. The installation and its jobs keep running."""
    try:
        with fleet.editing() as agents:
            if name not in agents:
                raise ValueError(f"unknown fleet agent: {name}")
            del agents[name]
        show({"removed": name}, as_json)
    except ERRORS as exc:
        error(exc, as_json)
