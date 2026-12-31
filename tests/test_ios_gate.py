"""Real task transitions and worktrees, without an app, Mac or external writes."""

import hashlib
import io
import json
import zipfile
from types import SimpleNamespace

import pytest
from conftest import git, write_config, write_project
from test_ios_evidence import PNG
from test_workflow_jobs import stage_job

from enso import db, ios_evidence, ios_gate, maintenance, tasks, workflows
from enso.config import load_config
from enso.jobs.runner import JobRunner


@pytest.fixture
async def native(enso_home, raw_config, repo, monkeypatch):
    paths = enso_home
    head = git(repo, "rev-parse", "HEAD").strip()
    url = "https://github.com/example/mobile/pull/18"
    stages = [
        {"name": "build", "command": "echo built"},
        {"name": "review", "command": "echo reviewed", "inputs": ["build"]},
        {
            "name": "publish",
            "command": f"echo 'Pull request: {url}\nHead: {head}'",
            "inputs": ["review"],
        },
        {
            "name": "qa",
            "return_to": "build",
            "command": 'test -s "$ENSO_IOS_EVIDENCE_DIR/results.json" && echo assessed',
            "inputs": ["publish"],
        },
        {
            "name": "route",
            "routes": ["short", "full"],
            "command": """echo '{"route":"short","output":"short"}'""",
        },
        {"name": "signoff", "human": True, "inputs": ["qa"]},
        {"name": "merge", "command": "touch merged && echo merged", "inputs": ["qa", "signoff?"]},
    ]
    names = [s["name"] for s in stages]
    write_config(paths, raw_config)
    write_project(
        paths,
        "EN",
        dict(
            name="Native",
            stages=stages,
            repo=str(repo),
            base="main",
            ios_qa="example/mobile",
            paths={"full": names, "short": [n for n in names if n != "signoff"]},
            default_path="short",
        ),
    )
    config = load_config(paths)
    db.initialize(paths)
    task = tasks.create(paths, config, "EN", "Check a flow", actor="user:test")
    root = paths.project("default", "EN")
    private = paths.home / "ios" / "default" / "EN" / f"{task.ref}.json"
    brief = dict(
        task=task.ref,
        head=head,
        repo="example/mobile",
        pr=18,
        workflow="native.yml",
        workflow_blob="b" * 40,
        job="Targeted",
        step="Test",
        fixture="synthetic",
        app_id="example.test",
        mode="native",
        cases={"login": ["success"]},
        merge_allowed=True,
        hardware_required=False,
        regression=dict(job="Regression", step="Test", cases={"all": ["ok"]}),
    )
    maintenance.write_json(private, brief)
    maintenance.write_json(root / "state" / f"{task.ref}.json", dict(pr=url, head=head))
    state = SimpleNamespace(
        head=head,
        url=url,
        paths=paths,
        config=config,
        ref=task.ref,
        root=root,
        private=private,
        brief=brief,
        attempt=1,
        calls=[],
        Targeted="review",
        Regression="review",
    )

    def inspect(brief, run, attempt, *, target, targeted=False, images=None):
        assert target == "main"
        if images is not None:
            state.images = images
        job = brief["job"]
        state.calls.append(job)
        if getattr(state, job) == "outage":
            raise ios_evidence.UnavailableError("GitHub read failed")
        return dict(
            run=run,
            attempt=attempt,
            head=head,
            status=getattr(state, job),
            cases={"login": {"success": "passed"}},
            url="https://github.com/example/mobile/actions/runs/1",
        )

    state.real_inspect = ios_evidence.inspect_suite
    state.real_latest = ios_gate._latest
    monkeypatch.setattr(ios_evidence, "inspect_suite", inspect)
    monkeypatch.setattr(ios_gate, "_latest", lambda brief: (1, state.attempt))

    async def run(stage):
        job = stage_job(paths, config, name=stage)
        return await JobRunner(config).run(job, trigger="manual")

    state.run = run
    state.task = lambda: tasks.get(paths, task.ref)
    for stage in ("build", "review", "publish"):
        result = await run(stage)
        assert result.status == "ok", result.error
    assert state.task().stage == "qa"
    return state


async def approve(n):
    assert (await n.run("qa")).status == "ok"
    assert (await n.run("route")).status == "ok"
    assert n.task().stage == "signoff"
    assert n.task().route == "full"
    approval = tasks.context(n.paths, n.config, n.ref, env={})["contract"]["approval"]
    tasks.move(
        n.paths,
        n.config,
        n.ref,
        "advance",
        actor="user:test",
        run_id=None,
        message="Reviewed screenshots",
        approve=approval,
    )
    assert n.task().stage == "merge"


