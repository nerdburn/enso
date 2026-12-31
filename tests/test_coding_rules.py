"""Protected settings and inherited changes in the bundled coding workflow."""

import json
import os
import runpy
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from enso import fleet_workflow

SOURCE = Path(fleet_workflow.__file__).parent / "bundled/coding/standard"


class RulesReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.repo = self.home / "task checkout"
        self.repo.mkdir()
        self.git("init", "-qb", "target")
        self.git("config", "user.email", "test@example.org")
        self.git("config", "user.name", "Test")
        self.commit("original")
        start = self.git("rev-parse", "HEAD")
        self.git("branch", "task")
        self.commit("inherited")
        self.git("update-ref", "refs/remotes/origin/target", "HEAD")
        self.git("checkout", "-q", "task")
        with sqlite3.connect(self.home / "enso.db") as db:
            db.execute("CREATE TABLE _enso_worktrees(ref,path,start_revision)")
            db.execute("INSERT INTO _enso_worktrees VALUES(?,?,?)", ("T-1", str(self.repo), start))
        for name in ("rules-review.sh", "common.sh", "stage_output.py"):
            shutil.copy(SOURCE / name, self.home)
        self.program("enso", "echo '{}'\n")
        self.program("timeout", 'shift; exec "$@"\n')
        self.program(
            "claude",
            'cat > "$HOME/prompt"\n'
            'echo \'{"structured_output":{"verdict":"escalate","reason":"model called"}}\'\n',
        )
        (self.home / "workflow.env").write_text(
            'WORKFLOW_BASE=target\nENSO_WORKSPACE=test\nENSO_BIN="$HOME/enso"\n'
        )

    def program(self, name, body):
        p = self.home / name
        p.write_text("#!/bin/sh\n" + body)
        p.chmod(0o755)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], text=True).strip()

    def commit(self, text):
        (self.repo / "package.json").write_text(text + "\n")
        self.git("add", ".")
        self.git("commit", "-qm", text)

    def review(self, paths="package.json"):
        env = dict(
            os.environ,
            HOME=str(self.home),
            ENSO_HOME=str(self.home),
            PATH=f"{self.home}:{os.environ['PATH']}",
            RULES_REVIEW_DRY="1",
            RULES_REVIEW_MSG=f"Changed tests or check files need approval: {paths}. "
            "Review them, then run enso workflow approve-rules T-1.",
        )
        return subprocess.check_output(
            ["bash", self.home / "rules-review.sh", "T-1"], env=env, text=True
        ).strip()

    def test_inherited_only_with_target_advance(self):
        self.git("merge", "--ff-only", "target")
        self.git("checkout", "-q", "target")
        self.commit("later target edit")
        self.git("update-ref", "refs/remotes/origin/target", "HEAD")
        self.git("checkout", "-q", "task")
        self.assertTrue(self.review().startswith("approve:"))
        self.assertFalse((self.home / "prompt").exists())

    def test_manual_conflict_resolution_reaches_reviewer(self):
        self.commit("task edit")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("merge", "--no-edit", "target")
        self.commit("resolved differently")
        self.assertEqual(self.review(), "escalate: model called")
        prompt = (self.home / "prompt").read_text()
        self.assertIn("-inherited\n+resolved differently", prompt)
        self.assertNotIn("-original", prompt)

    def test_own_edit_after_taking_a_reviewed_fix_still_needs_review(self):
        # The task merged the target's reviewed edit, then changed the same file itself:
        # only its own edit is shown, and it is not approved as inherited.
        self.git("merge", "--ff-only", "target")
        self.commit("the task's own change to the check")
        self.assertEqual(self.review(), "escalate: model called")
        prompt = (self.home / "prompt").read_text()
        self.assertIn("-inherited\n+the task's own change to the check", prompt)
        self.assertNotIn("-original", prompt)

    def test_missing_remote_uses_trusted_start(self):
        self.git("merge", "--ff-only", "target")
        self.git("update-ref", "-d", "refs/remotes/origin/target")
        self.assertEqual(self.review(), "escalate: model called")
        self.assertIn("-original\n+inherited", (self.home / "prompt").read_text())

    def test_unresolved_path_cannot_be_autoapproved(self):
        self.assertIn("Could not verify", self.review("missing.json"))
        self.assertFalse((self.home / "prompt").exists())

    def test_project_policy_only_covers_verified_settings(self):
        with (self.home / "workflow.env").open("a") as f:
            f.write("export WORKFLOW_SETTINGS_REVIEW=auto\n")
        self.commit("task edit")
        self.assertIn("approve: Settings-only", self.review())
        self.assertIn("escalate:", self.review("package.json, missing"))
        ci = self.repo / ".github/workflows"
        ci.mkdir(parents=True)
        (ci / "test.yml").write_text("changed")
        self.commit("also changes CI")
        self.assertIn("escalate:", self.review("package.json, .github/workflows/test.yml"))


def test_preview_links_require_project_and_current_branch(monkeypatch):
    monkeypatch.setenv("WORKFLOW_REPO", "org/app")
    monkeypatch.setenv("WORKFLOW_CLIENT_TEAM", "team")
    monkeypatch.setenv("WORKFLOW_CLIENT_PREVIEWS", '{"app":["prj_app","/member"]}')
    links = runpy.run_path(str(SOURCE / "client_previews.py"))["client_links"]
    pr = "https://github.com/org/app/pull/7"
    host = "app-git-branch-team.vercel.app"
    urls = ["https://" + host]
    deployment = dict(
        projectId="prj_app",
        readyState="READY",
        target="preview",
        meta={"githubCommitSha": "abc", "githubCommitRef": "branch"},
    )

    def service(path):
        if path == "/v4/aliases/" + host:
            return dict(
                alias=host,
                projectId="prj_app",
                deploymentId="dep",
                protectionBypass={"example": {"scope": "shareable-link"}},
            )
        assert path == "/v13/deployments/dep"
        return deployment

    monkeypatch.setitem(links.__globals__, "vercel", service)
    monkeypatch.setattr(
        subprocess,
        "check_output",
        lambda *a, **kw: json.dumps({"headRefOid": "abc", "headRefName": "branch"}),
    )
    assert links(pr, urls) == [urls[0] + "/member?_vercel_share=example"]
    assert links(pr.replace("/org/", "/other/"), urls) == []
    assert links(pr, ["https://app-git-branch-other.vercel.app"]) == []
    deployment["target"] = "production"
    assert links(pr, urls) == []
    deployment["target"] = "preview"
    deployment["meta"]["githubCommitSha"] = "old"
    assert links(pr, urls) == []
