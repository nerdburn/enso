"""Exercise the actual workflow receiver against isolated local homes."""

import json
import sqlite3

import pytest
from typer.testing import CliRunner

from enso import __version__, fleet, fleet_target, fleet_workflow
from enso.cli import app


def cli(*args, error=False):
    result = CliRunner().invoke(app, ["fleet", *args, "--json"])
    assert result.exit_code == int(error), (result.output, result.exception)
    return json.loads(result.output)


def release(version, body="echo update", extra=None):
    root = fleet.directory() / "workflows" / "releases" / version
    root.mkdir(parents=True)
    scripts = {"go.sh": body, **(extra or {})}
    files = {}
    for key, data in scripts.items():
        (root / key).write_text(data)
        files[key] = fleet_target.digest(data.encode())
    (root / "manifest.json").write_text(
        json.dumps(dict(format=1, version=version, enso="0.9.0", files=files))
    )
    return root


def pin(version):
    return cli("pin", "iris", version, "--workspace", "team", "--project", "APP")


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ENSO_FLEET_DIR", str(tmp_path / "inventory"))
    fleet.initialize()
    fleet.save(
        {"iris": fleet.Agent("iris", "local", ".other"), "plain": fleet.Agent("plain", "local")}
    )
    home = tmp_path / ".other"
    folder = home / "workspaces/team/projects/APP"
    folder.mkdir(parents=True)
    (folder / "PROJECT.md").write_text("intentionally local")
    (folder / "workflow.env").write_text("PRIVATE=do-not-print")
    (folder / "go.sh").write_text("echo local")
    (folder / "go.sh").chmod(0o740)
    with sqlite3.connect(home / "enso.db") as db:
        db.executescript(
            "CREATE TABLE runs(workspace,status,kind);CREATE TABLE _enso_workflow_events(status);"
        )
    binary = tmp_path / ".local/bin/enso"
    binary.parent.mkdir(parents=True)
    binary.write_text("""#!/bin/sh
if [ "$1" = --version ]; then echo enso 0.9.0; exit; fi
if grep -q break-health "$ENSO_HOME/workspaces/team/projects/APP/go.sh"; then exit 1; fi
printf '{"ok":true,"home":"%s"}' "$ENSO_HOME"
""")
    binary.chmod(0o700)
    release("coding-1", extra={"new.py": "pass"})
    pin("coding-1")
    return folder


def install():
    review = cli("upgrade", "iris")["review"]
    return cli("upgrade", "iris", "--apply", "--adopt", review)


def test_first_install_upgrade_drift_and_rollback(project):
    rows = cli("drift")
    assert [r["state"] for r in rows] == ["unmanaged", "unassigned"]
    assert "do-not-print" not in str(rows)
    assert not (project.parents[3] / "runtime").exists()
    assert "adopt" in cli("upgrade", "iris", "--apply", error=True)["error"]
    assert install()["state"] == "upgraded"
    assert cli("upgrade", "iris", "--apply")["state"] == "current"
    assert cli("rollback", "iris")["state"] == "rollback"
    assert (project / "new.py").is_file()
    release("coding-2", "echo second", {"new.py": "pass"})
    pin("coding-2")
    assert cli("drift", "iris")[0]["state"] == "upgrade"
    assert cli("upgrade", "iris", "--apply")["installed"] == "coding-2"
    assert cli("rollback", "iris", "--apply")["installed"] == "coding-1"
    assert (project / "go.sh").read_text() == "echo update"
    assert (project / "workflow.env").read_text() == "PRIVATE=do-not-print"


def test_local_edits_block_rollback_and_stale_adoption(project):
    install()
    (project / "go.sh").write_text("echo edited")
    row = cli("drift", "iris")[0]
    assert row["state"] == "drift" and row["drift"] == ["go.sh"]
    (project / "workflow.env").write_text("PRIVATE=changed")
    assert cli("drift", "iris")[0]["policy_changes"] == ["projects/APP/workflow.env"]
    cli("upgrade", "iris", "--apply", "--adopt", row["review"], error=True)
    cli("rollback", "iris", "--apply", error=True)
    assert (project / "go.sh").read_text() == "echo edited"