async def test_wait_then_full_approval_and_regression(native):
    n = native
    n.Targeted = "pending"
    result = await n.run("qa")
    assert result.status == "no_work", result.error
    assert n.task().stage == "qa" and n.task().claim_run_id is None
    assert not tasks.ready(n.paths, n.config, "EN", "qa")
    timer = ios_gate._timer(n.paths, n.config.projects["EN"], n.task())
    maintenance.write_json(timer, {**maintenance.read_json(timer), "next": 0})
    n.Targeted = "review"
    await approve(n)
    assert not timer.exists() and not n.images.exists()
    result = await n.run("merge")
    assert result.status == "ok", result.error
    assert n.task().stage == "done" and (n.root / "merged").exists()
    assert n.calls[-2:] == ["Targeted", "Regression"]
    qa = next(t for t in workflows.history(n.paths, n.ref) if t["stage"] == "qa")
    assert qa["ios_evidence"]["head"] == n.head
    assert "/actions/runs/" in qa["output"]["text"]


@pytest.mark.parametrize("fault", ["attempt", "regression", "brief", "preview", "publication"])
async def test_never_start_merge_after_change(native, fault):
    n = native
    if fault == "preview":
        maintenance.write_json(n.private, dict(n.brief, merge_allowed=False))
    await approve(n)
    if fault == "attempt":
        n.attempt += 1
    if fault == "regression":
        n.Regression = "failed"
    if fault == "brief":
        maintenance.write_json(n.private, dict(n.brief, fixture="other"))
    if fault == "publication":
        (n.root / "state" / f"{n.ref}.json").unlink()
    result = await n.run("merge")
    assert result.status == "error"
    assert n.task().stage == "blocked" and not (n.root / "merged").exists()


async def test_failed_targeted_reaches_qa_but_cannot_advance(native):
    n = native
    n.Targeted = "failed"
    await n.run("qa")
    assert n.task().stage == "blocked"
    tx = workflows.history(n.paths, n.ref)[0]
    assert tx["ios_evidence"]["status"] == "failed"
    assert "passing targeted" in tx["error"]


async def test_shared_outage_defers_next_probe_and_clears_on_recovery(native):
    n = native
    project = n.config.projects["EN"]
    from enso import worktrees

    task = n.task()
    cwd = worktrees.prepare(n.paths, project, task.ref).path
    n.Targeted = "outage"
    with pytest.raises(ios_evidence.UnavailableError):
        ios_gate.admit(n.paths, project, task, cwd)
    assert not tasks.ready(n.paths, n.config, "EN", "qa")
    with pytest.raises(ios_gate.PendingError):
        ios_gate.admit(n.paths, project, task, cwd)
    n.Targeted = "review"
    assert ios_gate.admit(n.paths, project, task, cwd)["status"] == "review"
    assert tasks.ready(n.paths, n.config, "EN", "qa")


async def test_rerun_during_ordinary_ci_wait_is_refused(native, monkeypatch):
    from enso.jobs import runner

    n = native
    await approve(n)
    original = runner.execution.run_process
    called = []

    async def probe(args, **kwargs):
        if "touch merged" in args[-1]:
            env = kwargs["env"]
            payload = dict(repo="example/mobile", target="main", candidate=n.head, pr=n.url)
            ios_gate.before_merge(n.paths, "EN", n.ref, env["ENSO_IOS_MERGE"], payload)
            n.attempt += 1
            with pytest.raises(ios_evidence.EvidenceError, match="changed since QA"):
                ios_gate.before_merge(n.paths, "EN", n.ref, env["ENSO_IOS_MERGE"], payload)
            called.append(True)
            return "", "Held", 1, False
        return await original(args, **kwargs)

    monkeypatch.setattr(runner.execution, "run_process", probe)
    result = await n.run("merge")
    assert result.status == "error" and called
    assert not (n.root / "merged").exists()


