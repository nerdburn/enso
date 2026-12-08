"""Operator-side local worktrees and recoverable VM execution claims."""

from __future__ import annotations

import fcntl
import getpass
import json
import os
import re
import shlex
import socket
import subprocess
import uuid
from pathlib import Path
from typing import Any

import typer

from .. import client_handoff
from .client import Binding, git, read_rows, resolve
from .client import client_app as client_app
from .common import JSON_FLAG, echo_json, fail


def command(args: list[str], *, stdin: str = "", cwd: Path | None = None) -> str:
    result = subprocess.run(
        args,
        input=stdin,
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=180,
        env={
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=6",
        },
    )
    if result.returncode:
        error = result.stderr.strip().splitlines()
        raise ValueError(error[-1] if error else f"{args[0]} exited {result.returncode}")
    return result.stdout.strip()


def request(
    binding: Binding, action: str, key: str, lease: str, revision: str = ""
) -> dict[str, Any]:
    actor = f"local:{getpass.getuser()}@{socket.gethostname()}"
    expected_ref = ""
    if action == "take":
        warnings: list[str] = []
        ticket = read_rows(
            ["lore", "work", "show", key, "--context", binding.context, "--json"],
            dict,
            warnings,
            "Lore",
        )
        claim = (ticket or {}).get("claim") or {}
        if warnings or not claim.get("ref") or ticket.get("state") == "closed":
            raise ValueError("take needs a current open Lore ticket with its VM task claim")
        if claim.get("holder") != binding.holder:
            raise ValueError("this Lore ticket is held by another owner")
        expected_ref = claim["ref"]
    args = [
        action,
        binding.workspace,
        binding.project,
        key,
        lease,
        actor,
        revision,
        binding.repo,
        expected_ref,
    ]
    home = f'"$HOME/{binding.enso_home}"'
    prefix = f"ENSO_HOME={home} " if binding.enso_home != ".enso" else ""
    remote = f"{prefix}{home}/runtime/current/bin/python -I - " + shlex.join(args)
    source = Path(client_handoff.__file__).read_text()
    return dict(
        json.loads(
            command(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=6",
                    "--",
                    binding.host,
                    remote,
                ],
                stdin=source,
            )
        )
    )


def save(path: Path, record: dict[str, Any]) -> None:
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(record))
    tmp.replace(path)


def local_revision(record: dict[str, Any], tree: Path, root: str, action: str) -> str:
    revision = record["head"]
    if tree.exists():
        if command(["git", "rev-parse", "--show-toplevel"], cwd=tree) != str(tree.resolve()):
            raise ValueError("the local handoff worktree was replaced")
        if (
            Path(
                command(
                    ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=tree
                )
            ).resolve()
            != Path(root).resolve()
        ):
            raise ValueError("the handoff worktree belongs to another repository")
        if command(["git", "branch", "--show-current"], cwd=tree) != record["local_branch"]:
            raise ValueError("the local handoff worktree is on a different branch")
        if action == "return" and command(["git", "status", "--porcelain"], cwd=tree):
            raise ValueError(f"commit the working files in {tree} before returning")
        revision = command(["git", "rev-parse", "HEAD"], cwd=tree)
    return str(revision)


def return_work(
    record: dict[str, Any], binding: Binding, key: str, revision: str, receipt: Path
) -> None:
    tree = Path(record["worktree"])
    lease = record["lease"]
    if not tree.exists() and record.get("prepared"):
        raise ValueError("the local handoff worktree is missing; restore it before returning")
    source = f"{binding.host}:{record['path']}"
    if record.get("returning") and revision != record["returning"]:
        raise ValueError("a different revision is already being returned")
    if not record.get("returning"):
        if revision != record["head"]:
            command(["git", "merge-base", "--is-ancestor", record["head"], revision])
            command(["git", "push", source, f"{revision}:refs/enso/client/{lease}"])
        record["returning"] = revision
        save(receipt, record)
    record.update(request(binding, "return", key, lease, revision), returned=True)


def handoff(action: str, key: str, context: str | None) -> dict[str, Any]:
    key = key.upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*-[0-9]+", key):
        raise ValueError("use a Lore ticket key such as APP-123")
    (binding,) = resolve(context, handoff=True)
    root = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    if not root:
        raise ValueError("open the client Git checkout to transfer a ticket")
    state = Path(root) / "enso-client" / binding.project
    state.mkdir(parents=True, exist_ok=True)
    receipt = state / f"{key}.json"
    with (state / f"{key}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if receipt.exists():
            record = json.loads(receipt.read_text())
            if (
                record["host"] != binding.host
                or record["workspace"] != binding.workspace
                or record["repo"].lower() != binding.repo.lower()
            ):
                raise ValueError("the checkout's mapping changed since this handoff")
        else:
            record = {}
        if action == "take" and (not record or record.get("returned")):
            lease = "local-" + uuid.uuid4().hex
            record = {
                "lease": lease,
                "local_branch": f"client/{key}-{lease[6:14]}",
                "host": binding.host,
                "workspace": binding.workspace,
                "repo": binding.repo,
                "worktree": str(Path.home() / ".local/share/enso/client-worktrees" / lease / key),
            }
            save(receipt, record)
        if not record:
            raise ValueError("this checkout has no handoff for that ticket")
        if record.get("returned"):
            return dict(record)
        lease = record["lease"]
        tree = Path(record["worktree"])
        if action == "take":
            vm = request(binding, "take", key, lease)
            record.update(vm)
            save(receipt, record)
            tree.parent.mkdir(parents=True, exist_ok=True)
            if not tree.exists():
                source = f"{binding.host}:{vm['path']}"
                command(["git", "fetch", "--no-tags", source, f"refs/heads/{vm['branch']}"])
                command(
                    [
                        "git",
                        "worktree",
                        "add",
                        "-b",
                        record["local_branch"],
                        str(tree),
                        vm["head"],
                    ]
                )
        if not record.get("path"):
            raise ValueError("take has not completed; repeat take to recover the VM receipt")
        # An interrupted local checkout can return the original revision to free the VM.
        revision = local_revision(record, tree, root, action)
        if action == "return":
            return_work(record, binding, key, revision, receipt)
        else:
            record["prepared"] = True
        save(receipt, record)
        return dict(record)


def transfer_cli(action: str, key: str, context: str | None, as_json: bool) -> None:
    try:
        record = handoff(action, key, context)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        fail([str(exc)], as_json=as_json)
    if as_json:
        echo_json(record)
    else:
        typer.echo(f"{record['key']} ({record['ref']})  {record['head']}")
        typer.echo(
            f"{'Returned to the VM' if record.get('returned') else 'Local worktree'}"
            f"  {record['worktree']}"
        )


@client_app.command("take")
def take(key: str, as_json: bool = JSON_FLAG, context: str | None = None) -> None:
    """Reserve an idle workflow task and check out its exact VM branch locally."""
    transfer_cli("take", key, context, as_json)


@client_app.command("return")
def return_ticket(key: str, as_json: bool = JSON_FLAG, context: str | None = None) -> None:
    """Fast-forward the VM task to local commits and release this checkout's claim."""
    transfer_cli("return", key, context, as_json)
