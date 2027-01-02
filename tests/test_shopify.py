"""Offline contract with Shopify CLI 5.2 JSON, a bare Git remote and fake GitHub."""

import json
import os
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from enso import fleet, fleet_workflow, shopify_starter
from enso.cli import app

PR = "https://github.com/example/store/pull/7"
URL = "https://sample.myshopify.com/?preview_theme_id=42"
LIVE = {"id": "1", "role": "live", "name": "storefront"}
PREVIEW = {"id": "42", "role": "unpublished", "name": "enso/SHOP-1"}
FAKE = r"""
import os,sys,json
from pathlib import Path
root=Path.home()
def read(name):
    return json.loads((root/name).read_text())
def write(name,data):
    (root/name).write_text(json.dumps(data))
args=sys.argv[1:]
def value(flag):
    return args[args.index(flag)+1]
if sys.argv[0].endswith("gh"):
    if args[1]=="view":
        if "--jq" in args:
            print(read("pr")[value("--jq")[1:]])
        else:
            print(json.dumps(read("pr")))
    if args[1]=="comment":
        (root/"comment").write_text(value("--body"))
    if args[1]=="list":
        print("main\thttps://github.com/example/store/pull/7")
else:
    assert os.environ["SHOPIFY_CLI_THEME_TOKEN"]=="fictional-token"
    assert not any(key.startswith("SHOPIFY_FLAG") for key in os.environ)
    assert value("--store")=="sample.myshopify.com" and "--no-input" in args
    assert not set(args).intersection({"--live","--publish","--allow-live","fictional-token"})
    assert not (Path.cwd()/"shopify.theme.toml").exists()
    themes=read("themes")
    with (root/"calls").open("a") as log:
        print(" ".join(args),file=log)
    if args[1]=="list":
        if (root/"deny").exists():
            sys.exit("secret=fictional-token")
        print(json.dumps(dict(themes=themes)))
    elif args[1]=="push":
        target=Path(value("--path"))
        assert (target/"layout/theme.liquid").read_text()=="reviewed"
        assert not (target/"shopify.theme.toml").exists() and not (target/".env").exists()
        if "--unpublished" in args:
            assert value("--theme")=="enso/SHOP-1"
            themes.append(dict(id="42",role="unpublished",name=value("--theme")))
            write("themes",themes)
        else:
            assert value("--theme")=="42"
        status="partial" if (root/"partial").exists() else "success"
        print(json.dumps(dict(theme=themes[-1],status=status,issues=[])))
        sys.exit(int(status=="partial"))
    elif args[1]=="delete":
        assert "--force" in args and value("--theme")=="42"
        write("themes",themes[:-1])
    elif args[1]=="pull":
        assert value("--theme")=="1"
        dest=Path(value("--path"))
        for file,content in read("live").items():
            (dest/file).parent.mkdir(parents=True,exist_ok=True)
            (dest/file).write_text(content)
    else:
        raise AssertionError(args)
"""