def github(n):
    """One immutable pair of GitHub artifacts for this real test commit."""
    repo = dict(full_name=n.brief["repo"])
    success = dict(status="completed", conclusion="success")
    run = dict(
        **success,
        id=10,
        run_number=2,
        run_attempt=1,
        event="push",
        head_sha=n.head,
        repository=repo,
        head_repository=repo,
        path=".github/workflows/native.yml",
    )
    jobs, artifacts, files = [], [], {}
    for number, suite in enumerate([n.brief, n.brief["regression"]], start=1):
        jobs.append(
            dict(
                **success,
                id=number,
                name=suite["job"],
                head_sha=n.head,
                run_id=10,
                steps=[dict(**success, name="Test")],
            )
        )
        report = {key: n.brief[key] for key in ("task", "pr", "repo", "mode", "fixture", "app_id")}
        report.update(
            checkout_sha=n.head,
            job_id=number,
            run_id=10,
            attempt=1,
            os="18.1",
            device="simulator",
            cache="cold",
            configuration="Debug",
            xcode="16",
            runner="hosted Mac",
            cases={k: dict.fromkeys(v, "passed") for k, v in suite["cases"].items()},
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("report.json", json.dumps(report))
            for case in suite["cases"]:
                archive.writestr(case + ".png", PNG)
        data = buf.getvalue()
        files[f"actions/artifacts/{number}/zip"] = data
        artifacts.append(
            dict(
                id=number,
                name=f"enso-ios-10-1-{number}",
                expired=False,
                expires_at="2099-01-01T00:00:00Z",
                size_in_bytes=len(data),
                digest="sha256:" + hashlib.sha256(data).hexdigest(),
            )
        )
    records = {
        "pulls/18": dict(state="open", base=dict(ref="main"), head=dict(repo=repo, sha=n.head)),
        f"actions/runs?head_sha={n.head}&per_page=100": dict(total_count=1, workflow_runs=[run]),
        "actions/runs/10": run,
        f"contents/.github/workflows/native.yml?ref={n.head}": dict(
            type="file", sha=n.brief["workflow_blob"]
        ),
        "actions/runs/10/attempts/1/jobs?per_page=100": dict(total_count=2, jobs=jobs),
        "actions/runs/10/artifacts?per_page=100": dict(total_count=2, artifacts=artifacts),
    }
    files.update({k: json.dumps(v).encode() for k, v in records.items()})
    return lambda endpoint: files[endpoint.removeprefix("repos/example/mobile/")]


async def test_two_real_archives_survive_approval_and_command_boundary(native, monkeypatch):
    from enso.jobs import runner

    n = native
    monkeypatch.setattr(ios_evidence, "_get", github(n))
    monkeypatch.setattr(ios_evidence, "inspect_suite", n.real_inspect)
    monkeypatch.setattr(ios_gate, "_latest", n.real_latest)
    execute = runner.execution.run_process
    observed = []

    async def capture(args, **kwargs):
        if "results.json" in args[-1]:
            from pathlib import Path

            directory = Path(kwargs["env"]["ENSO_IOS_EVIDENCE_DIR"])
            assert (directory / "login.png").read_bytes() == PNG
            assert json.loads((directory / "results.json").read_bytes())["head"] == n.head
            observed.append(directory)
        return await execute(args, **kwargs)

    monkeypatch.setattr(runner.execution, "run_process", capture)
    await approve(n)
    assert observed and not observed[0].exists()
    result = await n.run("merge")
    assert result.status == "ok", result.error
    receipt = workflows.history(n.paths, n.ref)[0]["ios_evidence"]
    assert receipt["job_id"] == 1 and receipt["regression"]["job_id"] == 2


@pytest.mark.parametrize("fault", ["hardware", "wrong_task", "public", "symlink", "wrong_head"])
async def test_unsafe_brief_never_launches_worker(native, fault):
    n = native
    if fault == "public":
        n.private.chmod(0o644)
    elif fault == "symlink":
        n.private.symlink_to(n.private.rename(n.private.with_suffix(".other")))
    else:
        changes = {
            "wrong_task": dict(task="EN-9"),
            "hardware": dict(hardware_required=True),
            "wrong_head": dict(head="c" * 40),
        }
        maintenance.write_json(n.private, dict(n.brief, **changes[fault]))
    result = await n.run("qa")
    assert result.status == "error" and n.task().stage == "blocked"
    assert not n.calls


def test_native_setting_refuses_unprotected_projects(enso_home, raw_config):
    from enso.config import parse_config

    write_project(
        enso_home,
        "EN",
        dict(name="Unsafe", stages=["build", "qa", "merge"], ios_qa="example/mobile"),
    )
    config, problems, _ = parse_config(raw_config, enso_home)
    assert config is None and any(".ios_qa" in message for message in problems)


async def test_no_manual_qa_or_reroute_bypass(native):
    n = native
    with pytest.raises(tasks.TaskError, match="QA job"):
        tasks.move(
            n.paths, n.config, n.ref, "advance", actor="user:test", run_id=None, message="ok"
        )
    with pytest.raises(tasks.TaskError, match="full signoff"):
        workflows.reroute(n.paths, n.config, n.ref, "short", "skip signoff")
    assert n.task().stage == "qa"


async def test_stuck_regression_resumes_only_at_merge(native):
    n = native
    await approve(n)
    n.Regression = "pending"
    result = await n.run("merge")
    assert result.status == "no_work"
    assert n.task().stage == "merge" and not n.task().claim_run_id
    timer = ios_gate._timer(n.paths, n.config.projects["EN"], n.task())
    maintenance.write_json(timer, dict(maintenance.read_json(timer), since=0, next=0))
    result = await n.run("merge")
    assert result.status == "error" and n.task().previous_stage == "merge"
    assert not (n.root / "merged").exists()
