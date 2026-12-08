"""Client discovery, degraded reads and a two-checkout handoff across the CLI boundary."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from conftest import commit_file, edit_project, git
from typer.testing import CliRunner

from enso import tasks, worktrees
from enso.cli import app
from enso.config import Config, Paths, load_config

BINDING = dict(
    repo="example/app",
    context="lore-app",
    host="agent.example.org",
    workspace="default",
    project="EN",
    holder="enso:app",
)


def executable(path: Path, source: str) -> None:
    path.write_text("#!/bin/sh\n" + source)
    path.chmod(0o755)


def registry(tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registry_file = tmp / "registry.json"
    registry_file.write_text(json.dumps([BINDING]))
    monkeypatch.setenv("ENSO_CLIENT_REGISTRY", str(registry_file))
    monkeypatch.setenv("PATH", str(tmp) + os.pathsep + os.environ["PATH"])


def test_status_partial_and_mismatched_pointer(tmp_path, repo, monkeypatch):
    registry(tmp_path, monkeypatch)
    git(repo, "remote", "add", "origin", "git@github.com:example/app.git")
    executable(tmp_path / "lore", """echo '[{"key":"APP-2","title":"Example","status":"todo"}]'""")
    executable(tmp_path / "ssh", "exit 255")
    monkeypatch.chdir(repo)
    cli = CliRunner()
    result = cli.invoke(app, ["client", "status", "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["tasks"] is None and report["tickets"][0]["key"] == "APP-2"
    assert "Enso task list unavailable" in report["warnings"][0]
    (repo / "lore.json").write_text('{"context":"different"}')
    assert cli.invoke(app, ["client", "status"]).exit_code == 1


def test_take_return_disposable_worktrees(
    enso_home: Paths,
    project_config: Config,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    registry(tmp_path, monkeypatch)
    edit_project(enso_home, repo=str(repo), stages=["build", "review", "signoff:human"])
    config = load_config(enso_home)
    task = tasks.create(
        enso_home,
        config,
        "EN",
        "APP-42: fix menu",
        unique_refs=[("lore", "APP-42")],
        actor="operator",
    )
    git(repo, "remote", "add", "origin", "https://github.com/example/app.git")
    vm = worktrees.prepare(enso_home, config.projects["EN"], task.ref)
    unpublished = commit_file(vm.path, "vm.txt", "unpublished", "agent work")
    local = tmp_path / "operator"
    git(tmp_path, "clone", str(repo), str(local))
    git(local, "remote", "set-url", "origin", "git@github.com:example/app.git")
    executable(tmp_path / "lore", """echo '{"claim":{"ref":"EN-001","holder":"enso:app"}}'""")
    # Native git fetch/push use SSH too. Run the same remote commands on this machine.
    python = Path.home() / ".enso/runtime/current/bin/python"
    python.parent.mkdir(parents=True)
    # Use the test venv itself so Python finds its installed Enso package in isolated mode.
    executable(python, f'exec "{sys.executable}" "$@"')
    executable(tmp_path / "ssh", 'for arg do last="$arg"; done\nexec /bin/sh -c "$last"')
    monkeypatch.chdir(local)
    cli = CliRunner()

    def call(action):
        return cli.invoke(app, ["client", action, "APP-42", "--json"])

    worker = Path.home() / ".local/bin/enso-worker"
    worker.parent.mkdir(parents=True)
    executable(worker, 'echo "w-en-001-build-pending running"')
    assert call("take").exit_code == 1
    assert tasks.get(enso_home, task.ref).claim_run_id is None
    executable(worker, "exit 0")
    (vm.path / "unsaved").write_text("still on VM")
    assert call("take").exit_code == 1
    assert (vm.path / "unsaved").read_text() == "still on VM"
    (vm.path / "unsaved").unlink()
    first = call("take")
    assert first.exit_code == 0, first.output
    taken = json.loads(first.stdout)
    tree = Path(taken["worktree"])
    assert git(tree, "rev-parse", "HEAD").strip() == unpublished
    assert tasks.take(enso_home, config, "EN", "build", run_id="other", actor="job:test") is None
    assert json.loads(call("take").stdout)["lease"] == taken["lease"]
    (tree / "edit.txt").write_text("working")
    assert call("return").exit_code == 1
    assert tasks.get(enso_home, task.ref).claim_run_id == taken["lease"]
    sha = commit_file(tree, "edit.txt", "fixed", "operator fix")
    returned = call("return")
    assert returned.exit_code == 0, returned.output
    assert json.loads(returned.stdout)["head"] == sha
    assert git(vm.path, "rev-parse", "HEAD").strip() == sha
    assert tasks.get(enso_home, task.ref).claim_run_id is None
    assert tasks.get(enso_home, task.ref).stage == "build"
    assert call("return").exit_code == 0
    assert git(local, "branch", "--show-current").strip() == "main"


def test_shared_checkout_and_owning_repo_handoff(tmp_path, repo, monkeypatch):
    from enso.cli.client import resolve

    registry(tmp_path, monkeypatch)
    entries = []
    for context in ("lore-one", "lore-two"):
        for side, other in (("api", "web"), ("web", "api")):
            entries.append(
                {
                    **BINDING,
                    "repo": f"example/{side}",
                    "context": context,
                    "project": f"{context[-3:].upper()}{side.upper()}",
                    "related_repos": [f"example/{other}", "example/docs"],
                }
            )
    (tmp_path / "registry.json").write_text(json.dumps(entries))
    git(repo, "remote", "add", "origin", "https://github.com/example/web.git")
    monkeypatch.chdir(repo)
    executable(tmp_path / "lore", 'echo "$*" >> "$HOME/lore-calls"; echo "[]"')
    executable(tmp_path / "ssh", 'echo "[]"')
    monkeypatch.setenv("HOME", str(tmp_path))
    cli = CliRunner()
    reports = json.loads(cli.invoke(app, ["client", "status", "--json"]).stdout)["projects"]
    assert [r["context"] for r in reports] == ["lore-one", "lore-two"]
    assert [len(r["workflows"]) for r in reports] == [2, 2]
    assert len((tmp_path / "lore-calls").read_text().splitlines()) == 2
    assert "--context" in cli.invoke(app, ["client", "take", "APP-42"]).output
    assert resolve("lore-two", handoff=True)[0].project == "TWOWEB"
    (repo / "lore.json").write_text('{"context":"lore-one"}')
    assert resolve(handoff=True)[0].project == "ONEWEB"
    assert cli.invoke(app, ["client", "status", "--context", "lore-two"]).exit_code == 1
    git(repo, "remote", "set-url", "origin", "git@github.com:example/docs.git")
    for command in ("take", "return"):
        result = cli.invoke(app, ["client", command, "APP-42"])
        assert result.exit_code == 1 and "status only" in result.output


def test_lore_only_checkout_needs_no_vm_board(tmp_path, repo, monkeypatch):
    registry(tmp_path, monkeypatch)
    entry = {k: v for k, v in BINDING.items() if k not in ("project", "holder")}
    (tmp_path / "registry.json").write_text(json.dumps([entry]))
    git(repo, "remote", "add", "origin", "git@github.com:example/app.git")
    monkeypatch.chdir(repo)
    executable(tmp_path / "lore", 'echo "[]"')
    executable(tmp_path / "ssh", f'touch "{tmp_path}/ssh-called"; exit 1')
    cli = CliRunner()
    result = cli.invoke(app, ["client", "status", "--json"])
    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert report["tickets"] == [] and report["tasks"] is None and not report["warnings"]
    assert cli.invoke(app, ["client", "take", "APP-1"]).exit_code == 1
    assert not (tmp_path / "ssh-called").exists()