def git(path, *args):
    return subprocess.check_output(["git", *args], cwd=path, text=True).strip()


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(home) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("SHOPIFY_FLAG_ALLOW_LIVE", "true")
    scripts = home / "project"
    scripts.mkdir()
    for name, content in fleet_workflow.coding_scripts().items():
        (scripts / name).write_text(content)
    for exe in ("shopify", "gh"):
        path = home / exe
        path.write_text("#!" + sys.executable + "\n" + FAKE)
        path.chmod(0o700)
    (home / "enso").write_text("""#!/bin/sh
echo '{"title":"Theme test"}'
""")
    (home / "enso").chmod(0o700)
    (scripts / "shopify.token").write_text("fictional-token\n")
    (scripts / "shopify.token").chmod(0o600)
    repo = home / "repo"
    repo.mkdir()
    git(home, "init", "--bare", "-b", "main", "origin")
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "remote", "add", "origin", str(home / "origin"))
    for file in (
        "layout/theme.liquid",
        ".github/workflows/theme-check.yml",
        "shopify.theme.toml",
        ".env",
    ):
        (repo / file).parent.mkdir(parents=True, exist_ok=True)
        (repo / file).write_text("base")
    git(repo, "add", "-f", ".")
    git(repo, "commit", "-m", "base")
    git(repo, "push", "origin", "main")
    git(repo, "switch", "-c", "work")
    (repo / "layout/theme.liquid").write_text("reviewed")
    git(repo, "commit", "-am", "candidate")
    head = git(repo, "rev-parse", "HEAD")
    (home / "pr").write_text(
        json.dumps(
            dict(
                headRefName="agent/shop-1",
                headRefOid=head,
                baseRefName="main",
                isCrossRepository=False,
                state="OPEN",
            )
        )
    )
    (home / "themes").write_text(json.dumps([LIVE]))
    (scripts / "workflow.env").write_text("")
    for key, value in dict(
        ENSO_BIN="enso",
        ENSO_TASK_DIR=str(repo),
        ENSO_TASK="SHOP-1",
        ENSO_WORKSPACE="test",
        ENSO_PROJECT="SHOP",
        WORKFLOW_REPO="example/store",
        WORKFLOW_REPO_DIR=str(repo),
        WORKFLOW_BASE="main",
        WORKFLOW_AGENT="agent",
        SHOPIFY_FLAG_STORE="sample.myshopify.com",
        WORKFLOW_QA_PLATFORM="shopify",
        WORKFLOW_SHOPIFY_GITHUB="on",
    ).items():
        monkeypatch.setenv(key, value)

    def run(*args, fail=False):
        cmd = (
            ["bash", str(scripts / args[0]), *args[1:]]
            if args[0].endswith(".sh")
            else [sys.executable, "-I", str(scripts / "shopify_theme.py"), *args]
        )
        r = subprocess.run(cmd, cwd=repo, text=True, capture_output=True)
        assert "fictional-token" not in r.stdout + r.stderr
        assert r.returncode == int(fail), (r.stdout, r.stderr)
        return r.stdout

    return run, head


def change_pr(root, **changes):
    p = root / "pr"
    p.write_text(json.dumps(json.loads(p.read_text()) | changes))


def revise(tmp_path):
    repo = tmp_path / "repo"
    git(repo, "commit", "--allow-empty", "-m", "review changes")
    head = git(repo, "rev-parse", "HEAD")
    change_pr(tmp_path, headRefOid=head)
    return head


def test_theme_publish_reuse_and_sweep(project, tmp_path):
    run, head = project
    output = json.loads(run("publish-pr.sh"))
    assert output["outcome"] == "advance" and URL in output["output"]
    assert URL in (tmp_path / "comment").read_text()
    assert run("link", "SHOP-1", PR, head).strip() == URL
    assert URL in run("publish", "SHOP-1", PR, head, "agent/shop-1")
    head = revise(tmp_path)
    assert URL in run("publish", "SHOP-1", PR, head, "agent/shop-1")
    calls = (tmp_path / "calls").read_text()
    assert calls.count("theme push") == 2
    assert calls.count("--unpublished") == 1 and "--theme 42" in calls
    run("sweep")
    assert len(json.loads((tmp_path / "themes").read_text())) == 2
    change_pr(tmp_path, state="CLOSED")
    run("sweep")
    run("sweep")
    assert json.loads((tmp_path / "themes").read_text()) == [LIVE]
    assert (tmp_path / "calls").read_text().count("theme delete") == 1


