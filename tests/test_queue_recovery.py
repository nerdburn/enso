"""Exercise the operator CLI against real disposable projects and synthetic workers."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import edit_project
from typer.testing import CliRunner

from enso import maintenance, queue_recovery, recovery_probes, runs, tasks, workflows
from enso.cli import app
from enso.config import load_config
from enso.jobs import Job

runner = CliRunner()
ACTOR = "job:default:example-qa-2"


def invoke(*args):
    result = runner.invoke(app, ["workflow", "queue", "EN", "--json", *args])
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.stdout)


@pytest.fixture
def queue(enso_home, project_config, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    edit_project(enso_home, stages=["qa", "signoff:human", "merge"])
    config = load_config(enso_home)
    return queue_recovery.Queue(enso_home, config.projects["EN"], 1), config


def block(queue, message="Operator: [document] missing source", *, actor=ACTOR, ref=None, run="r1"):
    policy, config = queue
    paths = policy.paths
    if not ref:
        ref = tasks.create(paths, config, "EN", "Synthetic ticket", actor="user:owner").ref
    if actor.startswith("job:"):
        assert tasks.take(paths, config, "EN", "qa", run_id=run, actor=actor)
    else:
        run = None
    tasks.move(paths, config, ref, "block", actor=actor, run_id=run, message=message)
    if run:
        tasks.release(paths, ref, actor="enso", run_id=run, message="finished", reason="run_ended")
    return ref


def adapter(paths, *, offset=0):
    handler = paths.home / "recovery/default/EN/document"
    handler.parent.mkdir(parents=True, exist_ok=True)
    handler.write_text(f"""#!/usr/bin/env python3
