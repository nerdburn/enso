"""Trusted extension lifecycle in a scratch home with synthetic credentials."""

import asyncio
import json
import os
import shutil
import signal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from enso import __version__, extensions, maintenance, secrets
from enso.cli import app
from enso.connection_setup import service_receiver
from enso.transports.connection import PairingError


def bundle(tmp_path, *, name="review", code="exit 0", **fields):
    source = tmp_path / name
    source.mkdir()
    (source / "extension.json").write_text(
        json.dumps({"version": 1, "name": name, "requires": [__version__], **fields})
    )
    command = source / "run"
    command.write_text("#!/bin/sh\nset -eu\n" + code + "\n")
    command.chmod(0o700)
    return source


def required(**fields):
    return {"event": "before-merge", "command": "run", "required": True, "project": "EN", **fields}


def cli(*args):
    result = CliRunner().invoke(app, ["extension", *map(str, args), "--json"])
    return result.exit_code, json.loads(result.stdout)


def test_installation_records_content_and_refuses_overwrites(enso_home, tmp_path):
    source = bundle(tmp_path, workspace="default", hooks=[required()])
    skill = source / "skills" / "review" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("original")
    assert cli("inspect", source)[1]["events"] == ["before-merge"]
    with service_receiver(enso_home), pytest.raises(PairingError):
        extensions.install(enso_home, source)
    assert cli("install", source) == (0, {"installed": "review"})
    assert cli("install", source)[0] == 1
    assert cli("status")[1]["ok"]
    installed = enso_home.workspace_skills("default") / "review" / "SKILL.md"
    installed.write_text("keep my edits")
    assert cli("remove", "review")[0] == 1
    assert installed.read_text() == "keep my edits"
    assert cli("status")[0] == 1
    installed.write_text("original")
    assert cli("remove", "review")[0] == 0
    assert not installed.parent.exists()
    assert cli("status")[1]["extensions"] == []


def test_collision_and_unsafe_tree_refused(enso_home, tmp_path):
    source = bundle(tmp_path, workspace="default")
    job = source / "jobs" / "review"
    job.mkdir(parents=True)
    (job / "JOB.md").write_text("new")
    existing = enso_home.workspace_jobs("default") / "review"
    existing.mkdir(parents=True)
    (existing / "JOB.md").write_text("old")
    with pytest.raises(ValueError, match="already exists"):
        extensions.install(enso_home, source)
    assert (existing / "JOB.md").read_text() == "old"
    (source / "link").symlink_to(existing)
    with pytest.raises(ValueError, match="ordinary"):
        extensions.inspect(source)


@pytest.mark.parametrize(
    "field",
    [
        {"hooks": [required(event="after-merge")]},
        {"requires": ["0.0.1"]},
        {"hooks": [required(command="../outside")]},
        {"hooks": [required(event="unknown")]},
        {"timeout": False},
        {"environment": {"PATH": "/tmp"}},
        {"services": {"review": "missing"}},
    ],
)
def test_invalid_packages_do_not_execute(enso_home, tmp_path, field):
    source = bundle(tmp_path, code='touch "$HOME/ran"', **field)
    assert cli("inspect", source)[0] == 1
    assert cli("install", source)[0] == 1
    assert not (Path.home() / "ran").exists()


