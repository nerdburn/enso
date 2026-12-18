"""Inspect the phone feature without placing a call or contacting the broker."""

from __future__ import annotations

import importlib.util

import typer

from ..config import Paths
from ..phone import briefing
from .common import JSON_FLAG, echo_json, load

phone_app = typer.Typer(no_args_is_help=True, help="Voice calls through a phone broker.")


@phone_app.command()
def status(as_json: bool = JSON_FLAG) -> None:
    """Show the switch, each caller, and what a call would open with right now."""
    config = load(Paths.from_env(), as_json=as_json)
    phone = config.phone
    summary = briefing.run_summary(config)
    briefings = briefing.callers(config, summary or "")
    callers = [
        {
            "number": number,
            "name": caller.name,
            "as": caller.identity,
            "workspace": briefing.workspace_of(config, caller),
            "first_message": briefings.get(number, {}).get("first_message", ""),
            "briefing": briefings.get(number, {}).get("briefing", ""),
        }
        for number, caller in phone.callers.items()
    ]
    result = {
        "ok": True,
        "enabled": phone.enabled,
        "broker": phone.broker,
        "installed": importlib.util.find_spec("aiohttp") is not None,
        "summary": {"configured": bool(phone.summary), "ok": summary is not None},
        "record": {"configured": bool(phone.record)},
        "callers": callers,
    }
    if as_json:
        echo_json(result)
        return
    typer.echo(f"Phone: {'on' if phone.enabled else 'off'}")
    if phone.broker:
        typer.echo(f"Broker: {phone.broker}")
    if not result["installed"]:
        typer.echo("The phone extra is not installed.")
    typer.echo(f"Finished calls: {'filed by phone.record' if phone.record else 'not kept'}")
    if summary is None:
        typer.echo("The summary command failed; briefings keep the last summary it produced.")
    for entry in callers:
        typer.echo(
            f"\n{entry['number']}  {entry['name']}  as {entry['as']}"
            f"  workspace {entry['workspace'] or 'unbound'}"
        )
        if entry["first_message"]:
            typer.echo(f"Opens with: {entry['first_message']}")
            typer.echo(entry["briefing"])
