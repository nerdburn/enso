"""Read-only review of targeted iOS evidence for one published PR head."""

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

MAX_ARCHIVE = 32 * 1024 * 1024
MAX_JSON = 128 * 1024
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
SHA = re.compile(r"[0-9a-f]{40}")
Record = dict[str, Any]


class EvidenceError(ValueError):
    """A safe diagnostic for the operator. Never include candidate output."""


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


def _get(endpoint: str) -> bytes:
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
    except OSError, subprocess.SubprocessError:
        raise EvidenceError(
            "GitHub read failed. Check gh, access and artifact availability"
        ) from None


def _brief(path: Path) -> Record:
    with path.open("rb") as stream:
        data = stream.read(MAX_JSON + 1)
    require(len(data) <= MAX_JSON, "Brief too large")
    brief = _object(data)
    require(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9._-]*", brief["repo"]),
        "Invalid repository",
    )
    require(type(brief["pr"]) is int and brief["pr"] > 0, "Invalid PR")
    require(
        SHA.fullmatch(brief["head"]) and SHA.fullmatch(brief["workflow_blob"]),
        "Expected full head and workflow blob SHAs",
    )
    require(re.fullmatch(r"[A-Za-z0-9_-]+\.ya?ml", brief["workflow"]), "Invalid workflow filename")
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


def _check_head(base: str, brief: Record) -> None:
    pr = _object(_get(f"{base}/pulls/{brief['pr']}"))
    require(
        pr["state"] == "open"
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
    require(len(matches) == 1, f"Expected one matching entry in {key}")
    return matches[0]


def _archive(base: str, run_id: int, attempt: int, job_id: int) -> bytes:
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


def _failures(archive: zipfile.ZipFile, brief: Record, report: Record) -> list[str]:
    """Read only named entries in memory. Never extract candidate paths."""
    cases = report["cases"]
    require(
        isinstance(cases, dict) and cases.keys() == brief["cases"].keys(),
        "Journey list differs from reviewed brief",
    )
    failures = []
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
        png = archive.read(image)
        require(
            png.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            and png.endswith(b"IEND\xaeB\x60\x82"),
            f"Missing or incomplete PNG for {name}",
        )
    return failures


def inspect(path: Path, run_id: int, attempt: int) -> Record:
    """Check one latest attempt. No task, signoff or merge state changes."""
    require(run_id > 0 and attempt > 0, "Expected a positive run ID and attempt")
    brief = _brief(path)
    base = "repos/" + brief["repo"]
    _check_head(base, brief)
    run = _run(base, brief, run_id, attempt)
    workflow = _object(_get(f"{base}/contents/{run['path']}?ref={brief['head']}"))
    require(
        workflow["type"] == "file" and workflow["sha"] == brief["workflow_blob"],
        "Unreviewed workflow revision",
    )
    link = f"https://github.com/{brief['repo']}/actions/runs/{run_id}/attempts/{attempt}"
    result = dict(task=brief["task"], head=brief["head"], url=link)
    if run["status"] != "completed":
        return dict(result, status="pending")
    job = _one(f"{base}/actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs", brief["job"])
    require(
        job["head_sha"] == brief["head"] and job["run_id"] == run_id and type(job["id"]) is int,
        "Job mismatch",
    )
    require(
        job["status"] == "completed"
        and job["conclusion"] in ("failure", "success")
        and job["steps"],
        "Native job unavailable or skipped",
    )
    steps = [step for step in job["steps"] if step["name"] == brief["step"]]
    require(
        len(steps) == 1
        and steps[0]["status"] == "completed"
        and steps[0]["conclusion"] in ("success", "failure"),
        "Required test step absent or skipped",
    )
    data = _archive(base, run_id, attempt, job["id"])
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        report = _report(archive, brief, run_id, attempt, job["id"])
        failed = _failures(archive, brief, report)
    # A rerun or a push while downloading invalidates even a complete report.
    require(
        _run(base, brief, run_id, attempt)["status"] == "completed", "Run changed during review"
    )
    _check_head(base, brief)
    if failed:
        return dict(result, status="failed", journeys=failed)
    require(
        steps[0]["conclusion"] == job["conclusion"] == run["conclusion"] == "success",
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