@pytest.mark.parametrize(
    "rows",
    [
        [LIVE, PREVIEW],
        [LIVE, dict(PREVIEW, name="enso/other")],
        [LIVE, dict(PREVIEW, name="other")],
    ],
)
def test_capacity_and_ownership(project, tmp_path, monkeypatch, rows):
    run, head = project
    monkeypatch.setenv("WORKFLOW_SHOPIFY_PREVIEW_LIMIT", "1")
    monkeypatch.setenv("WORKFLOW_SHOPIFY_THEME_LIMIT", "2")
    (tmp_path / "themes").write_text(json.dumps(rows))
    run("capacity", fail=True)
    run("publish", "SHOP-1", PR, head, "agent/shop-1", fail=True)
    run("sweep")
    calls = (tmp_path / "calls").read_text()
    assert "theme push" not in calls and "theme delete" not in calls


def test_partial_upload_pr_change_and_promoted_theme(project, tmp_path):
    run, head = project
    args = ("publish", "SHOP-1", PR, head, "agent/shop-1")
    run(*args)
    head = revise(tmp_path)
    args = ("publish", "SHOP-1", PR, head, "agent/shop-1")
    (tmp_path / "partial").touch()
    assert "Incomplete" in run(*args, fail=True)
    run("link", "SHOP-1", PR, head, fail=True)
    (tmp_path / "partial").unlink()
    change_pr(tmp_path, headRefOid="a" * 40)
    assert "head moved" in run(*args, fail=True)
    change_pr(tmp_path, headRefOid=head)
    (tmp_path / "themes").write_text(json.dumps([dict(PREVIEW, role="live")]))
    run(*args, fail=True)
    change_pr(tmp_path, state="MERGED")
    run("cleanup", "SHOP-1", PR, fail=True)
    run("sweep", fail=True)
    assert "theme delete" not in (tmp_path / "calls").read_text()
    (tmp_path / "themes").write_text(json.dumps([LIVE, PREVIEW]))
    run("cleanup", "SHOP-1", PR)
    assert json.loads((tmp_path / "themes").read_text()) == [LIVE]


def test_readiness(project, tmp_path, monkeypatch):
    run, _ = project
    files = {
        "layout/theme.liquid": "base",
        "templates/index.json": "merchant",
        "config/settings_data.json": "merchant",
    }
    (tmp_path / "live").write_text(json.dumps(files))
    assert all(json.loads(run("lore-bridge.sh", "shopify-readiness"))["checks"].values())
    files["snippets/other.liquid"] = "unexpected"
    (tmp_path / "live").write_text(json.dumps(files))
    report = json.loads(run("readiness", fail=True))
    assert report["driftFiles"] == 1 and not report["checks"]["liveTheme"]
    (tmp_path / "deny").touch()
    assert "failed" in run("readiness", fail=True)
    monkeypatch.setenv("WORKFLOW_SHOPIFY_GITHUB", "off")
    run("capacity", fail=True)


def test_starter_is_additive_and_dry_by_default(monkeypatch):
    commands = []

    def command(path, *args):
        commands.append(args)
        if args[:2] == ("gh", "repo"):
            (path / "layout").mkdir()
            (path / "layout/theme.liquid").write_text("stock")
            (path / ".shopifyignore").write_text("fictional-token")
        if "--json" in args:
            return json.dumps(
                dict(
                    issues=[
                        dict(
                            filePath="layout/theme.liquid",
                            severity="error",
                            check="MissingTemplate",
                        ),
                        dict(severity="warning"),
                    ]
                )
            )
        if args[:2] == ("git", "add"):
            assert (
                ".shopifyignore" not in args
                and (path / ".shopifyignore").read_text() == "fictional-token"
            )
            assert (
                "theme check --fail-level error"
                in (path / ".github/workflows/theme-check.yml").read_text()
            )
        return PR

    monkeypatch.setattr(shopify_starter, "command", command)
    result = shopify_starter.starter("example/store", "main", open_pr=False)
    assert "MissingTemplate" in result["baseline"] and "layout/theme.liquid" in result["baseline"]
    assert not any(cmd[0] == "git" for cmd in commands)
    assert shopify_starter.starter("example/store", "main", open_pr=True)["pr"] == PR
    assert sum(cmd[:2] == ("git", "push") for cmd in commands) == 1