def test_restore_unmanaged_and_failed_health(project):
    install()
    cli("rollback", "iris", "--apply")
    assert not (project / "new.py").exists()
    assert (project / "go.sh").stat().st_mode & 0o777 == 0o740
    release("bad", "echo break-health")
    pin("bad")
    review = cli("upgrade", "iris")["review"]
    cli("upgrade", "iris", "--apply", "--adopt", review, error=True)
    assert (project / "go.sh").read_text() == "echo local"
    assert cli("drift", "iris")[0]["state"] == "unmanaged"


def test_unsafe_release_or_destination(project):
    root = fleet.directory() / "workflows/releases/coding-1"
    (root / "go.sh").write_text("echo replaced")
    cli("upgrade", "iris", error=True)
    (root / "go.sh").write_text("echo update")
    (project / "go.sh").unlink()
    (project / "go.sh").symlink_to(project / "workflow.env")
    cli("upgrade", "iris", error=True)
    for key in ("../other.sh", "workflow.env", "config.json", "go.py/other.py"):
        with pytest.raises(ValueError):
            fleet_target.filename(key)
    with pytest.raises(ValueError, match="another installation"):
        fleet_workflow.settings(fleet.Agent("iris", "elsewhere"))


def test_busy_or_incompatible_target(project):
    home = project.parents[3]
    with sqlite3.connect(home / "enso.db") as db:
        db.execute("INSERT INTO runs VALUES ('team','running','command')")
    review = cli("upgrade", "iris")["review"]
    assert "busy" in cli("upgrade", "iris", "--apply", "--adopt", review, error=True)["error"]
    binary = home.parent / ".local/bin/enso"
    binary.write_text(binary.read_text().replace("0.9.0", "0.8.0"))
    assert cli("drift", "iris")[0]["state"] == "incompatible"
    assert (project / "go.sh").read_text() == "echo local"


def test_interrupted_upgrade_can_restore_partial_install(project):
    install()
    root = project.parents[3] / "runtime/fleet-workflows/team/APP"
    (root / "previous.json").rename(root / "pending.json")
    (root / "installed.json").unlink()
    (project / "new.py").unlink()
    assert cli("drift", "iris")[0]["state"] == "interrupted"
    cli("rollback", "iris", "--apply")
    assert (project / "go.sh").read_text() == "echo local"


def test_status_includes_workflow(project, monkeypatch):
    monkeypatch.setattr(fleet, "status", lambda a: {"name": a.name, "state": "ready"})
    assert cli("status", "iris")[0]["checks"]["Workflow"]["state"] == "pending"
    install()
    assert cli("status", "iris")[0]["checks"]["Workflow"]["state"] == "ready"


def test_shared_agent_scopes_upgrades_and_rollback(project, monkeypatch):
    monkeypatch.setattr(fleet, "status", lambda a: {"name": a.name, "state": "ready"})
    second = project.parent / "API"
    second.mkdir()
    (second / "PROJECT.md").write_text("local")
    install()
    cli("pin", "iris", "coding-1", "--workspace", "team", "--project", "API")
    assert "--project" in cli("upgrade", "iris", "--apply", error=True)["error"]
    assert "--project" in cli("rollback", "iris", "--apply", error=True)["error"]
    cli("upgrade", "iris", "--project", "UNKNOWN", error=True)
    cli("pin", "iris", "coding-1", "--workspace", "other", "--project", "APP", error=True)
    rows = cli("drift", "iris")
    assert [(r["project"], r["state"]) for r in rows] == [("APP", "current"), ("API", "unmanaged")]
    cli("upgrade", "iris", "--project", "API", "--apply", "--adopt", rows[1]["review"])
    assert (second / "go.sh").exists()
    assert cli("status", "iris")[0]["checks"]["Workflow API"]["state"] == "ready"
    cli("rollback", "iris", "--project", "API", "--apply")
    assert not (second / "go.sh").exists()
    assert (project / "go.sh").read_text() == "echo update"


