"""Read-only review of targeted iOS evidence for one published PR head."""

import base64
import hashlib
import io
import json
import re
import subprocess
import zipfile
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

MAX_ARCHIVE = 32 * 1024 * 1024
MAX_JSON = 128 * 1024
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9._-]*")
WORKFLOW = re.compile(r"[A-Za-z0-9_-]+\.ya?ml")
SHA = re.compile(r"[0-9a-f]{40}")
Record = dict[str, Any]


class EvidenceError(ValueError):
    """A safe diagnostic for the operator. Never include candidate output."""


class UnavailableError(EvidenceError):
    """Shared GitHub access or runner failure."""


def require(condition: object, message: str) -> None:
    if not condition:
        raise EvidenceError(message)


def _unique(pairs: list[tuple[str, Any]]) -> Record:
    obj = dict(pairs)
    require(len(obj) == len(pairs), "Duplicate JSON field in evidence or brief")
    return obj


def _object(data: bytes) -> Record:
    parsed = json.loads(data, object_pairs_hook=_unique)
    require(isinstance(parsed, dict), "Expected a JSON object")
    return parsed


def _get(endpoint: str, *, optional_file: bool = False) -> bytes:
    """Keep authentication in gh and raw diagnostics out of task reports."""
    try:
        return subprocess.run(
            ["gh", "api", "--hostname", "github.com", "--method", "GET", endpoint],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            check=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        if (
            optional_file
            and isinstance(exc, subprocess.CalledProcessError)
            and exc.stdout
            and str(_object(exc.stdout).get("status")) == "404"
        ):
            return b"{}"
        raise UnavailableError(
            "GitHub read failed. Check gh, access and artifact availability"
        ) from None


def _brief(path: Path) -> Record:
    with path.open("rb") as stream:
        data = stream.read(MAX_JSON + 1)
    require(len(data) <= MAX_JSON, "Brief too large")
    return validate_brief(_object(data))


def validate_brief(brief: Record) -> Record:
    """Validate a single suite without reopening the reviewed file."""
    require(
        REPO.fullmatch(brief["repo"]),
        "Invalid repository",
    )
    require(type(brief["pr"]) is int and brief["pr"] > 0, "Invalid PR")
    require(
        SHA.fullmatch(brief["head"]) and SHA.fullmatch(brief["workflow_blob"]),
        "Expected full head and workflow blob SHAs",
    )
    require(WORKFLOW.fullmatch(brief["workflow"]), "Invalid workflow filename")
    require(brief["mode"] in ("bundled", "native"), "Expected bundled or native build")
    for field in ("task", "fixture", "app_id"):
        require(ID.fullmatch(brief[field]), "Invalid task, fixture or app ID")
    for key in ("job", "step"):
        require(isinstance(brief[key], str) and brief[key].strip(), f"Missing {key}")
    cases = brief["cases"]
    require(isinstance(cases, dict) and cases, "Missing required journeys")
    for name, checks in cases.items():
        require(
            ID.fullmatch(name)
            and isinstance(checks, list)
            and checks
            and all(ID.fullmatch(k) for k in checks)
            and len(set(checks)) == len(checks),
            "Expected journey IDs with distinct assertion IDs",
        )
    return brief


def _check_head(base: str, brief: Record, target: str | None = None) -> None:
    pr = _object(_get(f"{base}/pulls/{brief['pr']}"))
    require(
        pr["state"] == "open"
        and (target is None or pr["base"]["ref"] == target)
        and pr["head"]["sha"] == brief["head"]
        and pr["head"]["repo"]["full_name"] == brief["repo"],
        "PR closed, moved or from another repository",
    )


def _run(base: str, brief: Record, run_id: int, attempt: int) -> Record:
    run = _object(_get(f"{base}/actions/runs/{run_id}"))
    require(run["id"] == run_id and run["run_attempt"] == attempt, "Superseded run attempt")
    require(
        run["repository"]["full_name"] == run["head_repository"]["full_name"] == brief["repo"]
        and run["head_sha"] == brief["head"],
        "Wrong run repository or commit",
    )
    require(
        run["event"] in ("push", "workflow_dispatch")
        and run["path"] == ".github/workflows/" + brief["workflow"],
        "Unexpected workflow or event",
    )
    return run


def _one(endpoint: str, key: str, name: str) -> Record:
    page = _object(_get(endpoint + "?per_page=100"))
    items = page[key]
    require(
        isinstance(items, list) and len(items) == page["total_count"], "Incomplete GitHub listing"
    )
    matches = [row for row in items if row["name"] == name]
    require(len(matches) == 1, f"Expected one matching entry in {key} for this attempt")
    return matches[0]


def _artifact(base: str, run_id: int, attempt: int, job_id: int) -> Record:
    artifact = _one(
        f"{base}/actions/runs/{run_id}/artifacts",
        "artifacts",
        f"enso-ios-{run_id}-{attempt}-{job_id}",
    )
    require(
        artifact["expired"] is False
        and datetime.fromisoformat(artifact["expires_at"]) > datetime.now(UTC),
        "Expired evidence",
    )
    require(
        0 < artifact["size_in_bytes"] <= MAX_ARCHIVE and type(artifact["id"]) is int,
        "Invalid artifact size or ID",
    )
    require(re.fullmatch("sha256:[0-9a-f]{64}", artifact["digest"]), "Missing artifact digest")
    return artifact


def _archive(base: str, run_id: int, attempt: int, job_id: int) -> bytes:
    artifact = _artifact(base, run_id, attempt, job_id)
    data = _get(f"{base}/actions/artifacts/{artifact['id']}/zip")
    require(
        len(data) == artifact["size_in_bytes"]
        and "sha256:" + hashlib.sha256(data).hexdigest() == artifact["digest"],
        "Archive does not match GitHub digest",
    )
    return data


def _report(
    archive: zipfile.ZipFile, brief: Record, run_id: int, attempt: int, job_id: int
) -> Record:
    names = archive.namelist()
    require(
        len(names) == len(set(names)) and archive.getinfo("report.json").file_size <= MAX_JSON,
        "Ambiguous or oversized report",
    )
    report = _object(archive.read("report.json"))
    expected = {k: brief[k] for k in ("repo", "pr", "task", "fixture", "app_id", "mode")}
    expected.update(checkout_sha=brief["head"], run_id=run_id, attempt=attempt, job_id=job_id)
    if brief["mode"] == "bundled":
        expected["js_sha"] = brief["head"]
    for key, value in expected.items():
        require(
            type(report[key]) is type(value) and report[key] == value, f"Report mismatch for {key}"
        )
    for key in ("device", "os", "xcode", "configuration", "runner", "cache"):
        require(isinstance(report[key], str) and report[key].strip(), f"Missing {key} in report")
    return report


def _failures(
    archive: zipfile.ZipFile, brief: Record, report: Record, images: Path | None = None
) -> list[str]:
    """Only export bounded PNGs under IDs from the reviewed brief."""
    cases = report["cases"]
    require(
        isinstance(cases, dict) and cases.keys() == brief["cases"].keys(),
        "Journey list differs from reviewed brief",
    )
    failures = []
    size = 0
    for name, checks in brief["cases"].items():
        assertions = cases[name]
        require(
            isinstance(assertions, dict) and set(checks) == assertions.keys(),
            f"Incomplete assertion coverage for {name}",
        )
        for result in assertions.values():
            require(result in ("passed", "failed"), f"Skipped or invalid assertion for {name}")
        if "failed" in assertions.values():
            failures.append(name)
        image = archive.getinfo(name + ".png")
        require(8 < image.file_size <= 8 * 1024 * 1024, f"Invalid screenshot size for {name}")
        size += image.file_size
        require(size <= MAX_ARCHIVE, "Combined screenshots exceed 32 MiB")
        png = archive.read(image)
        require(
            png.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            and png.endswith(b"IEND\xaeB\x60\x82"),
            f"Missing or incomplete PNG for {name}",
        )
        if images is not None:
            require(ID.fullmatch(name), "Invalid screenshot ID")
            with (images / (name + ".png")).open("xb") as output:
                output.write(png)
    return failures


def _job(
    base: str, run_id: int, attempt: int, head: str, job_name: str, step_name: str
) -> tuple[Record, Record]:
    job = _one(f"{base}/actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs", job_name)
    require(
        job["head_sha"] == head and job["run_id"] == run_id and type(job["id"]) is int,
        "Job mismatch",
    )
    if job["status"] == "completed" and job["conclusion"] == "failure" and not job["steps"]:
        raise UnavailableError("Native job unavailable or skipped")
    require(
        job["status"] == "completed"
        and job["conclusion"] in ("failure", "success")
        and job["steps"],
        "Native job unavailable or skipped",
    )
    steps = [step for step in job["steps"] if step["name"] == step_name]
    require(
        len(steps) == 1
        and steps[0]["status"] == "completed"
        and steps[0]["conclusion"] in ("success", "failure"),
        "Required test step absent or skipped",
    )
    return job, steps[0]


def inspect(path: Path, run_id: int, attempt: int) -> Record:
    """Check one latest attempt. No task, signoff or merge state changes."""
    require(run_id > 0 and attempt > 0, "Expected a positive run ID and attempt")
    return inspect_suite(_brief(path), run_id, attempt)


def inspect_suite(
    brief: Record,
    run_id: int,
    attempt: int,
    *,
    target: str | None = None,
    targeted: bool = False,
    images: Path | None = None,
) -> Record:
    """For gated QA, a finished targeted job can be reviewed while regression runs."""
    base = "repos/" + brief["repo"]
    _check_head(base, brief, target)
    run = _run(base, brief, run_id, attempt)
    workflow = _object(_get(f"{base}/contents/{run['path']}?ref={brief['head']}"))
    require(
        workflow["type"] == "file" and workflow["sha"] == brief["workflow_blob"],
        "Unreviewed workflow revision",
    )
    link = f"https://github.com/{brief['repo']}/actions/runs/{run_id}/attempts/{attempt}"
    result = dict(task=brief["task"], head=brief["head"], url=link)
    if run["status"] != "completed":
        if not targeted or run["status"] != "in_progress":
            return dict(result, status="pending")
        listing = _object(
            _get(f"{base}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
        )
        if not any(
            j["name"] == brief["job"] and j["status"] == "completed" for j in listing["jobs"]
        ):
            return dict(result, status="pending")
    job, step = _job(base, run_id, attempt, brief["head"], brief["job"], brief["step"])
    data = _archive(base, run_id, attempt, job["id"])
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        report = _report(archive, brief, run_id, attempt, job["id"])
        failed = _failures(archive, brief, report, images)
    if target is not None:
        fields = ("device", "os", "xcode", "configuration", "runner", "cache")
        require(
            all(re.fullmatch(r"[a-zA-Z0-9 ._()+:/-]{1,100}", report[k]) for k in fields),
            "Invalid native environment metadata",
        )
        result.update(
            environment={key: report[key] for key in fields},
            run=run_id,
            attempt=attempt,
            job_id=job["id"],
            digest=hashlib.sha256(data).hexdigest(),
            cases=report["cases"],
        )
    # A rerun or a push while downloading invalidates even a complete report.
    current = _run(base, brief, run_id, attempt)
    require(targeted or current["status"] == "completed", "Run changed during review")
    _check_head(base, brief, target)
    if failed:
        return dict(result, status="failed", journeys=failed)
    require(
        step["conclusion"] == job["conclusion"] == "success"
        and (targeted or current["conclusion"] == "success"),
        "Run or job did not pass",
    )
    return dict(result, status="review", journeys=list(brief["cases"]))


def check(path: Path, run_id: int, attempt: int) -> Record:
    """Convert malformed or unavailable inputs to a hold, never an app failure."""
    try:
        return inspect(path, run_id, attempt)
    except EvidenceError as exc:
        return {"status": "blocked", "reason": str(exc)}
    except (
        OSError,
        ValueError,
        IndexError,
        KeyError,
        TypeError,
        RecursionError,
        zipfile.BadZipFile,
        RuntimeError,
        zlib.error,
        EOFError,
    ):
        return {
            "status": "blocked",
            "reason": "Missing or malformed brief, GitHub record or evidence",
        }


def _workflow_file(base: str, workflow: str, sha: str) -> Record:
    response = _object(
        _get(f"{base}/contents/.github/workflows/{workflow}?ref={sha}", optional_file=True)
    )
    if response:
        require(
            response["type"] == "file" and SHA.fullmatch(response["sha"]), "Invalid workflow file"
        )
    return response


def _missing_env(source: Record, job_name: str, keys: list[str]) -> list[str]:
    """Inspect declarations only. Never expand expressions or return their values."""
    require(source["encoding"] == "base64", "Workflow source unavailable")
    body = base64.b64decode(source["content"])
    require(len(body) <= MAX_JSON, "Workflow source is too large")
    require(
        not any(isinstance(token, yaml.AliasToken) for token in yaml.scan(body)),
        "Review workflow YAML aliases manually",
    )
    workflow = yaml.safe_load(body)
    jobs = [job for key, job in workflow["jobs"].items() if job.get("name", key) == job_name]
    require(len(jobs) == 1, "Expected one matching job in the workflow definition")
    env = {**workflow.get("env", {}), **jobs[0].get("env", {})}
    return [key for key in keys if not str(env.get(key) or "").strip()]


def _latest(
    base: str, repo: str, head: str, workflow: str, pr: int | None, *, branch: str | None = None
) -> Record | None:
    """Prefer head runs. A PR event may test a synthetic merge and is diagnostic only."""
    page = _object(_get(f"{base}/actions/runs?head_sha={head}&per_page=100"))
    rows = page["workflow_runs"]
    require(len(rows) == page["total_count"], "Incomplete run listing")
    matches = [
        row
        for row in rows
        if row["path"] == ".github/workflows/" + workflow
        and row["head_sha"] == head
        and row["head_repository"]["full_name"] == repo
        and (branch is None or row["head_branch"] == branch)
    ]
    eligible = [run for run in matches if run["event"] in ("push", "workflow_dispatch")]
    if not eligible and pr is not None:
        eligible = [
            run
            for run in matches
            if run["event"] == "pull_request"
            and any(item["number"] == pr for item in run["pull_requests"])
        ]
    return max(eligible, key=lambda row: row["run_number"], default=None)


def preflight(repo: str, pr: int, workflow: str, job: str, step: str, env: list[str]) -> Record:
    """Find missing infrastructure without a brief or any write access to the project."""
    result: Record = {"status": "blocked", "issues": []}
    issues = result["issues"]
    try:
        require(
            REPO.fullmatch(repo) and WORKFLOW.fullmatch(workflow) and pr > 0,
            "Invalid repository, workflow filename or PR",
        )
        require(
            all(re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", k) for k in env),
            "Invalid environment variable name",
        )
        base = "repos/" + repo
        pull = _object(_get(f"{base}/pulls/{pr}"))
        # Older PR records can retain a previous base SHA even after the branch advances.
        branch = quote(pull["base"]["ref"], safe="")
        target = _object(_get(f"{base}/branches/{branch}"))["commit"]["sha"]
        head = pull["head"]["sha"]
        require(
            pull["state"] == "open"
            and pull["head"]["repo"]["full_name"] == repo
            and SHA.fullmatch(head)
            and SHA.fullmatch(target),
            "Expected an open same-repository PR",
        )
        result.update(head=head, base=target)
        original = _workflow_file(base, workflow, target)
        candidate = _workflow_file(base, workflow, head)
        if not original:
            issues.append("Workflow missing or unreadable on the PR base")
        if not candidate:
            issues.append("Workflow missing or unreadable on the PR head")
        elif original and original["sha"] != candidate["sha"]:
            issues.append("Workflow differs from the PR base. Review the revision")
        if candidate and env:
            for key in _missing_env(candidate, job, env):
                issues.append(f"Missing workflow or job environment declaration for {key}")
        run = _latest(base, repo, head, workflow, pr)
        if run is None:
            if not issues:
                result["status"] = "untested"
            issues.append("No matching run for this PR head")
            return result
        run_id, attempt = run["id"], run["run_attempt"]
        require(
            type(run_id) is int and type(attempt) is int and min(run_id, attempt) > 0,
            "Invalid run identity",
        )
        if run["event"] == "pull_request":
            result["pr_run_url"] = (
                f"https://github.com/{repo}/actions/runs/{run_id}/attempts/{attempt}"
            )
            issues.append(
                "Only a pull_request run was found. It may test a merge commit. "
                "Run the reviewed workflow on the exact PR head via push or manual dispatch."
            )
            return result
        result.update(run=run_id, attempt=attempt)
        if run["status"] != "completed":
            if not issues:
                result["status"] = "pending"
            return result
        native, test = _job(base, run_id, attempt, head, job, step)
        _artifact(base, run_id, attempt, native["id"])
        _check_head(base, {"pr": pr, "repo": repo, "head": head})
        current = _run(base, {"workflow": workflow, "head": head, "repo": repo}, run_id, attempt)
        require(current["status"] == "completed", "Run changed during preflight")
        if not issues:
            result["status"] = "available"
        result["conclusion"] = (
            "success"
            if current["conclusion"] == native["conclusion"] == test["conclusion"] == "success"
            else "unsuccessful"
        )
    except EvidenceError as exc:
        issues.append(str(exc))
    except ValueError, TypeError, KeyError, AttributeError, RecursionError, yaml.YAMLError:
        issues.append("Malformed GitHub response or workflow definition")
    return result


def _check_baseline_archive(data: bytes, expected: Record) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        require(archive.getinfo("report.json").file_size <= MAX_JSON, "Oversized baseline report")
        report = _object(archive.read("report.json"))
        require(all(report[k] == value for k, value in expected.items()), "Wrong baseline")
        cases = report["cases"]
        require(
            isinstance(cases, dict)
            and cases
            and all(
                ID.fullmatch(name)
                and isinstance(checks, dict)
                and checks
                and all(ID.fullmatch(key) for key in checks)
                for name, checks in cases.items()
            ),
            "Empty or malformed baseline",
        )
        require(not _failures(archive, {"cases": cases}, report), "Failing baseline assertions")


def readiness(repo: str, branch: str, workflow: str, blob: str, job: str, step: str) -> Record:
    """Check the manager's ability to retrieve a recent baseline independently of agent health."""
    try:
        require(
            REPO.fullmatch(repo)
            and WORKFLOW.fullmatch(workflow)
            and SHA.fullmatch(blob)
            and branch.strip()
            and job.strip()
            and step.strip(),
            "Invalid baseline settings",
        )
        base = "repos/" + repo
        endpoint = f"{base}/branches/{quote(branch, safe='')}"
        head = _object(_get(endpoint))["commit"]["sha"]
        require(SHA.fullmatch(head), "Invalid base commit")
        source = _workflow_file(base, workflow, head)
        require(source.get("sha") == blob, "Missing or unreviewed baseline workflow")
        latest = _latest(base, repo, head, workflow, None, branch=branch)
        if latest is None:
            return dict(status="untested", head=head, reason="No baseline on the current base tip")
        run_id, attempt = latest["id"], latest["run_attempt"]
        require(
            type(run_id) is int and type(attempt) is int and min(run_id, attempt) > 0,
            "Invalid run ID or attempt",
        )
        brief = dict(repo=repo, workflow=workflow, head=head)
        run = _run(base, brief, run_id, attempt)
        result = dict(
            head=head,
            run=run_id,
            attempt=attempt,
            url=f"https://github.com/{repo}/actions/runs/{run_id}/attempts/{attempt}",
        )
        if run["status"] != "completed":
            return dict(result, status="pending")
        age = (datetime.now(UTC) - datetime.fromisoformat(run["run_started_at"])).total_seconds()
        if age > 7 * 86400:
            return dict(result, status="untested", reason="No baseline in the last seven days")
        native, test = _job(base, run_id, attempt, head, job, step)
        require(
            age >= 0
            and run["conclusion"] == native["conclusion"] == test["conclusion"] == "success",
            "Baseline did not pass",
        )
        data = _archive(base, run_id, attempt, native["id"])
        _check_baseline_archive(
            data,
            dict(checkout_sha=head, repo=repo, run_id=run_id, attempt=attempt, job_id=native["id"]),
        )
        current = _latest(base, repo, head, workflow, None, branch=branch)
        require(
            _object(_get(endpoint))["commit"]["sha"] == head
            and _run(base, brief, run_id, attempt)["conclusion"] == "success"
            and current
            and (current["id"], current["run_attempt"]) == (run_id, attempt),
            "Baseline changed during inspection",
        )
        return dict(result, status="ready")
    except EvidenceError as exc:
        return dict(status="blocked", reason=str(exc))
    except (
        OSError,
        ValueError,
        IndexError,
        KeyError,
        TypeError,
        RecursionError,
        zipfile.BadZipFile,
        RuntimeError,
        zlib.error,
        EOFError,
    ):
        return dict(status="blocked", reason="Missing or malformed baseline evidence")
