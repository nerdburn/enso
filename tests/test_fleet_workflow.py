"""Exercise the actual workflow receiver against isolated local homes."""

import json
import sqlite3

import pytest
from typer.testing import CliRunner

from enso import fleet, fleet_target, fleet_workflow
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
