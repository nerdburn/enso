"""Verify targeted native evidence with a fake GitHub API and real in-memory ZIPs."""

import base64
import hashlib
import io
import json
import subprocess
import zipfile
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from enso import ios_evidence as evidence
from enso.cli import app

HEAD = "a" * 40
BLOB = "b" * 40
REPO = "example/mobile"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


@pytest.fixture
def api(tmp_path, monkeypatch, enso_home):
    common = dict(
        repo=REPO, pr=18, task="APP-8", fixture="seed-v1", app_id="example.test", mode="bundled"
    )
    brief = dict(
        **common,
        head=HEAD,
        workflow="native.yml",
        workflow_blob=BLOB,
        job="Simulator",
        step="Journeys",
        cases={"login": ["signed-in"], "open": ["target", "back"]},
    )
    path = tmp_path / "review.json"
    path.write_text(json.dumps(brief))
    report = dict(
        **common,
        checkout_sha=HEAD,
        js_sha=HEAD,
        run_id=42,
        attempt=2,
        job_id=81,
        device="phone",
        os="18",
        xcode="16",
        configuration="Release",
        runner="mac",
        cache="cold",
        cases={"login": {"signed-in": "passed"}, "open": {"target": "passed", "back": "passed"}},
    )
    pr = dict(state="open", head={"repo": {"full_name": REPO}, "sha": HEAD})
    workflow = dict(type="file", sha=BLOB)
    success = dict(status="completed", conclusion="success")
    run = dict(
        **success,
        id=42,
        event="push",
        repository={"full_name": REPO},
        head_repository={"full_name": REPO},
        run_attempt=2,
        head_sha=HEAD,
        path=".github/workflows/native.yml",
    )
    job = dict(
        **success,
        name="Simulator",
        id=81,
        head_sha=HEAD,
        run_id=42,
        steps=[dict(**success, name="Journeys")],
    )
    artifact = dict(
        id=71, name="enso-ios-42-2-81", expired=False, expires_at="2099-04-01T00:00:00Z"
    )
    images = {"login.png": PNG, "open.png": PNG}
    calls = []

    def get(endpoint):
        calls.append(endpoint)
        assert endpoint.startswith("repos/example/mobile/")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("report.json", json.dumps(report))
            for name, data in images.items():
                archive.writestr(name, data)
        data = buf.getvalue()
        if endpoint.endswith("/zip"):
            assert endpoint.endswith("/actions/artifacts/71/zip")
            return data
        entries = {
            "pulls/18": pr,
            "actions/runs/42": run,
            f"contents/.github/workflows/native.yml?ref={HEAD}": workflow,
            "actions/runs/42/attempts/2/jobs?per_page=100": dict(total_count=1, jobs=[job]),
            "actions/runs/42/artifacts?per_page=100": dict(
                total_count=1,
                artifacts=[
                    {
                        "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                        "size_in_bytes": len(data),
                        **artifact,
                    }
                ],
            ),
        }
        return json.dumps(entries[endpoint.removeprefix("repos/example/mobile/")]).encode()

    monkeypatch.setattr(evidence, "_get", get)
    return SimpleNamespace(
        path=path,
        pr=pr,
        run=run,
        job=job,
        artifact=artifact,
        report=report,
        workflow=workflow,
        images=images,
        calls=calls,
        get=get,
    )


def invoke(api, status):
    result = CliRunner().invoke(
        app, ["workflow", "ios-evidence", str(api.path), "--run", "42", "--attempt", "2", "--json"]
    )
    assert result.exit_code == (0 if status == "review" else 1), result.output
    response = json.loads(result.stdout)
    assert response["status"] == status, response
    return response


def test_review_only(api):
    assert invoke(api, "review") == dict(
        status="review",
        url="https://github.com/example/mobile/actions/runs/42/attempts/2",
        head=HEAD,
        task="APP-8",
        journeys=["login", "open"],
    )
    assert sum(path.endswith("/pulls/18") for path in api.calls) == 2


@pytest.mark.parametrize(
    ("part", "key", "wrong"),
    [
        ("pr", "state", "closed"),
        ("run", "run_attempt", 3),
        ("run", "head_sha", BLOB),
        ("run", "head_repository", {"full_name": "other/mobile"}),
        ("run", "event", "pull_request"),
        ("workflow", "sha", HEAD),
        ("run", "path", ".github/workflows/other.yml"),
        ("job", "name", "Lint"),
        ("job", "steps", []),
        ("job", "conclusion", "neutral"),
        ("job", "steps", [{"name": "Journeys", "status": "completed", "conclusion": "skipped"}]),
        ("artifact", "digest", "sha256:wrong"),
        ("artifact", "expired", True),
        ("artifact", "expires_at", "2020-01-01T00:00:00Z"),
        ("artifact", "name", "enso-ios-42-1-81"),
        ("report", "checkout_sha", BLOB),
        ("report", "js_sha", BLOB),
        ("report", "task", "APP-7"),
        ("report", "fixture", "other"),
        ("report", "attempt", 1),
        ("report", "cases", {}),
        ("report", "cases", {"login": {"signed-in": "passed"}}),
        ("images", "open.png", b"truncated"),
    ],
)
def test_holds_wrong_or_incomplete_proof(api, part, key, wrong):
    getattr(api, part)[key] = wrong
    invoke(api, "blocked")


