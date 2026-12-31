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
      mergeCommit) echo "$head";;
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
      */status*) echo '[]';;
      *) exit 10;;
    esac;;
  *) exit 11;;
esac
"""

ENSO = r"""
case "$1 $2" in
  'task show')
    printf '{"contract":{"route":"%s","outputs":[{"stage":"pm","valid":true,"revision":1,' \
      "${route:-short}"
    printf '"data":"%s"}]}}\n' "${brief:-Ready}";;
  'task note'|'task ref') ;;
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
    for name in ("common.sh", "stage_output.py", "merge-pr.sh"):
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