import json,sys
request=json.load(sys.stdin)
assert sorted(request)==['event','kind','project','ref','stage','workspace']
assert request['workspace']=='default' and request['project']=='EN'
print(json.dumps(dict(event=request['event']+{offset},ready=True,handoff="Read the brief.")))
""")
    handler.chmod(0o700)
    return handler


def test_only_owner_can_repair_and_receipt_must_match(queue, monkeypatch):
    policy, _ = queue
    ref = block(queue)
    handler = adapter(policy.paths)
    report = invoke()
    assert report["active"] == report["waiting"] == 0
    assert report["items"][0]["status"] == "eligible"
    assert not policy.root.exists()
    for key in ["ENSO_RUN_ID", "ENSO_LIFECYCLE", "ENSO_TASK"]:
        with monkeypatch.context() as env:
            env.setenv(key, "r2")
            denied = runner.invoke(app, ["workflow", "queue", "EN", "--repair", "--json"])
            assert denied.exit_code == 1 and not json.loads(denied.stdout)["ok"]
    assert not policy.root.exists()
    for args in [["--workspace", "elsewhere"], ["--limit", "0"]]:
        denied = runner.invoke(app, ["workflow", "queue", "EN", *args, "--json"])
        assert denied.exit_code == 1 and not json.loads(denied.stdout)["ok"]
    handler.chmod(0o722)
    assert invoke("--repair")["action"]["outcome"] == "deferred"
    assert tasks.get(policy.paths, ref).stage == "blocked"


def test_verified_resume_and_no_second_cycle(queue):
    policy, _ = queue
    ref = block(queue)
    adapter(policy.paths)
    report = invoke("--repair")
    assert report["action"] == {"outcome": "resumed", "ref": ref}
    assert report["active"] == 1 and not report["items"]
    assert tasks.get(policy.paths, ref).stage == "qa"
    assert tasks.events(policy.paths, ref)[0].message.endswith("Read the brief.")
    block(queue, ref=ref, run="r2")
    repeated = invoke("--repair")
    assert repeated["items"][0]["status"] == "escalated"
    assert repeated["action"] == {"outcome": "idle"}


@pytest.mark.parametrize(
    ("message", "actor"),
    [
        ("Operator: [document] missing", "user:owner"),
        ("Operator: [document] missing", "job:other:example-qa"),
        ("Operator: [document] awaiting approval", ACTOR),
        ("Operator: [document] do not resume", ACTOR),
        ("Operator: [unknown] staging password", ACTOR),
        ("Operator: approve this staging login?", ACTOR),
        ("Decide on the release.", ACTOR),
    ],
)
def test_human_decisions_do_not_run_handlers(queue, message, actor):
    policy, _ = queue
    ref = block(queue, message, actor=actor)
    tasks.note(policy.paths, ref, actor=ACTOR, run_id=None, message="Operator: [document] missing")
    adapter(policy.paths)
    report = invoke("--repair", "--coding")
    assert report["waiting"] == 1 and report["items"][0]["kind"] == "human"
    assert report["action"] == {"outcome": "idle"}


def test_legacy_requests_require_explicit_coding_policy(queue):
    block(queue, "Operator: QA needs a staging admin login.")
    assert invoke()["waiting"] == 1
    row = invoke("--coding")
    assert row["waiting"] == 0 and row["items"][0]["status"] == "needs-adapter"
    assert row["items"][0]["kind"] == "sandbox-db"


async def test_attempts_survive_processes_and_notes_do_not_override_blocks(queue, monkeypatch):
    policy, config = queue
    ref = block(queue)
    adapter(policy.paths, offset=1)
    clock = [1000]
    monkeypatch.setattr(queue_recovery.time, "time", lambda: clock[0])
    for now, expected in [
        (1000, "deferred"),
        (1050, "idle"),
        (1900, "deferred"),
        (5499, "idle"),
        (5500, "escalated"),
        (99000, "idle"),
    ]:
        clock[0] = now
        assert (await policy.repair(config))["outcome"] == expected
    row = policy.status()["items"][0]
    assert row["status"] == "escalated" and row["attempts"] == 3
    assert tasks.get(policy.paths, ref).stage == "blocked"
    assert len([e for e in tasks.events(policy.paths, ref) if e.kind == "noted"]) == 1


@pytest.mark.parametrize("race", ["attention", "capacity", "later", "config"])
async def test_reservation_and_atomic_recheck(queue, monkeypatch, race):
    policy, config = queue
    ref = block(queue)
    adapter(policy.paths)

    async def verify(paths, project, request, *, coding):
        assert policy.status()["reserved"] == 1 and policy.status()["active"] == 0
        assert (await policy.repair(config))["outcome"] == "busy"
        if race == "capacity":
            tasks.create(paths, config, "EN", "Another task", actor="user:owner")
        elif race == "config":
            edit_project(paths, stages=["qa", "merge"])
        elif race == "attention":
            tasks.note(paths, ref, actor="user:owner", run_id=None, message="hold", attention=True)
        else:
            tasks.move(paths, config, ref, "resume", actor="user:owner", run_id=None)
            block(queue, "Stop here", ref=ref, actor="user:owner")
        return "Verified"

    monkeypatch.setattr(recovery_probes, "verify", verify)
    assert (await policy.repair(config))["outcome"] == "changed"
    assert policy.status()["reserved"] == 0
    assert tasks.get(policy.paths, ref).stage == "blocked"


async def test_full_refresh_and_expiry(queue, monkeypatch):
    policy, config = queue
    block(queue)
    adapter(policy.paths)
    extra = tasks.create(policy.paths, config, "EN", "In progress", actor="user:owner")
    assert (await policy.repair(config))["outcome"] == "full"
    assert policy.status()["items"][0]["attempts"] == 0
    tasks.move(
        policy.paths, config, extra.ref, "drop", actor="user:owner", run_id=None, message="done"
    )
    assert policy.status()["reserved"] == 1
    now = queue_recovery.time.time()
    monkeypatch.setattr(queue_recovery.time, "time", lambda: now + 661)
    assert policy.status()["available"] == 1


async def test_cancellation_releases_lease_and_spends_attempt(queue, monkeypatch):
    policy, config = queue
    block(queue)
    adapter(policy.paths)

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(recovery_probes, "verify", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await policy.repair(config)
    assert policy.status()["reserved"] == 0
    assert policy.status()["items"][0]["status"] == "backoff"
    assert (await policy.repair(config))["outcome"] == "idle"


@pytest.mark.parametrize("change", ["ok", "hold", "moved", "timeout"])
def test_isolated_db_check_is_bound_to_open_candidate(queue, tmp_path, monkeypatch, change):
    policy, _ = queue
    ref = block(queue, "Operator: [sandbox-db] staging admin login.")
    jobs = tmp_path / ".config/enso-agent/worker-jobs"
    jobs.parent.mkdir(parents=True)
    jobs.write_text("default:example-qa\n")
    monkeypatch.setenv("WORKFLOW_REPO", "demo/app")
    monkeypatch.setenv("WORKFLOW_BASE", "develop")
    monkeypatch.setenv("WORKFLOW_SANDBOX_DB", "postgres")
    folder = policy.paths.project("default", "EN")
    tree = folder / ".worktrees" / ref
    tree.mkdir(parents=True)
    head = "a" * 40
    maintenance.write_json(
        folder / "state" / f"{ref}.json", dict(head=head, pr="https://github.com/demo/app/pull/13")
    )
    calls = []

    async def fake(cmd, **options):
        calls.append(cmd)
        if cmd[0] == "gh":
            output = json.dumps(
                dict(
                    state="OPEN",
                    isDraft=False,
                    headRefOid=head,
                    baseRefName="develop",
                    reviewDecision="",
                    labels=[{"name": "hold"}] if change == "hold" else [],
                )
            )
        elif cmd[0] == "git":
            output = head
        elif cmd[1] == "check":
            assert cmd[-1] == "admin" and options["env"]["ENSO_CANDIDATE"] == head
            assert options["cwd"] == tree
            if change == "moved":
                maintenance.write_json(folder / "state" / f"{ref}.json", dict(head="b" * 40))
            output = ""
        else:
            assert cmd[1:] == ["ls", "--probe"]
            output = ""
        return output, "never print this", 0, change == "timeout"

    monkeypatch.setattr(recovery_probes.execution, "run_process", fake)
    report = invoke("--repair", "--coding")
    assert report["action"]["outcome"] == ("resumed" if change == "ok" else "deferred")
    assert (
        sum(c[0] == "gh" for c in calls) == {"ok": 2, "hold": 1, "moved": 2, "timeout": 0}[change]
    )
    assert "never print" not in str(report)


def test_packaged_worker_refuses_undeclared_route_and_keeps_output(tmp_path, enso_home):
    source = runner.invoke(app, ["workflow", "asset", "worker-cli"]).stdout
    shim = tmp_path / "worker-cli"
    shim.write_text(source)
    turn = tmp_path / "turn"
    turn.mkdir()
    output = tmp_path / "result"
    output.write_text("evidence")

    def run(*args):
        return subprocess.run(
            [sys.executable, shim, "task", "advance", "EN-001", "--message", "ready", *args],
            env={**os.environ, "WORKER_TURN_DIR": str(turn)},
            capture_output=True,
            text=True,
        )

    assert run("--route", "full").returncode == 2
    snapshot = tmp_path / "workflow-show.json"
    snapshot.write_text(json.dumps(dict(contract=dict(route="full", choices=[]))))
    assert run("--route=full").returncode == 2
    assert not (turn / "calls.jsonl").exists()
    assert run("--output-file=" + str(output)).returncode == 0
    assert json.loads((turn / "calls.jsonl").read_text())["files"][str(output)] == "evidence"
    snapshot.write_text(json.dumps(dict(contract=dict(choices=["short"]))))
    assert run("--route", "short").returncode == 0
    assert run("--route", "short", "--route", "full").returncode == 2


def test_maintenance_adapter_calls_installed_cli(queue, tmp_path):
    policy, _ = queue
    ref = block(queue)
    adapter(policy.paths)
    script = tmp_path / "queue_health.py"
    script.write_text(runner.invoke(app, ["workflow", "asset", "queue-adapter"]).stdout)
    env = dict(
        os.environ,
        ENSO_HOME=str(policy.paths.home),
        ENSO_BIN=str(Path(sys.executable).with_name("enso")),
        ENSO_WORKSPACE="default",
        ENSO_PROJECT="EN",
        WORKFLOW_WIP_LIMIT="6",
        ENSO_RUN_ID="maintenance",
        ENSO_JOB="default:example-qa",
    )

    def run(command):
        return subprocess.run(
            [sys.executable, script, command], env=env, input="[]", capture_output=True, text=True
        )

    assert run("counts").stdout == "0 0\n"
    assert run("repair").returncode != 0
    job = Job(
        "en-lore-maintenance", script, "maintenance", None, "default", True, "", command="true"
    )
    env["ENSO_JOB"] = job.ref
    assert run("repair").returncode != 0
    env["ENSO_RUN_ID"] = runs.start(policy.paths, job, "schedule", effort=None, kind="agent")
    assert run("repair").returncode != 0
    env["ENSO_RUN_ID"] = runs.start(policy.paths, job, "schedule", effort=None)
    env["ENSO_JOB"] = "default:other-lore-maintenance"
    assert run("repair").returncode != 0
    env["ENSO_JOB"] = job.ref
    result = run("repair")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stderr)["outcome"] == "resumed"
    assert tasks.get(policy.paths, ref).stage == "qa"
    assert run("counts").stdout == "1 0\n"


@pytest.mark.parametrize("flag", [True, False])
async def test_one_build_repair_respects_later_attention(queue, flag):
    policy, _ = queue
    paths = policy.paths
    edit_project(
        paths,
        stages=[
            {"name": "build", "checks": [{"name": "unit", "command": "exit 1"}], "max_repairs": 0}
        ],
    )
    config = load_config(paths)
    policy = queue_recovery.Queue(paths, config.projects["EN"], 6, True)
    ref = tasks.create(paths, config, "EN", "Build", actor="user:owner").ref
    for run in ["r1", "r2"]:
        actor = "job:default:example-build"
        assert tasks.take(paths, config, "EN", "build", run_id=run, actor=actor)
        workflows.start(paths, config, ref, run)
        tasks.move(paths, config, ref, "advance", actor=actor, run_id=run, message="ready")
        assert (await workflows.evaluate(paths, config, ref, run, {})).status == "failed"
        workflows.interrupt(paths, config, ref, run, "failed")
        if flag:
            tasks.note(paths, ref, message="hold", actor="user:owner", run_id=None, attention=True)
        action = await policy.repair(config)
        if flag or run == "r2":
            assert action["outcome"] == "idle"
            assert tasks.get(paths, ref).stage == "blocked"
            break
        assert action["outcome"] == "repaired"
        assert tasks.get(paths, ref).stage == "build"


def test_dispatch_and_maintenance_compete_for_one_slot(queue, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    policy, config = queue
    ref = block(queue)
    policy = queue_recovery.Queue(policy.paths, policy.project, 6, coding=True)
    for i in range(5):
        tasks.create(policy.paths, config, "EN", f"Active {i}", actor="user:owner")
    monkeypatch.setenv("WORKFLOW_WIP_LIMIT", "6")
    ready = Barrier(2)

    def compete(job):
        assert policy.status()["available"] == 1
        ready.wait(timeout=10)
        actor = f"job:default:en-lore-{job}"
        try:
            if job == "dispatch":
                tasks.create(policy.paths, config, "EN", "New work", actor=actor)
            else:
                tasks.move(policy.paths, config, ref, "resume", actor=actor, run_id=None)
        except tasks.TaskError as exc:
            assert "no available slot" in str(exc)
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        started, resumed = pool.map(compete, ["dispatch", "maintenance"])
    assert started != resumed
    assert policy.status()["active"] == 6
    assert tasks.get(policy.paths, ref).stage == ("qa" if resumed else "blocked")


def test_dispatch_rechecks_stale_count_and_preserves_duplicate_receipt(queue, monkeypatch):
    policy, config = queue
    ref = block(queue)
    monkeypatch.setenv("WORKFLOW_WIP_LIMIT", "1")
    monkeypatch.setenv("ENSO_JOB", "default:en-lore-dispatch")

    def dispatch(key):
        return runner.invoke(
            app,
            [
                "task",
                "add",
                key,
                "--project",
                "EN",
                "--unique-ref",
                "lore:" + key,
                "--workspace",
                "default",
                "--json",
            ],
        )

    assert policy.status()["available"] == 1
    tasks.move(
        policy.paths, config, ref, "resume", actor="job:default:en-lore-maintenance", run_id=None
    )
    denied = dispatch("T-1")
    assert denied.exit_code == 1 and "no available slot" in json.loads(denied.stdout)["error"]
    tasks.move(policy.paths, config, ref, "drop", actor="user:owner", run_id=None, message="done")
    assert json.loads(dispatch("T-1").stdout)["ref"] == "EN-002"
    assert json.loads(dispatch("T-1").stdout)["existing"]["ref"] == "EN-002"


async def test_dispatch_cannot_take_recovery_reservation(queue, monkeypatch):
    policy, config = queue
    ref = block(queue)
    adapter(policy.paths)
    monkeypatch.setenv("WORKFLOW_WIP_LIMIT", "1")

    async def verify(paths, project, request, *, coding):
        actor = "job:default:en-lore-dispatch"
        with pytest.raises(tasks.TaskError, match="no available slot"):
            tasks.create(paths, config, "EN", "New work", actor=actor)
        tasks.create(paths, config, "EN", "Parked", actor=actor, backlog=True)
        return "Verified"

    monkeypatch.setattr(recovery_probes, "verify", verify)
    assert await policy.repair(config) == {"ref": ref, "outcome": "resumed"}


def test_limit_is_scoped_to_owning_jobs_and_active_intake(queue, monkeypatch):
    policy, config = queue
    monkeypatch.setenv("WORKFLOW_WIP_LIMIT", "bad")
    actor = "job:default:en-lore-dispatch"
    with pytest.raises(tasks.TaskError, match="positive integer"):
        tasks.create(policy.paths, config, "EN", "Bad limit", actor=actor)
    owner = tasks.create(policy.paths, config, "EN", "Operator", actor="user:owner")
    tasks.create(policy.paths, config, "EN", "Dependent", actor=actor, after=owner.ref)
    tasks.create(policy.paths, config, "EN", "Other job", actor="job:default:other")
    assert policy.status()["active"] == 2


@pytest.mark.parametrize("case", ["worker", "attention", "hold", "unrelated", "merge"])
async def test_native_bounded_stage_retry(queue, case, monkeypatch):
    policy, config = queue
    paths = policy.paths
    if case == "merge":
        edit_project(paths, stages=[{"name": "merge", "command": "./merge-pr.sh"}])
        config = load_config(paths)
    policy = queue_recovery.Queue(paths, config.projects["EN"], 6, True)
    ref = tasks.create(paths, config, "EN", "Test", actor="user:operator").ref
    stage = "merge" if case == "merge" else "qa"
    for run in ("first", "second"):
        assert tasks.take(paths, config, "EN", stage, run_id=run, actor=ACTOR)
        workflows.start(paths, config, ref, run)
        if case == "merge":
            tasks.move(
                paths,
                config,
                ref,
                "block",
                actor="enso",
                run_id=run,
                message="Integration pending: CI",
            )
        msg = f"run {run} ended (error): enso-worker: host lost"
        workflows.interrupt(paths, config, ref, run, "unknown" if case == "unrelated" else msg)
        if case == "merge":
            tasks.release(
                paths, ref, actor="enso", run_id=run, message="finished", reason="run_ended"
            )
        if case == "attention":
            tasks.note(paths, ref, message="wait", actor="user:owner", run_id=None, attention=True)
        if case == "hold":
            monkeypatch.setenv("WORKER_ACCESS", "hold")
        action = await policy.repair(config)
        if case in ("worker", "merge") and run == "first":
            assert action["outcome"] == "resumed", policy.status()
            assert tasks.get(paths, ref).stage == stage
        else:
            assert tasks.get(paths, ref).stage == "blocked"
            if run == "second":
                assert policy.status()["items"][0]["status"] == "backoff"
            break


async def test_existing_merge_limit_only_wakes_after_github_confirms(queue, monkeypatch):
    policy, _ = queue
    paths = policy.paths
    edit_project(paths, stages=[{"name": "merge", "command": "./merge-pr.sh"}], base="develop")
    config = load_config(paths)
    policy = queue_recovery.Queue(paths, config.projects["EN"], 6, True)
    ref = tasks.create(paths, config, "EN", "Merged outside", actor="user:owner").ref
    assert tasks.take(paths, config, "EN", "merge", run_id="run", actor=ACTOR)
    workflows.start(paths, config, ref, "run")
    workflows.interrupt(
        paths, config, ref, "run", "Stage return limit exhausted; needs a human decision."
    )
    folder = paths.project("default", "EN")
    (folder / "reconcile_merge.py").touch()
    maintenance.write_json(
        folder / "state" / f"{ref}.json", {"pr": "https://github.com/example/repo/pull/5"}
    )
    monkeypatch.setenv("WORKFLOW_REPO", "example/repo")

    async def probe(*args, **kwargs):
        return json.dumps(dict(state=state, baseRefName="develop", mergeCommit={"oid": "a" * 40}))

    monkeypatch.setattr(recovery_probes, "_run", probe)
    state = "OPEN"
    assert (await policy.repair(config))["outcome"] == "idle"
    state = "MERGED"
    assert (await policy.repair(config))["outcome"] == "resumed"
    assert tasks.get(paths, ref).stage == "merge"
