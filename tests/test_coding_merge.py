"""Run the bundled publisher's merge gate with real local Git and offline service doubles."""

import json
import os
import subprocess

import pytest

from enso import fleet_workflow

PR = "https://github.com/example/app/pull/7"
BRANCH = "agent/app-7"
GH = r"""
set -eu
head=$(git --git-dir="$remote" rev-parse refs/heads/agent/app-7)
tip=$(git --git-dir="$remote" rev-parse refs/heads/develop)
case "$1 $2" in
  'pr view')
    case "$7" in
      baseRefName) echo develop;;
      headRefOid) echo "$head";;
      headRefName,isCrossRepository) echo "${source:-agent/app-7}";;
      state) if test -e "$home/merged"; then echo MERGED; else echo OPEN; fi;;
      mergeable) echo MERGEABLE;;
      mergeCommit) echo "${integration:-$head}";;
      *) exit 9;;
    esac;;
  'pr ready') ;;
  'pr merge')
    test "${!#}" = "$head"
    test "$(tail -1 "$home/checks")" = "$head"
    echo "$head" > "$home/merged";;
  'api '*)
    case "$*" in
      */git/ref/heads/develop*) echo "$tip";;
      */compare/*) git merge-base "$tip" "$head";;
      */check-runs*)
        [[ "$*" == *"/commits/$head/"* ]]
        echo "$head" >> "$home/checks"
        echo '[{"name":"suite","status":"completed","conclusion":"success"}]'
        if test -n "${fail:-}"; then
          echo '[{"name":"lint","status":"completed","conclusion":"failure"}]'
        fi
        if test -n "${moving:-}" && ! test -e "$home/moved"; then
          git --git-dir="$remote" update-ref refs/heads/develop "$moving"
          touch "$home/moved"
        fi;;
      */issues/7*) echo "${labels:-[]}";;
      */status*) echo '[]';;
      *) exit 10;;
    esac;;
  *) exit 11;;
esac
"""