def test_fleet_probe(monkeypatch):
    monkeypatch.setattr(fleet, "inventory", lambda: {"test": fleet.Agent("test", "local")})
    monkeypatch.setattr(fleet_workflow, "assignments", lambda a: {"SHOP": {"workspace": "studio"}})

    def remote(a, script, timeout):
        assert "studio/projects/SHOP" in script and "shopify-readiness" in script
        return json.dumps(
            dict(
                themes=2,
                driftFiles=0,
                checks=dict(
                    store=True,
                    liveTheme=True,
                    themeSlots=True,
                    themeCheck=True,
                    githubConnected=False,
                ),
            )
        )

    monkeypatch.setattr(fleet, "remote", remote)
    result = CliRunner().invoke(
        app, ["fleet", "shopify-readiness", "test", "--project", "SHOP", "--json"]
    )
    assert result.exit_code == 1
    assert json.loads(result.stdout)["checks"]["Live theme"]["state"] == "ready"


def test_signoff_requires_opt_in_and_current_head(project, tmp_path, monkeypatch):
    run, _ = project
    assert json.loads(run("publish-pr.sh"))["outcome"] == "advance"
    for key, value in dict(
        ENSO_TO_STAGE="signoff",
        WORKFLOW_CHANNEL="C1",
        WORKFLOW_APPROVERS="U1",
        WORKFLOW_CLIENT_PREVIEWS="ignored",
    ).items():
        monkeypatch.setenv(key, value)
    (tmp_path / "enso").write_text("""#!/bin/sh
if [ "$1" = message ]; then cat >"$HOME/notice"; fi
echo '{}'
""")
    notice = tmp_path / "notice"
    run("notify.sh")
    assert PR in notice.read_text() and URL not in notice.read_text()
    monkeypatch.setenv("WORKFLOW_SHOPIFY_CLIENT_PREVIEW", "on")
    run("notify.sh")
    assert URL in notice.read_text()
    change_pr(tmp_path, headRefOid="a" * 40)
    run("notify.sh")
    assert URL not in notice.read_text()


def test_reject_unsafe_snapshot_and_other_repo(project, tmp_path):
    run, head = project
    run("publish", "SHOP-1", PR.replace("/store/", "/other/"), head, "agent/shop-1", fail=True)
    repo = tmp_path / "repo"
    (repo / "layout/unsafe.liquid").symlink_to("../.env")
    git(repo, "add", ".")
    head = revise(tmp_path)
    assert "Unsafe" in run("publish", "SHOP-1", PR, head, "agent/shop-1", fail=True)
    assert "theme push" not in (tmp_path / "calls").read_text()


def test_merge_needs_connection_and_matching_preview(project, tmp_path, monkeypatch):
    run, _ = project
    assert json.loads(run("publish-pr.sh"))["outcome"] == "advance"
    monkeypatch.setenv("WORKFLOW_SHOPIFY_GITHUB", "off")
    result = json.loads(run("merge-pr.sh"))
    assert result["outcome"] == "block" and "integration" in result["message"]
    monkeypatch.setenv("WORKFLOW_SHOPIFY_GITHUB", "on")
    change_pr(tmp_path, headRefOid="a" * 40)
    result = json.loads(run("merge-pr.sh"))
    assert result["outcome"] == "block" and "preview" in result["message"]


def test_partial_creation_retains_ownership(project, tmp_path):
    run, _ = project
    (tmp_path / "partial").touch()
    result = json.loads(run("publish-pr.sh"))
    assert result["outcome"] == "block" and "Incomplete" in result["message"]
    assert not (tmp_path / "comment").exists()
    change_pr(tmp_path, state="CLOSED")
    run("sweep")
    assert json.loads((tmp_path / "themes").read_text()) == [LIVE]