def test_distinguishes_test_failure_from_infrastructure(api):
    api.job["conclusion"] = api.run["conclusion"] = "failure"
    invoke(api, "blocked")
    api.report["cases"]["open"]["back"] = "failed"
    assert invoke(api, "failed")["journeys"] == ["open"]
    api.report["cases"]["open"]["back"] = "skipped"
    invoke(api, "blocked")


def test_pending_does_not_download(api):
    api.run.update(status="in_progress", conclusion=None)
    invoke(api, "pending")
    assert not any("artifacts" in path for path in api.calls)


@pytest.mark.parametrize("changed", ["head", "attempt"])
def test_invalidate_during_download(api, monkeypatch, changed):
    def get(endpoint):
        data = api.get(endpoint)
        if endpoint.endswith("/zip"):
            if changed == "head":
                api.pr["head"]["sha"] = BLOB
            else:
                api.run["run_attempt"] += 1
        return data

    monkeypatch.setattr(evidence, "_get", get)
    invoke(api, "blocked")


def test_bad_brief_no_requests_and_no_echo(api):
    api.path.write_text('{"repo":"private","repo":"secret"}')
    result = invoke(api, "blocked")
    assert not api.calls and "secret" not in str(result)


def test_access_error_is_sanitized(monkeypatch):
    def run(args, **kwargs):
        assert args == [
            "gh",
            "api",
            "--hostname",
            "github.com",
            "--method",
            "GET",
            "repos/example/mobile",
        ]
        raise subprocess.CalledProcessError(1, args, stderr=b"secret")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(evidence.EvidenceError, match="GitHub read failed") as exc:
        evidence._get("repos/example/mobile")
    assert "secret" not in str(exc.value)


@pytest.fixture
def preflight(api, monkeypatch):
    target = "c" * 40
    api.pr["base"] = {"ref": "release/qa", "sha": "d" * 40}
    api.workflow.update(
        encoding="base64",
        content=base64.b64encode(b"""
env:
  APP_MODE: test
jobs:
  ios:
    name: Simulator
    env:
      HOST: private-value
""").decode(),
    )
    api.original = api.workflow.copy()
    api.run["run_number"] = 2
    api.runs = [api.run]
    api.base = target

    def get(endpoint, *, optional_file=False):
        if endpoint.endswith("/branches/release%2Fqa"):
            return json.dumps({"commit": {"sha": target}}).encode()
        if optional_file:
            assert "/contents/.github/workflows/native.yml?ref=" in endpoint
            revision = endpoint.split("=")[-1]
            assert revision in (HEAD, target)
            return json.dumps(api.original if revision == target else api.workflow).encode()
        if endpoint.endswith(f"/actions/runs?head_sha={HEAD}&per_page=100"):
            return json.dumps({"total_count": len(api.runs), "workflow_runs": api.runs}).encode()
        assert not endpoint.endswith("/zip")
        return api.get(endpoint)

    monkeypatch.setattr(evidence, "_get", get)
    return api


def probe(status):
    result = CliRunner().invoke(
        app,
        [
            "workflow",
            "ios-preflight",
            REPO,
            "18",
            "--workflow",
            "native.yml",
            "--job",
            "Simulator",
            "--step",
            "Journeys",
            "--require-env",
            "HOST",
            "--require-env",
            "APP_MODE",
            "--json",
        ],
    )
    assert result.exit_code == (0 if status == "available" else 1), result.output
    assert "private-value" not in result.stdout
    data = json.loads(result.stdout)
    assert data["status"] == status, data
    return data


def test_preflight_live_base_and_newest_run(preflight):
    preflight.runs.extend(
        [
            dict(preflight.run, id=10, run_number=1),
            dict(preflight.run, id=100, path="lint.yml", run_number=3),
        ]
    )
    assert probe("available") == dict(
        status="available",
        head=HEAD,
        base=preflight.base,
        run=42,
        attempt=2,
        issues=[],
        conclusion="success",
    )
    preflight.job["conclusion"] = "failure"
    assert probe("available")["conclusion"] == "unsuccessful"


def test_preflight_missing_files_and_run(preflight):
    preflight.original.clear()
    preflight.workflow.clear()
    preflight.runs.clear()
    issues = probe("blocked")["issues"]
    assert (
        len(issues) == 3
        and "base" in issues[0]
        and "head" in issues[1]
        and "No matching" in issues[2]
    )