ENSO = r"""
case "$1 $2" in
  'task show')
    if test -n "${receipt:-}"; then
      printf '{"refs":[{"kind":"commit","value":"%s"}],"events":[' "$integration"
      printf '{"kind":"ref","actor":"%s","payload":{"kind":"commit","value":"%s"}}],' \
        "$receipt" "$integration"
    else
      printf '{"refs":[],'
    fi
    printf '"contract":{"route":"%s","outputs":[{"stage":"pm","valid":true,"revision":1,' \
      "${route:-short}"
    printf '"data":"%s"}]}}\n' "${brief:-Ready}";;
  'task note') ;;
  'task ref') echo "$5" >> "$home/refs";;
  *) exit 12;;
esac
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("ENSO_FLEET_DIR", str(tmp_path / "fleet"))
    package = fleet_workflow.prepare_coding("test")
    scripts = fleet_workflow.package(package)["scripts"]
    folder = tmp_path / "project"
    (folder / "state").mkdir(parents=True)
    for name in ("common.sh", "stage_output.py", "merge-pr.sh", "reconcile_merge.py"):
        (folder / name).write_text(scripts[name])
    (folder / "workflow.env").write_text("")
    for name, body in (("gh", GH), ("enso", ENSO)):
        path = tmp_path / name
        path.write_text("#!/bin/bash\n" + body)
        path.chmod(0o700)
    remote = tmp_path / "origin.git"
    tree = tmp_path / "tree"
    tree.mkdir()
    env = dict(
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        HOME=str(tmp_path),
        GIT_CONFIG_NOSYSTEM="1",
        ENSO_TASK_DIR=str(tree),
        ENSO_TASK="APP-7",
        ENSO_WORKSPACE="test",
        ENSO_BIN=str(tmp_path / "enso"),
        WORKFLOW_CI_WAIT="1",
        WORKFLOW_BASE="develop",
        WORKFLOW_REPO="example/app",
        remote=str(remote),
        home=str(tmp_path),
    )

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tree, env=env, text=True).strip()

    def commit(filename, value):
        (tree / filename).write_text(value)
        git("add", ".")
        git("commit", "-qm", value)
        return git("rev-parse", "HEAD")

    git("init", "--bare", "-q", str(remote))
    git("init", "-qb", "develop")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.org")
    git("remote", "add", "origin", str(remote))
    commit("shared", "base")
    git("branch", "task")
    return git, commit, env, folder


def run(project, *, conflict=False, **options):
    git, commit, env, folder = project
    tip = commit("shared", "updated")
    git("push", "-q", "origin", "develop")
    if options.pop("moving", False):
        options["moving"] = commit("another", "again")
        git("push", "-q", "origin", "HEAD:refs/heads/next")
    git("checkout", "-q", "task")
    head = commit("shared" if conflict else "task", "feature")
    git("push", "-q", "origin", "HEAD:refs/heads/" + BRANCH)
    state = folder / "state/APP-7.json"
    state.write_text(json.dumps(dict(head=head, pr=PR, branch=BRANCH)))
    result = subprocess.check_output(
        ["bash", folder / "merge-pr.sh"],
        cwd=folder,
        env={**env, **options},
        text=True,
        timeout=25,
    )
    return json.loads(result), head, tip, json.loads(state.read_text())


def test_behind_refreshes_and_rechecks_ci(project, tmp_path):
    result, head, tip, state = run(project, moving=True)
    git = project[0]
    assert result["outcome"] == "advance"
    assert state["reviewed_head"] == head
    first, second = (tmp_path / "checks").read_text().splitlines()
    assert git("rev-parse", first + "^1") == head
    assert git("rev-parse", first + "^2") == tip
    assert git("rev-parse", second + "^1") == first
    assert git("rev-parse", second + "^2") == git("rev-parse", "develop")
    assert state["head"] == second == (tmp_path / "merged").read_text().strip()


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (dict(conflict=True), "return"),
        (dict(WORKFLOW_MERGE_REFRESH="off"), "return"),
        (dict(WORKFLOW_MERGE_REFRESHES="0"), "block"),
        (dict(brief="Do not merge"), "block"),
        (dict(source="another/branch"), "block"),
        (dict(ENSO_IOS_MERGE="run"), "return"),
        (dict(route="full"), "return"),
    ],
)
def test_no_unauthorized_refresh(project, tmp_path, kwargs, expected):
    result, head, _, state = run(project, **kwargs)
    assert result["outcome"] == expected
    assert state["head"] == head == project[0]("rev-parse", "HEAD")
    assert not (tmp_path / "merged").exists()
    assert not (tmp_path / "checks").exists()
    assert not project[0]("status", "--porcelain")


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (dict(fail="yes"), "return"),
        (dict(moving=True, WORKFLOW_MERGE_REFRESHES="1"), "block"),
    ],
)
def test_failed_checks_and_continuous_base_movement(project, tmp_path, kwargs, expected):
    result, head, _, state = run(project, **kwargs)
    assert result["outcome"] == expected
    assert state["head"] != head
    assert (tmp_path / "checks").read_text().splitlines() == [state["head"]]
    assert not (tmp_path / "merged").exists()


def test_isolated_database_refresh_matches_new_commit(project, tmp_path):
    folder = project[3]
    (folder / "preview_db.py").write_text("""
from pathlib import Path
import sys
with (Path(__file__).parent / "actions").open("a") as stream:
    print(*sys.argv[1:], file=stream)
