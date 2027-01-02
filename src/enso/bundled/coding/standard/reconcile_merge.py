"""Verify a previously merged PR without executing anything from its checkout."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


class HoldError(Exception):
    """A decision or new evidence is necessary."""


class PendingError(Exception):
    """Evidence may arrive on a later maintenance tick."""


def run(*args: str) -> str:
    return subprocess.check_output(
        args,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=60,
        env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"},
    ).rstrip("\n")


def git(*args: str) -> str:
    return run("git", *args)


def api(path: str) -> str:
    return "repos/" + os.environ["WORKFLOW_REPO"] + "/" + path


def ci(sha: str) -> None:
    """Require complete, passing evidence for this SHA, including paginated runs."""

    def rows(endpoint: str, query: str) -> list[dict]:
        data = run(
            "gh", "api", "--paginate", api(f"commits/{sha}/{endpoint}?per_page=100"), "--jq", query
        )
        if not data:
            raise PendingError("GitHub did not return CI evidence")
        return [item for line in data.splitlines() for item in json.loads(line)]

    checks = rows("check-runs", "[.check_runs[] | {name,status,conclusion}]")
    statuses = rows("status", "[.statuses[] | {context,state}]")
    good = {"success", "skipped", "neutral"}
    if any(c["status"] == "completed" and c["conclusion"] not in good for c in checks) or any(
        s["state"] in {"error", "failure"} for s in statuses
    ):
        raise HoldError("CI failed on the landed revision. Check the integration before closure.")
    if (
        not any(c["conclusion"] == "success" for c in checks)
        or any(c["status"] != "completed" for c in checks)
        or any(s["state"] != "success" for s in statuses)
    ):
        raise PendingError("waiting for CI on the landed revision")


def replay(commit: str, parents: list[str]) -> bool:
    if len(parents) != 2:
        return False
    try:
        return git("merge-tree", "--write-tree", *parents) == git("rev-parse", commit + "^{tree}")
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return False
        raise


def clean_updates(reviewed: str, head: str, base: str) -> bool:
    """Only first-parent chains of reproducible merges from the actual target qualify."""
    for _ in range(32):
        if head == reviewed:
            return True
        parents = git("show", "-s", "--format=%P", head).split()
        if not replay(head, parents) or git("merge-base", parents[1], base) != parents[1]:
            return False
        head = parents[0]
    return False


def integrated(reviewed: str, head: str, merged: str, base: str) -> tuple[bool, str]:
    tip = run("gh", "api", api("git/ref/heads/" + base), "--jq", ".object.sha")
    if not re.fullmatch("[0-9a-f]{40}", tip):
        raise PendingError("cannot read the current target")
    git("fetch", "-q", "--no-tags", "origin", "refs/heads/" + base)
    if git("rev-parse", "FETCH_HEAD") != tip:
        raise PendingError("the target moved during verification")
    parents = git("show", "-s", "--format=%P", merged).split()
    if len(parents) != 2 or parents[1] != head or not replay(merged, parents):
        raise HoldError("The recorded integration is not a reproducible two-parent merge.")
    if git("merge-base", reviewed, head) != reviewed:
        raise HoldError("The landed revision does not contain the reviewed commit.")
    if git("merge-base", merged, tip) != merged:
        raise HoldError("The merge is absent from the configured base.")
    # A later change to an integrated file may be a revert. Never infer delivery then.
    touched = git("diff", "--no-renames", "--name-only", "-z", parents[0], merged)
    later = git("log", "--first-parent", "--format=%H", merged + ".." + tip)
    if (
        not touched
        or len(later.splitlines()) > 500
        or git("rev-parse", f"{tip}~{len(later.splitlines())}") != merged
    ):
        raise HoldError("Cannot establish the delivered change against the current target.")
    if later:
        changes = git(
            "log",
            "--first-parent",
            "--diff-merges=first-parent",
            "--no-renames",
            "--format=",
            "--name-only",
            "-z",
            merged + ".." + tip,
        )
        if set(touched.split("\0")).intersection(changes.split("\0")) - {""}:
            raise HoldError("An integrated file changed again. Check for a revert or later edits.")
    return clean_updates(reviewed, head, parents[0]), tip


def verify_delta(payload: dict) -> None:
    """Delegate fresh review and QA only to explicitly installed trusted verifiers."""
    home = Path(os.environ.get("ENSO_HOME", str(Path.home() / ".enso")))
    root = home / "recovery" / os.environ["ENSO_WORKSPACE"] / os.environ["ENSO_PROJECT"]
    for stage in ("merge-review", "merge-qa"):
        handler = root / stage
        if not handler.is_file() or handler.resolve() != handler:
            raise HoldError(
                f"Extra edits or resolved conflicts require {stage} on the integrated commit."
            )
        for path in (handler, root, root.parent, root.parent.parent):
            info = path.lstat()
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise HoldError("Unsafe integration verifier permissions.")
        if not handler.stat().st_mode & stat.S_IXUSR:
            raise HoldError("Integration verifier is not executable.")
        request = dict(payload, stage=stage)
        proc = subprocess.run(
            [str(handler)],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=300,
            cwd=root,
            env={k: os.environ[k] for k in ("HOME", "PATH", "ENSO_HOME") if k in os.environ},
        )
        if proc.returncode or len(proc.stdout) > 8192:
            raise HoldError(f"{stage} failed on the integrated revision.")
        reply = json.loads(proc.stdout)
        if reply.get("request") != request:
            raise HoldError(f"Stale {stage} verification.")
        if reply.get("pending") is True:
            raise PendingError(f"waiting for {stage}")
        if reply.get("passed") is not True:
            raise HoldError(f"{stage} rejected the integrated revision.")


def check_holds(pr: str) -> None:
    issue = json.loads(
        run("gh", "api", api("issues/" + pr.rsplit("/", 1)[-1]), "--jq", "[.labels[].name]")
    )
    held = {"hold", "no-agent", "do-not-merge", "needs-human", "paused"}
    if not isinstance(issue, list) or any(
        label.lower().replace(" ", "-") in held for label in issue
    ):
        raise HoldError("A pull request hold requires a decision.")


def observe(task: str, pr: str, approved: str, head: str, merged: str) -> None:
    """Keep the GitHub observation separate from an accepted task reference."""
    if not re.fullmatch("[A-Z][A-Z0-9]+-[0-9]+", task):
        raise HoldError("Invalid task identifier.")
    root = Path(__file__).resolve().parent / "state"
    if root.is_symlink() or not root.is_dir():
        raise HoldError("Missing publication state.")
    with tempfile.NamedTemporaryFile("w", dir=root, delete=False) as out:
        json.dump(dict(pr=pr, reviewed=approved, landed=head, merged=merged), out)
    os.replace(out.name, root / (task + ".observed.json"))


def verify(approved: str, head: str, merged: str, pr: str) -> str:
    env = os.environ
    if not all(re.fullmatch("[0-9a-f]{40}", oid) for oid in (approved, head, merged)):
        raise HoldError("Invalid integration identifiers.")
    task = env["ENSO_TASK"]
    observe(task, pr, approved, head, merged)
    data = json.loads(
        run(env["ENSO_BIN"], "task", "show", task, "--workspace", env["ENSO_WORKSPACE"], "--json")
    )
    contract = data["contract"]
    refs = data.get("refs", [])
    # The legacy operator override is handled separately by the caller.
    if (
        contract["route"] != "short"
        or env.get("ENSO_IOS_MERGE")
        or env.get("WORKFLOW_QA_PLATFORM") == "ios"
        or env.get("WORKFLOW_MERGE_REFRESH") == "off"
    ):
        raise HoldError("The changed head requires fresh approval or exact-head evidence.")
    if any(r["kind"] == "url" and "/pull/" in r["value"] and r["value"] != pr for r in refs):
        raise HoldError("Multiple pull requests are linked. Verify the remaining deliveries.")
    base = env["WORKFLOW_BASE"]
    check_holds(pr)
    mechanical, tip = integrated(approved, head, merged, base)
    ci(head)
    if not mechanical:
        verify_delta(
            dict(
                task=task,
                workspace=env["ENSO_WORKSPACE"],
                project=env["ENSO_PROJECT"],
                pr=pr,
                base=base,
                reviewed=approved,
                landed=head,
                merged=merged,
            )
        )
    check_holds(pr)
    if run("gh", "api", api("git/ref/heads/" + base), "--jq", ".object.sha") != tip:
        raise PendingError("target changed during verification")
    return "verified base updates" if mechanical else "verified integration review and QA"


if __name__ == "__main__":
    try:
        print(verify(*sys.argv[1:]))
    except HoldError as exc:
        print(exc)
        sys.exit(1)
    except PendingError as exc:
        print(exc)
        sys.exit(2)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        print("integration evidence unavailable")
        sys.exit(2)