def test_alias_is_resolved_only_at_pin_time(project):
    root = fleet.directory() / "workflows/aliases"
    root.mkdir()
    alias = root / "coding"
    alias.write_text("coding-1\n")
    assert pin("coding")["release"] == "coding-1"
    release("coding-2", extra={"new.py": "pass"})
    alias.write_text("coding-2")
    assert cli("upgrade", "iris")["desired"] == "coding-1"
    assert pin("coding")["release"] == "coding-2"
    alias.write_text("../outside")
    cli("pin", "iris", "coding", "--project", "APP", "--workspace", "team", error=True)
    release("coding")
    alias.write_text("coding-1")
    cli("pin", "iris", "coding", "--project", "APP", "--workspace", "team", error=True)


def test_preset_status_survives_script_checks(project, monkeypatch):
    monkeypatch.setattr(
        fleet,
        "status",
        lambda a: {
            "name": a.name,
            "state": "needs attention",
            "checks": {"Workflow": {"state": "error", "detail": "preset failed"}},
        },
    )
    install()
    checks = cli("status", "iris")[0]["checks"]
    assert checks["Workflow"]["state"] == "error"
    assert checks["Workflow scripts"]["state"] == "ready"


def test_adopting_policy_alone_preserves_script_rollback(project):
    install()
    env = project / "workflow.env"
    env.write_text("WORKFLOW_MERGED_TICKETS=on")
    plan = cli("upgrade", "iris")
    assert plan["policy_changes"] == ["projects/APP/workflow.env"]
    assert plan["changed"] == []
    cli("upgrade", "iris", "--apply", error=True)
    cli("upgrade", "iris", "--apply", "--adopt", plan["review"])
    assert cli("upgrade", "iris")["state"] == "current"
    assert cli("rollback", "iris")["changed"] == ["go.sh", "new.py"]
    cli("rollback", "iris", "--apply")
    assert (project / "go.sh").read_text() == "echo local"
    assert env.read_text() == "WORKFLOW_MERGED_TICKETS=on"


def test_package_without_git_captures_only_requested_scripts(project, tmp_path):
    source = tmp_path / "reviewed"
    source.mkdir()
    (source / "go.sh").write_text('echo "new"\n')
    (source / "helper.py").write_bytes(b"pass\r\n")
    (source / "private.py").write_text("raise SystemExit()")
    (source / ".env").write_text("PRIVATE=yes")
    before = fleet_workflow.assignments(fleet.inventory()["iris"])
    args = ["--from", str(source), "--script", "go.sh", "--script", "helper.py"]
    receipt = cli("package", "fresh", *args, "--enso", "0.9.0")
    assert before == fleet_workflow.assignments(fleet.inventory()["iris"])
    assert (project / "go.sh").read_text() == "echo local"
    folder = fleet.directory() / "workflows/releases/fresh"
    assert {p.name for p in folder.iterdir()} == {"manifest.json", "go.sh", "helper.py"}
    assert (folder / "helper.py").read_bytes() == b"pass\r\n"
    assert cli("package", "another", *args)["enso"] == __version__
    (source / "go.sh").write_text("echo edited")
    cli("package", "fresh", *args, error=True)
    assert pin("fresh")["sha256"] == receipt["sha256"]
    assert (
        cli("upgrade", "iris", "--apply", "--adopt", cli("upgrade", "iris")["review"])["installed"]
        == "fresh"
    )
    assert (project / "go.sh").read_text() == 'echo "new"\n'


def test_package_rejects_unsafe_or_partial_releases(project, tmp_path):
    source = tmp_path / "reviewed"
    source.mkdir()
    (source / "ok.py").write_text("pass")
    (source / "oops.sh").write_text("if then")
    (source / "oops.py").write_text("invalid !")
    (source / "alias.py").symlink_to(source / "ok.py")
    (source / "large.py").write_bytes(b" " * fleet_target.MAX_SIZE)
    args = ["--from", str(source), "--script", "ok.py"]
    for key in (
        "alias.py",
        "../ok.py",
        "ok.py",
        "oops.sh",
        "oops.py",
        "private.env",
        "missing.py",
        "large.py",
    ):
        cli("package", "bad", *args, "--script", key, error=True)
    cli("package", "bad", *args, "--enso", "latest", error=True)
    cli("package", "../bad", *args, error=True)
    root = fleet.directory() / "workflows"
    assert not (root / "releases/bad").exists()
    (root / "aliases").mkdir()
    (root / "aliases/bad").write_text("coding-1")
    cli("package", "bad", *args, error=True)
    assert not (root / "releases/bad").exists()