def test_preflight_untested_pending_and_expired(preflight):
    preflight.runs.clear()
    probe("untested")
    preflight.runs.append(preflight.run)
    preflight.run.update(status="queued", conclusion=None)
    probe("pending")
    preflight.run.update(status="completed", conclusion="success")
    preflight.artifact["expired"] = True
    assert "Expired" in probe("blocked")["issues"][0]


def test_preflight_drift_and_missing_env(preflight):
    preflight.workflow["sha"] = "f" * 40
    preflight.workflow["content"] = base64.b64encode(
        b'jobs: {ios: {name: Simulator, env: {HOST: ""}}}'
    ).decode()
    issues = probe("blocked")["issues"]
    assert (
        len(issues) == 3
        and "differs" in issues[0]
        and "HOST" in issues[1]
        and "APP_MODE" in issues[2]
    )


def test_preflight_fails_closed_on_malformed_workflow(preflight):
    preflight.workflow["content"] = base64.b64encode(b"jobs: [private-value").decode()
    probe("blocked")


def test_missing_file_is_distinct_from_bad_credentials(monkeypatch):
    def run(args, **kwargs):
        raise subprocess.CalledProcessError(1, args, output=b'{"status":"404"}')

    monkeypatch.setattr(subprocess, "run", run)
    assert evidence._get("file", optional_file=True) == b"{}"
    with pytest.raises(evidence.EvidenceError):
        evidence._get("file")


def test_preflight_pr_event_is_diagnostic_only(preflight):
    preflight.run.update(event="pull_request", pull_requests=[{"number": 18}])
    data = probe("blocked")
    assert data["pr_run_url"] == f"https://github.com/{REPO}/actions/runs/42/attempts/2"
    assert "merge commit" in data["issues"][0]
    assert "run" not in data and "attempt" not in data
    assert not any("/jobs" in call or "/artifacts" in call for call in preflight.calls)
    preflight.run["pull_requests"] = [{"number": 19}]
    assert "pr_run_url" not in probe("untested")


def test_preflight_prefers_head_run_over_later_pr_event(preflight):
    preflight.runs.append(
        dict(
            preflight.run, event="pull_request", id=43, run_number=3, pull_requests=[{"number": 18}]
        )
    )
    assert probe("available")["run"] == 42


def test_native_qa_can_review_while_regression_is_running(api, tmp_path):
    api.pr["base"] = {"ref": "develop"}
    api.run.update(status="in_progress", conclusion=None)
    brief = evidence._brief(api.path)
    images = tmp_path / "screen"
    images.mkdir()
    api.images["../../ignore.txt"] = b"untrusted"
    proof = evidence.inspect_suite(brief, 42, 2, target="develop", targeted=True, images=images)
    assert {item.name: item.read_bytes() for item in images.iterdir()} == {
        "login.png": PNG,
        "open.png": PNG,
    }
    assert proof["status"] == "review"
    assert proof["environment"]["xcode"] == "16"
    assert proof["cases"]["login"]["signed-in"] == "passed"
    assert evidence.inspect_suite(brief, 42, 2, target="develop")["status"] == "pending"
    with pytest.raises(evidence.EvidenceError):
        evidence.inspect_suite(brief, 42, 2, target="main", targeted=True)


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("ok", "ready"),
        ("no_run", "untested"),
        ("outdated", "untested"),
        ("wrong_workflow", "blocked"),
        ("failed_case", "blocked"),
        ("expired", "blocked"),
        ("moved", "blocked"),
        ("running", "pending"),
    ],
)
def test_fleet_baseline(api, monkeypatch, case, status):
    from datetime import UTC, datetime

    api.run.update(
        head_branch="develop", run_number=19, run_started_at=datetime.now(UTC).isoformat()
    )
    if case == "outdated":
        api.run["run_started_at"] = "2000-01-01T00:00:00Z"
    if case == "wrong_workflow":
        api.workflow["sha"] = HEAD
    if case == "failed_case":
        api.report["cases"]["login"]["signed-in"] = "failed"
    if case == "expired":
        api.artifact["expired"] = True
    if case == "running":
        api.run["status"] = "in_progress"
    heads = iter([HEAD, BLOB if case == "moved" else HEAD])

    def get(endpoint, **kwargs):
        if endpoint.endswith("/branches/develop"):
            return json.dumps(dict(commit=dict(sha=next(heads)))).encode()
        if "runs?head_sha=" in endpoint:
            rows = [] if case == "no_run" else [api.run]
            return json.dumps(dict(workflow_runs=rows, total_count=len(rows))).encode()
        return api.get(endpoint)

    monkeypatch.setattr(evidence, "_get", get)
    reply = CliRunner().invoke(
        app,
        [
            "fleet",
            "ios-readiness",
            REPO,
            "--base",
            "develop",
            "--workflow",
            "native.yml",
            "--workflow-blob",
            BLOB,
            "--job",
            "Simulator",
            "--step",
            "Journeys",
            "--json",
        ],
    )
    assert json.loads(reply.output)["status"] == status
    assert reply.exit_code == (0 if status == "ready" else 1)
