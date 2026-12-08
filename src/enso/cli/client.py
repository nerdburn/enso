"""Read a client project's Lore board and remote Enso task state from its checkout."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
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
    workspace: str
    project: str = ""
    holder: str = ""
    related_repos: tuple[str, ...] = ()
    enso_home: str = ".enso"

    @classmethod
    def from_entry(cls, entry: Row) -> Binding:
        aliases = entry.get("related_repos", [])
        if not isinstance(aliases, list):
            raise ValueError("related_repos must be a list")
        names = [entry.get("repo"), *aliases]
        if not all(
            isinstance(name, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", name) for name in names
        ):
            raise ValueError("invalid GitHub repository in registry")
        for field in ("host", "context", "workspace"):
            if not isinstance(entry.get(field), str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]*", entry[field]
            ):
                raise ValueError(f"invalid {field} in registry")
        project = entry.get("project", "")
        holder = entry.get("holder", "")
        home = entry.get("enso_home", ".enso")
        if not isinstance(project, str) or not re.fullmatch(
            r"(?:[A-Za-z0-9][A-Za-z0-9_-]*)?", project
        ):
            raise ValueError("invalid Enso project in registry")
        if not isinstance(holder, str) or (holder and not project):
            raise ValueError("a handoff holder needs an Enso project")
        if not isinstance(home, str) or not re.fullmatch(r"\.[A-Za-z0-9][A-Za-z0-9_.-]*", home):
            raise ValueError("enso_home must name a directory directly under the SSH user's home")
        return cls(
            entry["repo"],
            entry["context"],
            entry["host"],
            entry["workspace"],
            project,
            holder,
            tuple(aliases),
            home,
        )


def git(*args: str) -> str:
    result = subprocess.run(["git", *args], capture_output=True, text=True, timeout=5)
    return result.stdout.strip() if result.returncode == 0 else ""


def resolve(context: str | None = None, *, handoff: bool = False) -> list[Binding]:
    path = Path(os.environ.get("ENSO_CLIENT_REGISTRY", "~/.config/enso/clients.json")).expanduser()
    entries = json.loads(path.read_text())
    bindings = []
    if not isinstance(entries, list):
        raise ValueError(f"expected a list in {path}")
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"invalid client mapping in {path}")
        bindings.append(Binding.from_entry(entry))
    root = git("rev-parse", "--show-toplevel")
    pointer: Path | None
    if root:
        remote = git("remote", "get-url", "origin").removesuffix("/").removesuffix(".git")
        slug = re.fullmatch(
            r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([^/]+/[^/]+)",
            remote,
            re.I,
        )
        origin = slug[1].lower() if slug else ""
        bindings = [
            b for b in bindings if origin in {r.lower() for r in (b.repo, *b.related_repos)}
        ]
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
    if context:
        bindings = [b for b in bindings if b.context == context]
    if not bindings:
        raise ValueError(f"no matching client in {path} for this checkout and Lore context")
    if handoff:
        if not root:
            raise ValueError("open the owning Git checkout to transfer a ticket")
        bindings = [b for b in bindings if b.repo.lower() == origin and b.holder]
        if not bindings:
            raise ValueError("this checkout supports status only for the selected project")
        if len(bindings) > 1:
            raise ValueError(
                "select a Lore project with --context: " + ", ".join(b.context for b in bindings)
            )
    return bindings


def read_rows(args: list[str], expected: type, warnings: list[str], source: str) -> Any:
    try:
        result = subprocess.run(
            args, text=True, capture_output=True, timeout=45, stdin=subprocess.DEVNULL
        )
        if (
            result.returncode == 1
            and args[:3] == ["lore", "work", "show"]
            and result.stderr.strip() == f"work: no item {args[3]}"
        ):
            warnings.append(f"No Lore ticket {args[3]} in this project.")
            return None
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


def workflow_tasks(
    binding: Binding, key: str | None, lore: Any, warnings: list[str]
) -> list[Row] | None:
    args = ["list", "--project", binding.project]
    if key:
        args.append("--all")
    tasks = (
        read_rows(remote(binding, *args), list, warnings, "Enso task list")
        if binding.project
        else None
    )
    if not key:
        return (
            None
            if tasks is None
            else [
                select(t, "ref", "title", "stage", "claim_run_id", "claim_actor", "attention")
                for t in tasks
            ]
        )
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
    return None if tasks is None else details


def inspect_project(bindings: list[Binding], key: str | None) -> Row:
    warnings: list[str] = []
    context = bindings[0].context
    args = ["show", key] if key else ["list"]
    lore = read_rows(
        ["lore", "work", *args, "--context", context, "--json"],
        dict if key else list,
        warnings,
        "Lore",
    )
    report: Row = {"context": context, "warnings": warnings}
    if key:
        report["ticket"] = lore
    else:
        report["tickets"] = (
            None
            if lore is None
            else [
                select(t, "key", "title", "priority", "status", "labels", "claim", "assignee")
                for t in lore
            ]
        )
    workflows = []
    for binding in bindings:
        problems: list[str] = []
        rows = workflow_tasks(binding, key, lore, problems)
        workflows.append({"client": asdict(binding), "tasks": rows})
        warnings.extend(f"{binding.project}: {problem}" for problem in problems)
    if len(workflows) == 1:
        report.update(workflows[0])
    else:
        report["workflows"] = workflows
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


def print_report(report: Row, key: str | None) -> None:
    typer.echo(report["context"])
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
    for workflow in report.get("workflows", [report]):
        client = workflow["client"]
        typer.echo(f"{client['repo']}  {client['host']}  {client['workspace']}/{client['project']}")
        if not client["project"]:
            typer.echo("Lore board only; no Enso task project configured.")
        elif key and workflow["tasks"] == []:
            typer.echo("No matching Enso task found.")
        elif workflow["tasks"] is not None:
            typer.echo(f"Enso: {len(workflow['tasks'])} matching workflow tasks")
        for task in workflow["tasks"] or []:
            print_task(task)
    for warning in report["warnings"]:
        typer.echo(warning, err=True)


def display(key: str | None, context: str | None, as_json: bool) -> None:
    try:
        bindings = resolve(context)
        if key and not re.fullmatch(r"[A-Z][A-Z0-9_]*-[0-9]+", key):
            raise ValueError("use a Lore ticket key such as APP-123")
        groups: dict[str, list[Binding]] = {}
        for binding in bindings:
            groups.setdefault(binding.context, []).append(binding)
        if len(groups) == 1:
            reports = [inspect_project(bindings, key)]
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(groups))) as pool:
                futures = [pool.submit(inspect_project, group, key) for group in groups.values()]
                reports = [future.result() for future in futures]
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        fail([str(exc)], as_json=as_json)
    if as_json:
        echo_json(reports[0] if len(reports) == 1 else {"projects": reports})
    else:
        for i, report in enumerate(reports):
            if i:
                typer.echo()
            print_report(report, key)
    if all(
        r.get("ticket" if key else "tickets") is None
        and all(w["tasks"] is None for w in r.get("workflows", [r]))
        for r in reports
    ):
        raise typer.Exit(1)


@client_app.command("status")
def status(as_json: bool = JSON_FLAG, context: str | None = None) -> None:
    """Show open Lore tickets in rank order and the VM's current workflow stages."""
    display(None, context, as_json)


@client_app.command("ticket")
def ticket(key: str, as_json: bool = JSON_FLAG, context: str | None = None) -> None:
    """Show a Lore ticket and its matching Enso workflow tasks, including completed work."""
    display(key.upper(), context, as_json)