""")
    for helper in ("production-db", "main-merge-check"):
        program = folder / helper
        program.write_text('#!/bin/sh\ntouch "$home/production"\nexit 1\n')
        program.chmod(0o700)
    result, _, _, state = run(project, WORKFLOW_PREVIEW_DB="isolated")
    assert result["outcome"] == "advance"
    assert not (tmp_path / "production").exists()
    assert (folder / "actions").read_text().splitlines() == [
        f"before-push {BRANCH} {state['head']}",
        f"after-push {BRANCH} {state['head']}",
        f"cleanup {BRANCH}",
    ]


def test_isolated_database_failure_stops_before_push(project, tmp_path):
    (project[3] / "preview_db.py").write_text("raise SystemExit(1)")
    result, head, _, state = run(project, WORKFLOW_PREVIEW_DB="isolated")
    assert result["outcome"] == "block"
    assert state["head"] == head == project[0]("rev-parse", "HEAD")
    assert not (tmp_path / "merged").exists()
    assert not (tmp_path / "checks").exists()


def external(project, *, edits=False, reverted=False, **options):
    git, commit, env, folder = project
    commit("shared", "upstream")
    git("checkout", "-q", "task")
    reviewed = commit("task", "reviewed")
    git("merge", "-q", "--no-edit", "develop")
    if edits:
        commit("task", "unreviewed")
    git("push", "-q", "origin", "HEAD:refs/heads/" + BRANCH)
    git("checkout", "-q", "develop")
    git("merge", "-q", "--no-ff", "--no-edit", "task")
    merged = git("rev-parse", "HEAD")
    if reverted:
        git("revert", "-m", "1", "--no-edit", merged)
    git("push", "-q", "origin", "develop")
    git("checkout", "-q", "--detach", reviewed)
    (folder.parent / "merged").write_text("already merged")
    (folder / "state/APP-7.json").write_text(json.dumps(dict(head=reviewed, pr=PR, branch=BRANCH)))
    result = subprocess.check_output(
        ["bash", folder / "merge-pr.sh"],
        cwd=folder,
        env={**env, "ENSO_PROJECT": "APP", "integration": merged, **options},
        text=True,
        timeout=25,
    )
    assert (folder.parent / "merged").read_text() == "already merged"
    assert git("rev-parse", "HEAD") == reviewed
    assert not git("status", "--porcelain")
    return json.loads(result), merged


def test_reconcile_external_clean_merge(project, tmp_path):
    result, merged = external(project)
    assert result["outcome"] == "advance", result
    assert (tmp_path / "refs").read_text().splitlines() == [merged]
    assert (tmp_path / "checks").read_text().splitlines() == [project[0]("rev-parse", "task")]


@pytest.mark.parametrize(
    "opts",
    [
        {"route": "full"},
        {"reverted": True},
        {"brief": "Do not merge"},
        {"edits": True},
        {"fail": "yes"},
        {"source": "different"},
        {"labels": '["do not merge"]'},
        {"edits": True, "receipt": "job:test:qa"},
        {"WORKFLOW_MERGE_RECOVERY": "report"},
        {"WORKFLOW_QA_PLATFORM": "ios"},
    ],
)
def test_reconcile_refuses_unverified(project, tmp_path, opts):
    result, _ = external(project, **opts)
    assert result["outcome"] == "block", result
    assert not (tmp_path / "refs").exists()


@pytest.mark.parametrize("answer", ["pass", "stale", "pending"])
def test_integrated_revision_receipts(project, tmp_path, answer):
    folder = tmp_path / ".enso/recovery/test/APP"
    folder.mkdir(parents=True)
    for name in ("merge-review", "merge-qa"):
        program = folder / name
        program.write_text(
            f"""#!/usr/bin/env python3
import json,sys
from pathlib import Path
req=json.load(sys.stdin)
Path(req["stage"]+".json").write_text(json.dumps(req))
choice = {answer!r} if req["stage"]=="merge-qa" else "pass"
if choice=="stale":req["merged"]="stale"
print(json.dumps(dict(request=req,passed=True,pending=choice=="pending")))
"""
        )
        program.chmod(0o700)
    result, merged = external(project, edits=True)
    assert result["outcome"] == ("advance" if answer == "pass" else "block"), result
    for stage in ("merge-review", "merge-qa"):
        assert json.loads((folder / (stage + ".json")).read_text())["merged"] == merged
    assert (tmp_path / "refs").exists() == (answer == "pass")
    if answer == "pending":
        assert result["message"].startswith("Integration pending: ")


def test_operator_receipt_still_works(project):
    result, _ = external(project, edits=True, receipt="user:operator")
    assert result["outcome"] == "advance"


def test_observation_is_not_approval(project, tmp_path):
    result, merged = external(project, edits=True)
    assert result["outcome"] == "block"
    assert json.loads((project[3] / "state/APP-7.observed.json").read_text())["merged"] == merged
    assert not (tmp_path / "refs").exists()


def test_recheck_tip_after_external_ci(project, tmp_path):
    result, _ = external(project, moving=project[0]("rev-parse", "develop"))
    assert result["message"].startswith("Integration pending:")
    assert not (tmp_path / "refs").exists()