def test_prepare_queue_uses_only_verified_local_scripts_and_never_changes_pins(project):
    old = release("existing", extra={"queue_health.py": "# previous\n"})
    (old / "private.env").write_text("never include")
    before = fleet_workflow.assignments(fleet.inventory()["iris"])
    result = cli("prepare-queue", "next", "--from", "existing")
    assert fleet_workflow.assignments(fleet.inventory()["iris"]) == before
    folder = old.parent / "next"
    assert sorted(x.name for x in folder.iterdir()) == ["go.sh", "manifest.json", "queue_health.py"]
    assert fleet_target.digest((folder / "manifest.json").read_bytes()) == result["sha256"]
    assert (folder / "go.sh").read_bytes() == (old / "go.sh").read_bytes()
    assert "enso-native-queue-v1" in (folder / "queue_health.py").read_text()
    assert "new release" in cli("prepare-queue", "next", "--from", "existing", error=True)["error"]
    (old / "go.sh").write_text("unexpected change")
    cli("prepare-queue", "other", "--from", "existing", error=True)
    assert not (old.parent / "other").exists()
    cli("prepare-queue", "../escape", "--from", "existing", error=True)


def test_matching_version_without_native_queue_support_is_incompatible(project):
    release("native", extra={"queue_health.py": "# enso-native-queue-v1\n"})
    pin("native")
    assert cli("upgrade", "iris")["state"] == "incompatible"
    cli("upgrade", "iris", "--apply", error=True)
    assert not (project / "queue_health.py").exists()


def test_native_adapter_install_and_revert_preserve_existing_workflow(project, tmp_path):
    import shlex
    import sys
    from pathlib import Path

    old = release("previous", extra={"queue_health.py": "# previous\n"})
    pin("previous")
    assert install()["state"] == "upgraded"
    result = cli("prepare-queue", "next", "--from", "previous")
    binary = tmp_path / ".local/bin/enso"
    current = shlex.quote(str(Path(sys.executable).with_name("enso")))
    binary.write_text(
        binary.read_text()
        .replace("echo enso 0.9.0", "echo enso " + result["enso"])
        .replace("if grep", f'if [ "$1" = workflow ]; then exec {current} "$@"; fi\nif grep')
    )
    pin("next")
    assert cli("upgrade", "iris", "--apply")["installed"] == "next"
    assert "enso-native-queue-v1" in (project / "queue_health.py").read_text()
    assert cli("rollback", "iris", "--apply")["installed"] == "previous"
    assert (project / "queue_health.py").read_bytes() == (old / "queue_health.py").read_bytes()
    assert (project / "workflow.env").read_text() == "PRIVATE=do-not-print"


def test_standard_workflow_is_packaged_without_operator_sources(project):
    before = fleet_workflow.settings(fleet.Agent("iris", "local", ".other"))
    built = cli("prepare-coding", "standard")
    assert built["enso"] == __version__
    scripts = fleet_workflow.package(built)["scripts"]
    assert set(scripts) == {*fleet_workflow.CODING_SCRIPTS, "queue_health.py"}
    assert "enso-native-queue-v1" in scripts["queue_health.py"]
    assert not any("do-not-print" in body for body in scripts.values())
    assert not {"workflow.env", "PROJECT.md", "production-db", "main-merge-check"} & scripts.keys()
    compat = cli("prepare-coding", "previous", "--enso", "0.10.1")
    assert fleet_workflow.package(compat)["scripts"] == scripts
    cli("prepare-coding", "standard", error=True)
    cli("prepare-coding", "../escape", error=True)
    cli("prepare-coding", "future", "--enso", "999.0.0", error=True)
    assert before == fleet_workflow.settings(fleet.Agent("iris", "local", ".other"))