async def test_scoped_hook_receives_only_declared_secrets(enso_home, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("UNDECLARED", "unrelated")
    secrets.add(enso_home, "API_CREDENTIAL", "synthetic-value")
    source = bundle(
        tmp_path,
        hooks=[required(stage="integrate", reason="release is frozen")],
        environment={"EXT_REGION": "north"},
        secrets=["API_CREDENTIAL"],
        code="""
test "$ENSO_EVENT" = before-merge
test "$EXT_REGION" = north
test "$API_CREDENTIAL" = synthetic-value
test -z "${UNDECLARED:-}"
cat > "$HOME/event"
echo "$API_CREDENTIAL" >&2
exit 3""",
    )
    extensions.install(enso_home, source)
    event = Path.home() / "event"
    assert not await extensions.emit(enso_home, "before-merge", project="EX", stage="integrate")
    assert not event.exists()
    refusal = await extensions.emit(
        enso_home, "before-merge", project="EN", stage="integrate", task="EN-001"
    )
    assert refusal == "review: release is frozen"
    assert json.loads(event.read_text())["task"] == "EN-001"
    assert "synthetic-value" not in caplog.text


async def test_missing_or_changed_required_hook_holds_only_its_scope(
    enso_home, tmp_path, monkeypatch
):
    source = bundle(tmp_path, hooks=[required()])
    extensions.install(enso_home, source)
    with monkeypatch.context() as context:
        context.setattr(extensions, "__version__", "100.0.0")
        assert "unavailable" in await extensions.emit(
            enso_home, "before-merge", project="EN", stage="land"
        )
    shutil.rmtree(enso_home.extensions / "review")
    assert "unavailable" in await extensions.emit(
        enso_home, "before-merge", project="EN", stage="land"
    )
    assert not await extensions.emit(enso_home, "before-merge", project="EX", stage="land")


async def test_required_timeout_and_optional_failure(enso_home, tmp_path):
    extensions.install(
        enso_home, bundle(tmp_path, name="alpha", hooks=[required(required=False)], code="exit 1")
    )
    assert await extensions.emit(enso_home, "before-merge", project="EN", stage="land") is None
    extensions.install(
        enso_home, bundle(tmp_path, hooks=[required()], code="exec sleep 30", timeout=1)
    )
    async with asyncio.timeout(8):
        assert "timed out" in await extensions.emit(
            enso_home, "before-merge", project="EN", stage="land"
        )


async def test_service_exit_isolated_and_clean_shutdown(enso_home, tmp_path):
    source = bundle(
        tmp_path,
        services={"one": "run", "two": "run"},
        code='echo $$ > "$HOME/$ENSO_EXTENSION_SERVICE"; exec sleep 60',
    )
    extensions.install(enso_home, source)
    maintenance.write_json(enso_home.daemon_state, {"pid": os.getpid()})
    supervisor = asyncio.create_task(extensions.supervise(enso_home))
    try:
        async with asyncio.timeout(6):
            while not all((Path.home() / n).exists() for n in ("one", "two")):
                await asyncio.sleep(0.01)
            (row,) = extensions.status(enso_home)
            assert row["services"] == {"one": "running", "two": "running"}
            os.kill(int((Path.home() / "one").read_text()), signal.SIGTERM)
            while extensions.status(enso_home)[0]["services"]["one"] == "running":
                await asyncio.sleep(0.01)
            assert extensions.status(enso_home)[0]["services"]["two"] == "running"
            assert not supervisor.done()
    finally:
        supervisor.cancel()
        await asyncio.gather(supervisor, return_exceptions=True)
    assert extensions.status(enso_home)[0]["services"] == {"one": "stopped", "two": "stopped"}


def test_failed_install_restores_workspace(enso_home, tmp_path, monkeypatch):
    source = bundle(tmp_path, workspace="default")
    skill = source / "skills" / "review" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("original")

    def fail_save(*args):
        raise OSError("full")

    monkeypatch.setattr(extensions, "_save", fail_save)
    with pytest.raises(OSError):
        extensions.install(enso_home, source)
    assert not (enso_home.extensions / "review").exists()
    assert not (enso_home.workspace_skills("default") / "review").exists()


def test_installed_instructions_preserve_independent_edits_and_allow_removal_after_update(
    enso_home, tmp_path, monkeypatch
):
    source = bundle(tmp_path, workspace="default")
    (source / "instructions.md").write_text("Check the preview.")
    target = enso_home.workspace("default") / "AGENTS.md"
    target.write_text("Existing instructions.")
    extensions.install(enso_home, source)
    assert "Check the preview." in target.read_text()
    target.write_text("New introduction. " + target.read_text())
    monkeypatch.setattr(extensions, "__version__", "100.0.0")
    assert "error" in extensions.status(enso_home)[0]
    extensions.remove(enso_home, "review")
    assert target.read_text() == "New introduction. Existing instructions."


def test_explicit_health_check_and_malformed_event(enso_home, tmp_path):
    source = bundle(tmp_path, check="run", code='test "$ENSO_EVENT" = check')
    extensions.install(enso_home, source)
    assert cli("check", "review")[0] == 0
    assert (
        cli(
            "emit",
            "before-merge",
            "--stage",
            "land",
            "--project",
            "EN",
            "--data",
            tmp_path / "missing",
        )[0]
        == 1
    )


def test_transfer_digest_mismatch_leaves_no_install(enso_home, tmp_path):
    source = bundle(tmp_path)
    assert cli("install", source, "--expect-digest", "0" * 64)[0] == 1
    assert not (enso_home.extensions / "review").exists()


def test_check_status_scoped_to_install_and_version(enso_home, tmp_path, monkeypatch):
    package = bundle(tmp_path, check="run", code='echo sensitive; test -f "$HOME/pass"')
    extensions.install(enso_home, package)
    assert cli("status")[1]["extensions"][0]["check"] == "not run"
    assert cli("check", "review")[0] == 1
    code, result = cli("status")
    assert code == 1 and result["extensions"][0]["check"] == "failed"
    assert "sensitive" not in json.dumps(result)
    receipt = enso_home.runtime_dir / "extensions/review/last.check.json"
    assert "sensitive" not in receipt.read_text()
    (Path.home() / "pass").touch()
    assert cli("status")[0] == 1
    assert cli("check", "review")[0] == 0
    row = cli("status")[1]["extensions"][0]
    assert row["check"] == "passed" and row["checked_at"]
    with monkeypatch.context() as m:
        m.setattr(extensions, "__version__", "100.0.0")
        assert extensions._last_check(enso_home, extensions.inspect(package, removing=True)) == {
            "check": "not run"
        }
    local = receipt.with_name("user-notes")
    local.write_text("keep")
    extensions.remove(enso_home, "review")
    assert local.read_text() == "keep"
    assert not receipt.exists()
    extensions.install(enso_home, package)
    assert cli("status")[1]["extensions"][0]["check"] == "not run"


def test_missing_secrets_and_unregistered_folders(enso_home, tmp_path):
    extensions.install(enso_home, bundle(tmp_path, secrets=["TEST_API"]))
    assert cli("check", "review")[0] == 1
    secrets.add(enso_home, "TEST_API", "synthetic")
    assert cli("check", "review")[0] == 0
    (enso_home.extensions / "unexpected").mkdir()
    code, result = cli("status")
    assert code == 1 and any(
        row.get("error") == "unregistered extension directory" for row in result["extensions"]
    )
