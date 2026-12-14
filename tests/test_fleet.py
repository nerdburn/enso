"""Exercise fleet commands with isolated operator and target homes."""

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from enso.cli import app


def cli(*args: str) -> dict | list:
    result = CliRunner().invoke(app, ["fleet", *args, "--json"])
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.output)


def program(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nset -eu\n" + text)
    path.chmod(0o755)


@pytest.fixture
def installation(tmp_path, monkeypatch):
    operator = tmp_path / "inventory"
    home = tmp_path / "target"
    binaries = tmp_path / "bin"
    home.mkdir()
    monkeypatch.setenv("ENSO_FLEET_DIR", str(operator))
    monkeypatch.setenv("ENSO_HOME", str(tmp_path / "unrelated-operator-home"))
    monkeypatch.setenv("TEST_HOME", str(home))
    monkeypatch.setenv("TEST_BIN", str(binaries))
    monkeypatch.setenv("PATH", f"{binaries}:/usr/bin:/bin")
    program(
        binaries / "ssh",
        """
while [ "$1" != -- ]; do shift; done
shift
host=$1; shift
if [ "$host" = exe.dev ]; then
  case "$1" in
    "ls --json") cat "$TEST_HOME/vms";;
    new*)
       tag=$(printf '%s' "$1" | sed -E 's/.*--tag=([^ ]+).*/\\1/')
       printf '{"vms":[{"vm_name":"iris","tags":["%s"]}]}' "$tag" > "$TEST_HOME/vms"
       echo allocated >> "$TEST_HOME/events"
       exit 1;;
    *) exit 2;;
  esac
else
  export HOME="$TEST_HOME"
  exec sh -c "$1"
fi
""",
    )
    program(
        binaries / "curl",
        """
for dest; do :; done
cp "$TEST_BIN/installer" "$dest"
""",
    )
    program(
        binaries / "installer",
        """
mkdir -p "$HOME/.local/bin" "$ENSO_HOME"
cp "$TEST_BIN/test-enso" "$HOME/.local/bin/enso"
echo installed >> "$HOME/events"
""",
    )
    program(
        binaries / "test-enso",
        """
if [ "$1" = --version ]; then echo "enso test"; exit; fi
case "$1 ${2:-}" in
"doctor --json")
  cat <<EOF
{"ok":true,"home":"$ENSO_HOME","sections":[
 {"name":"config","status":"ok"},{"name":"service","details":{"pid":123}}]}
EOF
  ;;
*) exit 1;;
esac
""",
    )
    (home / "vms").write_text('{"vms":[]}')
    return operator, home


def test_optional_inventory_and_standalone(installation):
    operator, _ = installation
    assert CliRunner().invoke(app, ["--version"]).exit_code == 0
    assert not operator.exists()
    assert cli("init")["inventory"] == str(operator / "inventory.json")
    assert cli("list") == []
    assert not Path(os.environ["ENSO_HOME"]).exists()


def test_provider_recovers_after_allocation_and_preset_interruption(installation):
    operator, home = installation
    cli("init")
    program(
        operator / "presets" / "coding",
        """
test "$1" = iris && test "$2" = iris.exe.xyz
if [ ! -f "$TEST_HOME/login" ]; then echo "Sign in to Slack" > "$ENSO_FLEET_NEXT"; exit 3; fi
mkdir -p "$TEST_HOME/.enso/runtime"
echo '{}' > "$TEST_HOME/.enso/config.json"
daemon="$TEST_HOME/.enso/runtime/daemon.json"
printf '{"pid":123,"ready":true,"active":0,"updated_at":%s}' "$(date +%s)" > "$daemon"
echo configured >> "$TEST_HOME/events"
""",
    )
    args = ["create", "iris", "--provider", "exe.dev", "--preset", "coding"]
    for expected in ("allocate", "preset"):
        assert CliRunner().invoke(app, ["fleet", *args]).exit_code == 1
        assert cli("list")[0]["phase"] == expected
    assert cli("status", "iris")[0]["next"] == "Sign in to Slack"
    (home / "login").touch()
    assert cli(*args)["state"] == "ready"
    assert cli(*args)["state"] == "ready"
    assert cli("status", "iris")[0]["active"] == 0
    assert (home / "events").read_text().splitlines() == ["allocated", "installed", "configured"]
    cli("remove", "iris")
    assert cli("list") == [] and (home / ".enso/config.json").is_file()


def test_unrelated_vm_and_existing_ssh_home(installation):
    _, home = installation
    cli("init")
    (home / "vms").write_text('{"vms":[{"vm_name":"iris","tags":["other"]}]}')
    result = CliRunner().invoke(app, ["fleet", "create", "iris", "--provider", "exe.dev"])
    assert "already exists" in result.output and not (home / "events").exists()
    cli("remove", "iris")
    (home / ".enso").mkdir()
    result = CliRunner().invoke(app, ["fleet", "create", "iris", "--ssh", "sample"])
    assert "enroll" in result.output and not (home / "events").exists()


def test_plain_ssh_setup_pending_and_offline_status(installation):
    _, home = installation
    cli("init")
    result = cli("create", "iris", "--ssh", "example")
    assert result["state"] == "configure" and "enso setup" in result["next"]
    assert (home / "events").read_text() == "installed\n"
    assert cli("create", "iris", "--ssh", "example") == result
    (home / ".local/bin/enso").unlink()
    assert cli("status")[0]["state"] == "unavailable"


def test_dangerous_targets_refused_before_ssh(installation):
    _, home = installation
    cli("init")
    for value in ("-oProxyCommand=calc", "a; false", "host\nname"):
        result = CliRunner().invoke(app, ["fleet", "create", "iris", "--ssh", value])
        assert result.exit_code == 1
    assert not (home / "events").exists() and cli("list") == []


def test_missing_preset_precedes_allocation(installation):
    _, home = installation
    cli("init")
    result = CliRunner().invoke(
        app, ["fleet", "create", "iris", "--provider", "exe.dev", "--preset", "missing"]
    )
    assert result.exit_code == 1 and "executable" in result.output
    assert cli("list") == [] and not (home / "events").exists()


def test_changed_owner_blocks_resume(installation):
    _, home = installation
    cli("init")
    cli("create", "iris", "--ssh", "target")
    (home / ".local/state/enso-fleet/owner").write_text("different")
    result = CliRunner().invoke(app, ["fleet", "create", "iris", "--ssh", "target"])
    assert result.exit_code == 1 and "identity changed" in result.output
    assert (home / "events").read_text() == "installed\n"


def test_status_probe_and_reconfigure(installation):
    operator, home = installation
    cli("init")
    preset = operator / "presets/coding"
    program(
        preset,
        """echo run >> "$TEST_HOME/preset-runs"
mkdir -p "$TEST_HOME/.enso/runtime"
touch "$TEST_HOME/.enso/config.json"
daemon="$TEST_HOME/.enso/runtime/daemon.json"
printf '{"pid":123,"ready":true,"updated_at":%s}' "$(date +%s)" > "$daemon"
""",
    )
    probe = preset.with_suffix(".status")
    program(probe, """echo '{"Automatic pickup":{"state":"off","detail":"disabled"}}'""")
    args = ("create", "iris", "--ssh", "host", "--preset", "coding")
    report = cli(*args)
    assert report["state"] == "ready"
    assert report["checks"]["Automatic pickup"]["state"] == "off"
    program(probe, """echo '{"GitHub":{"state":"error","detail":"wrong user"}}'""")
    for report in (cli(*args), cli("status", "iris")[0]):
        assert report["state"] == "needs attention"
        assert report["checks"]["Chat"]["state"] == "ready"
    assert (home / "preset-runs").read_text() == "run\n"
    cli(*args, "--reconfigure")
    assert (home / "preset-runs").read_text() == "run\nrun\n"


def test_preset_retry_replaces_stale_instruction_while_running(installation, monkeypatch):
    from enso import fleet

    operator, _ = installation
    cli("init")
    agent = fleet.Agent(
        "iris",
        "host",
        phase="preset",
        identity="a" * 32,
        preset="coding",
        pending="Old Slack prompt",
    )
    program(operator / "presets/coding", "exit 0")

    def inspect_progress(args, *, env, **kwargs):
        current = fleet.inventory()["iris"]
        assert not current.pending
        Path(env["ENSO_FLEET_PROGRESS"]).write_text("Checking GitHub")
        assert fleet.status(current)["next"] == "Checking GitHub"
        return fleet.subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(fleet.subprocess, "run", inspect_progress)
    fleet.run_preset(agent, {"iris": agent})
    assert not fleet.progress_path(agent).exists()
