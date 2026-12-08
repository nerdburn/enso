"""Read a client project's Lore board and remote Enso task state from its checkout."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

import typer

from .common import JSON_FLAG, echo_json, fail

client_app = typer.Typer(no_args_is_help=True, help="Inspect the client project for this checkout.")
Row = dict[str, Any]


@dataclass(frozen=True)
class Binding:
    repo: str
    context: str
    host: str
    holder: str
    workspace: str
    project: str


def git(*args: str) -> str:
    result = subprocess.run(["git", *args], capture_output=True, text=True, timeout=5)
    return result.stdout.strip() if result.returncode == 0 else ""


def resolve() -> Binding:
    path = Path(os.environ.get("ENSO_CLIENT_REGISTRY", "~/.config/enso/clients.json")).expanduser()
    entries = json.loads(path.read_text())
    bindings = []
    if not isinstance(entries, list):
        raise ValueError(f"expected a list in {path}")
    for entry in entries:
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(field.name), str) for field in fields(Binding)
        ):
            raise ValueError(f"incomplete client mapping in {path}")
        binding = Binding(**{field.name: entry[field.name] for field in fields(Binding)})
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", binding.repo) or not all(
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value)
            for value in (binding.host, binding.context, binding.workspace, binding.project)
        ):
            raise ValueError(f"invalid client mapping in {path}")
        bindings.append(binding)
    root = git("rev-parse", "--show-toplevel")
    pointer: Path | None
    if root:
        remote = git("remote", "get-url", "origin").removesuffix("/").removesuffix(".git")
        slug = re.fullmatch(
            r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([^/]+/[^/]+)",
            remote,
            re.I,
        )
        bindings = [b for b in bindings if slug and b.repo.lower() == slug[1].lower()]
        pointer = Path(root) / "lore.json"
    else:
        pointer = next(
            (
                p / "lore.json"
                for p in (Path.cwd(), *Path.cwd().parents)
                if (p / "lore.json").is_file()
            ),
            None,
        )
        if pointer is None:
            raise ValueError("no Git checkout or Lore pointer here")
    if pointer is not None and pointer.exists():
        info = json.loads(pointer.read_text())
        if not isinstance(info, dict) or not isinstance(info.get("context"), str):
            raise ValueError(f"invalid Lore pointer in {pointer}")
        bindings = [b for b in bindings if b.context == info["context"]]
    if len(bindings) != 1:
        raise ValueError(f"expected one matching client in {path}, found {len(bindings)}")
    return bindings[0]


def read_rows(args: list[str], expected: type, warnings: list[str], source: str) -> Any:
    try:
        result = subprocess.run(
            args, text=True, capture_output=True, timeout=45, stdin=subprocess.DEVNULL
        )
        if result.returncode:
            raise ValueError(f"exit {result.returncode}")
        data = json.loads(result.stdout)
        if not isinstance(data, expected) or (
            isinstance(data, list) and any(not isinstance(row, dict) for row in data)
        ):
            raise ValueError("unexpected JSON response")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        warnings.append(f"{source} unavailable ({exc})")
        return None
    if source == "Lore" and re.search(r"cached|could not pull", result.stderr, re.I):
        warnings.append("Lore reported a cached result. Its board may have changed.")
    return data


def remote(binding: Binding, *args: str) -> list[str]:
    command = shlex.join(["task", *args, "--workspace", binding.workspace, "--json"])
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=6",
        "--",
        binding.host,
        f"~/.local/bin/enso {command}",
    ]


def select(row: Row, *keys: str) -> Row:
    return {key: row[key] for key in keys if row.get(key) is not None}


def inspect_client(key: str | None) -> Row:
    binding = resolve()
    warnings: list[str] = []
    if key and not re.fullmatch(r"[A-Z][A-Z0-9_]*-[0-9]+", key):
        raise ValueError("use a Lore ticket key such as APP-123")
    lore_args = ["show", key] if key else ["list"]
    lore = read_rows(
        ["lore", "work", *lore_args, "--context", binding.context, "--json"],
        dict if key else list,
        warnings,
        "Lore",
    )
    args = ["list", "--project", binding.project]
    if key:
        args.append("--all")
    tasks = read_rows(remote(binding, *args), list, warnings, "Enso task list")
    report: Row = {"client": asdict(binding), "warnings": warnings}
    if not key:
        report["tickets"] = (
            None
            if lore is None
            else [
                select(t, "key", "title", "priority", "status", "labels", "claim", "assignee")
                for t in lore
            ]
        )
        report["tasks"] = (
            None
            if tasks is None
            else [
                select(t, "ref", "title", "stage", "claim_run_id", "claim_actor", "attention")
                for t in tasks
            ]
        )
        return report

    report["ticket"] = lore
    details = []
    if tasks is not None:
        claimed = ((lore or {}).get("claim") or {}).get("ref")
        for task in tasks:
            if task["ref"] != claimed and task["title"].partition(":")[0] != key:
                continue
            detail = read_rows(
                remote(binding, "show", task["ref"]), dict, warnings, "Enso task detail"
            )
            if detail is None:
                details.append(select(task, "ref", "title", "stage", "claim_run_id", "attention"))
                continue
            refs = [r["value"] for r in detail.get("refs", []) if r["kind"] == "lore"]
            if refs and key not in refs:
                warnings.append(f"{task['ref']} has a conflicting Lore reference")
                continue
            details.append(
                select(
                    detail,
                    "ref",
                    "title",
                    "stage",
                    "attention",
                    "claim",
                    "refs",
                    "contract",
                    "handoff",
                    "recovery",
                    "updated_at",
                )
            )
    report["tasks"] = None if tasks is None else details
    return report


def print_task(task: Row) -> None:
    run = (task.get("claim") or {}).get("run_id") or task.get("claim_run_id") or ""
    typer.echo(f"{task['ref']}  {task['stage']}  {task['title']}  {run}".rstrip())
    actor = (task.get("claim") or {}).get("actor") or task.get("claim_actor")
    if actor:
        typer.echo(f"  Owner: {actor}")
    if task["stage"] == "blocked" and (reason := (task.get("handoff") or {}).get("message")):
        typer.echo(f"  Blocked: {reason}")
    if task.get("attention"):
        typer.echo("  Needs attention")
    for ref in task.get("refs", []):
        if ref["kind"] == "url":
            typer.echo(f"  {ref['value']}")
    if pending := (task.get("contract") or {}).get("pending"):
        typer.echo(f"  {pending}")


def display(key: str | None, as_json: bool) -> None:
    try:
        report = inspect_client(key)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        fail([str(exc)], as_json=as_json)
    if as_json:
        echo_json(report)
    else:
        client = report["client"]
        typer.echo(
            f"{client['repo']}  {client['context']}  {client['host']}  "
            f"{client['workspace']}/{client['project']}"
        )
        tickets = [report["ticket"]] if key and report.get("ticket") else report.get("tickets", [])
        if tickets and not key:
            typer.echo(f"Lore: {len(tickets)} open in rank order (showing up to 10)")
        for item in (tickets or [])[:10]:
            holder = (item.get("claim") or {}).get("holder", "")
            typer.echo(
                "  ".join(
                    filter(
                        None,
                        [
                            item["key"],
                            item.get("priority"),
                            item.get("status"),
                            item["title"],
                            holder,
                        ],
                    )
                )
            )
        if report["tasks"] is not None:
            typer.echo(f"Enso: {len(report['tasks'])} matching workflow tasks")
        for task in report["tasks"] or []:
            print_task(task)
        if key and report["tasks"] == []:
            typer.echo("No matching Enso task found.")
        for warning in report["warnings"]:
            typer.echo(warning, err=True)
    if report["tasks"] is None and report.get("ticket" if key else "tickets") is None:
        raise typer.Exit(1)


@client_app.command("status")
def status(as_json: bool = JSON_FLAG) -> None:
    """Show open Lore tickets in rank order and the VM's current workflow stages."""
    display(None, as_json)


@client_app.command("ticket")
def ticket(key: str, as_json: bool = JSON_FLAG) -> None:
    """Show a Lore ticket and its matching Enso workflow tasks, including completed work."""
    display(key.upper(), as_json)
