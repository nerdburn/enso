"""Public creation path with private throwaway homes and fake infrastructure."""

import json

import pytest
from typer.testing import CliRunner

from enso import (
    __version__,
    creation,
    creation_projects,
    creation_target,
    extensions,
    fleet,
    fleet_workflow,
    maintenance,
    provision,
)
from enso.cli import app
from enso.config import Paths, load_config

runner = CliRunner()
SECRET = "synthetic-secret-for-creation"


@pytest.fixture
def operator(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ENSO_HOME", str(tmp_path / ".enso"))
    monkeypatch.setenv("ENSO_FLEET_DIR", str(tmp_path / "ops"))
    monkeypatch.setenv("ENSO_CREATE_SLACK_BOT", SECRET)
    monkeypatch.setenv("ENSO_CREATE_SLACK_APP", "synthetic-app")
    monkeypatch.setattr(creation_target.service, "install", lambda *a: pytest.fail("real service"))
    return tmp_path


def cli(*args, fail=False):
    response = runner.invoke(app, ["create", "iris", "--json", *args])
    assert SECRET not in response.output
    assert response.exit_code == (1 if fail else 0), (response.output, response.exception)
    return json.loads(response.stdout)


def definition(**opts):
    path = creation.operator_root() / "agents/iris.json"
    maintenance.write_json(path, dict(version=1, name="iris", chat=dict(owner="U123"), **opts))
    return path


def preview(root, *args):
    p = root / "review.json"
    maintenance.write_json(p, cli("--dry-run", *args))
    return p


def apply(root, *args, fail=False):
    return cli(*args, "--reviewed", str(preview(root, *args)), fail=fail)


def defaults(**fields):
    fleet.initialize()
    maintenance.write_json(fleet.directory() / "fleet.json", dict(version=1, defaults=fields))


def test_local_ignores_fleet_and_resumes_without_secrets(operator, monkeypatch):
    defaults(destination=dict(provider="exe.dev"), template="coding@1")
    definition(workspaces=dict(studio={"channels": ["C111"], "instructions": "Private studio."}))
    paths = Paths.from_env()
    plan = cli("--dry-run", "--no-service")
    assert plan["fleet"] is None and plan["host"] == "local" and not paths.home.exists()
    result = apply(operator, "--no-service")
    assert result["state"] == "configured"
    assert load_config(paths).bindings == {"slack:dm:U123": "default", "slack:C111": "studio"}
    assert "Private studio." in (paths.workspace("studio") / "AGENTS.md").read_text()
    assert not fleet.inventory()
    assert SECRET not in provision.record("iris", False).read_text()
    assert SECRET not in (paths.runtime_dir / "creation.json").read_text()
    monkeypatch.delenv("ENSO_CREATE_SLACK_BOT")
    assert cli("--resume") == result


def test_fleet_provider_overrides_and_no_side_effects(operator):
    defaults(destination=dict(provider="exe.dev"))
    definition()
    before = fleet.inventory()
    assert cli("--fleet", "--dry-run")["billable"]
    assert cli("--fleet", "--local", "--dry-run")["host"] == "local"
    plan = cli("--fleet", "--ssh", "ops@vm", "--dry-run")
    assert not plan["billable"] and plan["host"] == "ops@vm"
    assert cli("--provider", "exe.dev", "--dry-run")["fleet"] is None
    cli("--fleet", "--local", "--ssh", "host", "--dry-run", fail=True)
    assert fleet.inventory() == before and not Paths.from_env().home.exists()


def test_no_write_on_stale_review_or_missing_token(operator, monkeypatch):
    definition()
    page = preview(operator, "--no-service")
    definition(config={"timezone": "UTC"})
    cli("--reviewed", str(page), "--no-service", fail=True)
    monkeypatch.delenv("ENSO_CREATE_SLACK_BOT")
    apply(operator, "--no-service", fail=True)
    assert not Paths.from_env().home.exists()
    assert not provision.record("iris", False).exists()


def test_named_template_and_private_extension(operator):
    root = creation.operator_root()
    maintenance.write_json(
        root / "templates/help@1.json",
        dict(version=1, workspaces={"support": {"channels": ["C1"]}}, extensions={"helper": {}}),
    )
    maintenance.write_json(
        root / "extensions/helper/extension.json",
        dict(version=1, name="helper", requires=[__version__]),
    )
    definition(template="help@1")
    apply(operator, "--no-service")
    paths = Paths.from_env()
    assert extensions.status(paths)[0]["name"] == "helper"
    assert load_config(paths).bindings["slack:C1"] == "support"


def test_fleet_multiple_projects_disabled_and_pinned(operator, monkeypatch):
    defaults(destination={"local": True}, template="coding@1")

    def checkout(paths, key, row):
        if "repository" not in row:
            return None
        repo = operator / key
        (repo / ".git").mkdir(parents=True, exist_ok=True)
        return repo

    monkeypatch.setattr(creation_projects, "checkout", checkout)
    common = {"repository": "example/app", "checks": {"unit": "npm test"}}
    definition(
        workspaces={
            "studio": {
                "channels": ["C111"],
                "projects": {
                    "WEB": dict(
                        common,
                        workflow="coding@1",
                        settings={"pickup": True, "selection": "goals", "lore": "example"},
                    ),
                    "APP": dict(common, workflow="mobile@1"),
                    "OPS": dict(workflow="basic@1"),
                    "DOC": dict(
                        workflow="custom@1",
                        definition={"stages": ["write", "approve:human"]},
                        prompts={"write": "Write the requested article."},
                    ),
                },
            }
        }
    )
    result = apply(operator, "--fleet", "--no-service")
    paths = Paths.from_env()
    assert result["state"] == "configured"
    projects = load_config(paths).projects
    assert set(projects) == {"WEB", "APP", "OPS", "DOC"}
    assert all(not p.active for p in projects.values())
    assert projects["APP"].ios_qa == "example/app"
    env = (paths.project("studio", "WEB") / "workflow.env").read_text()
    assert "WORKFLOW_WIP_LIMIT=6" in env and "WORKFLOW_PICK=on" in env
    assert "LORE_MAX_NEW=1" in env
    from enso import jobs

    jobs_list, errors = jobs.load_jobs(paths, load_config(paths))
    assert not errors
    scheduled = {
        j.dir_name: j for j in jobs_list if j.dir_name.startswith(("web-lore-", "app-lore-"))
    }
    assert set(scheduled) == {"web-lore-maintenance", "web-lore-dispatch", "app-lore-maintenance"}
    assert all(not j.enabled and j.schedule == "*/5 * * * *" for j in scheduled.values())
    assert scheduled["web-lore-maintenance"].command.endswith("lore-bridge.sh maintain")
    assert scheduled["web-lore-maintenance"].timeout > 900
    assert "[merged-pr]" in next(j.prompt for j in jobs_list if j.dir_name == "web-build")
    assert set(fleet_workflow.assignments(fleet.inventory()["iris"])) == {"WEB", "APP"}


def test_remote_lost_reply_does_not_allocate_twice(operator, monkeypatch):
    definition()
    defaults(destination={"provider": "exe.dev"})
    actions = []
    monkeypatch.setattr(provision, "_release", lambda: None)
    monkeypatch.setattr(fleet, "allocate", lambda a: actions.append("allocate"))
    monkeypatch.setattr(fleet, "install", lambda a, version: actions.append("install"))
    monkeypatch.setattr(fleet, "verify_owner", lambda a: None)

    def send(a, request):
        actions.append(request["step"])
        if actions.count("configure") == 1:
            raise ValueError("lost connection")
        if request["step"] == "configure":
            return dict(installed={})
        return dict(state="ready")

    monkeypatch.setattr(provision, "_send", send)
    apply(operator, "--fleet", fail=True)
    assert cli("--fleet", "--resume")["state"] == "ready"
    assert actions == ["allocate", "install", "configure", "configure", "finish"]
    assert fleet.inventory()["iris"].phase == "ready"


@pytest.mark.parametrize(
    "bad",
    [
        {"workspaces": {"one": {"projects": {"APP": {}}}, "two": {"projects": {"APP": {}}}}},
        {"workspaces": {"one": {"channels": ["C1"]}, "two": {"channels": ["C1"]}}},
        {"template": "../bad"},
        {"config": {"bogus": True}},
        {"extensions": {"../bad": {}}},
        {"workspaces": {"test": {"projects": {"APP": {"workflow": "unknown"}}}}},
    ],
)
def test_invalid_inputs_fail_before_mutation(operator, bad):
    definition(**bad)
    cli("--dry-run", fail=True)
    assert not Paths.from_env().home.exists()


def test_managed_marker_and_service_resume(operator, monkeypatch):
    import time
    from types import SimpleNamespace

    from enso import migrations

    definition()
    paths = Paths.from_env()
    maintenance.write_json(
        paths.home / migrations.MARKER, {"revision": migrations.latest_revision()}
    )
    monkeypatch.setattr(creation_target, "logged_in", lambda _: False)
    assert apply(operator)["state"] == "waiting"
    monkeypatch.setattr(creation_target, "logged_in", lambda _: True)
    running = SimpleNamespace(loaded=False, installed=False, pid=None)
    monkeypatch.setattr(creation_target.service, "status", lambda: running)

    def install(*args):
        assert running.installed is False
        running.installed = True
        running.pid = 123

    monkeypatch.setattr(creation_target.service, "install", install)
    monkeypatch.delenv("ENSO_CREATE_SLACK_BOT")
    assert cli("--resume")["state"] == "waiting"
    maintenance.write_json(
        paths.runtime_dir / "daemon.json", dict(pid=123, updated_at=time.time(), ready=True)
    )
    assert cli("--resume")["state"] == "ready"


def test_attach_lost_reply_does_not_reinstall(operator, monkeypatch):
    definition()
    defaults(destination={"local": True})
    attach = provision._attach

    def lose(*args):
        attach(*args)
        raise ValueError("lost disk acknowledgement")

    monkeypatch.setattr(provision, "_attach", lose)
    apply(operator, "--fleet", "--no-service", fail=True)
    monkeypatch.setattr(provision, "_attach", attach)
    monkeypatch.setattr(provision, "_send", lambda *a: pytest.fail("repeat install"))
    monkeypatch.delenv("ENSO_CREATE_SLACK_BOT")
    assert cli("--fleet", "--resume")["state"] == "configured"
    assert list(fleet.inventory()) == ["iris"]


def test_no_vm_or_resume_trap_on_unpublished_release(operator, monkeypatch):
    defaults(destination={"provider": "exe.dev"})
    definition()
    monkeypatch.setattr(fleet, "execute", lambda *a, **kw: "release.json")
    monkeypatch.setattr(fleet, "allocate", lambda *a: pytest.fail("billable"))
    apply(operator, "--fleet", fail=True)
    assert not provision.record("iris", True).exists()
    assert not fleet.inventory()


@pytest.mark.parametrize(
    "bad",
    [
        dict(
            workflow="coding@1",
            repository="example/app",
            checks={"tests": "run"},
            settings={"approvers": "U1"},
        ),
        dict(
            workflow="coding@1",
            repository="example/app",
            checks={"tests": "run"},
            settings={"channel": "C2"},
        ),
        dict(
            workflow="coding@1",
            repository="example/app",
            checks={"tests": "run"},
            settings={"pickup": True},
        ),
        dict(workflow="custom@1", definition={"stages": ["write", "approve:human"]}, prompts={}),
        dict(workflow="custom@1", definition={"stages": []}, prompts={}),
    ],
)
def test_bad_project_rejected_before_writes(operator, bad):
    definition(workspaces={"team": {"channels": ["C1"], "projects": {"APP": bad}}})
    cli("--dry-run", fail=True)
    assert not Paths.from_env().home.exists()


def test_telegram_assistant(operator, monkeypatch):
    path = definition()
    maintenance.write_json(path, dict(version=1, chat=dict(transport="telegram", owner="1234")))
    monkeypatch.setenv("ENSO_CREATE_TELEGRAM_BOT", SECRET)
    apply(operator, "--no-service")
    assert load_config(Paths.from_env()).bindings == {"telegram:1234": "default"}


def test_extension_conflict_preflight(operator):
    root = creation.operator_root() / "extensions"
    for name in ("uno", "dos"):
        maintenance.write_json(
            root / name / "extension.json",
            dict(version=1, name=name, workspace="default", requires=[__version__]),
        )
        file = root / name / "jobs/shared/JOB.md"
        file.parent.mkdir(parents=True)
        file.write_text("shared")
    definition(extensions={"uno": {}, "dos": {}})
    cli("--dry-run", fail=True)
    assert not Paths.from_env().home.exists()


def test_refuse_drift_before_service(operator, monkeypatch):
    definition()
    monkeypatch.setattr(creation_target, "logged_in", lambda _: False)
    assert apply(operator)["state"] == "waiting"
    path = Paths.from_env().config
    raw = maintenance.read_json(path)
    raw["bindings"]["slack:C222"] = "default"
    maintenance.write_json(path, raw)
    assert "configuration changed" in str(cli("--resume", fail=True))
    assert maintenance.read_json(path) == raw


def test_auth_probe_no_turn_or_secret_inheritance(operator, monkeypatch):
    import os

    binary = operator / "claude"
    binary.write_text(
        "#!/bin/sh\n"
        + 'test "$*" = "auth status --json" && test -z "$ENSO_CREATE_SLACK_BOT" || exit 1\n'
        + """echo '{"loggedIn":true}'\n"""
    )
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(operator) + ":" + os.environ["PATH"])
    assert creation_target.logged_in("claude")


def test_remote_tokens_only_on_stdin(operator, monkeypatch):
    from types import SimpleNamespace

    agent = fleet.Agent("iris", "ops@vm", identity="a" * 32)
    monkeypatch.setattr(fleet, "verify_owner", lambda a: None)

    def run(cmd, **options):
        assert SECRET not in str(cmd) and "_create-home" in cmd[-1]
        assert json.loads(options["input"])["credentials"]["bot_token"] == SECRET
        return SimpleNamespace(returncode=1, stderr=SECRET, stdout=SECRET)

    monkeypatch.setattr(provision.subprocess, "run", run)
    with pytest.raises(ValueError) as error:
        provision._send(agent, {"credentials": {"bot_token": SECRET}})
    assert SECRET not in str(error.value)


def test_platform_alias_above_home_but_no_managed_symlink(operator, monkeypatch):
    alias = operator / "alias"
    base = operator / "real"
    base.mkdir()
    alias.symlink_to(base, target_is_directory=True)
    monkeypatch.setenv("ENSO_HOME", str(alias / ".enso"))
    definition(workspaces={"team": {"projects": {"OPS": {"workflow": "basic@1"}}}})
    assert cli("--dry-run", "--no-service")["home"] == str(base / ".enso")
    apply(operator, "--no-service")
    assert load_config(Paths.from_env()).projects["OPS"].active is False
    with pytest.raises(ValueError, match="unsafe destination"):
        creation_projects.place(alias / "bad", b"unsafe")


@pytest.mark.parametrize("fleet_args", [(), ("--fleet",)])
def test_shopify_template(operator, monkeypatch, fleet_args):
    if fleet_args:
        defaults(destination={"local": True})
    monkeypatch.setenv("SHOPIFY_CLI_THEME_TOKEN", SECRET)
    (operator / ".git").mkdir()
    monkeypatch.setattr(creation_projects, "checkout", lambda paths, key, row: operator)
    definition(
        workspaces={
            "studio": {
                "channels": ["C111"],
                "projects": {
                    "SHOP": {
                        "repository": "example/store",
                        "settings": {"shopifyStore": "example"},
                    },
                    "WEB": {
                        "workflow": "coding@1",
                        "repository": "example/site",
                        "checks": {"unit": "true"},
                    },
                },
            }
        }
    )
    apply(operator, "--template", "shopify-coding", "--no-service", *fleet_args)
    paths = Paths.from_env()
    project = paths.project("studio", "SHOP")
    env = (project / "workflow.env").read_text()
    assert (
        "WORKFLOW_QA_PLATFORM=shopify" in env and "SHOPIFY_FLAG_STORE=example.myshopify.com" in env
    )
    assert "WORKFLOW_BASE=main" in env and "WORKFLOW_SHOPIFY_PREVIEW_LIMIT=5" in env
    assert "FLEET_CI_WORKFLOW=theme-check.yml" in env and "WORKFLOW_SETUP=true" in env
    assert "WORKFLOW_SHOPIFY_CLIENT_PREVIEW=off" in env and "LORE_MAX_NEW=0" in env
    assert (
        SECRET not in env and SECRET not in provision.record("iris", bool(fleet_args)).read_text()
    )
    assert (project / "shopify_theme.py").is_file()
    assert creation.THEME_CHECK in (project / "PROJECT.md").read_text()
    assert not load_config(paths).projects["SHOP"].active
    qa = (paths.workspace_jobs("studio") / "shop-qa/JOB.md").read_text()
    assert "Playwright" in qa and "Never place an order" in qa and "Shopify.theme.id" in qa
    assert "SHOPIFY" not in (paths.project("studio", "WEB") / "workflow.env").read_text()
    if fleet_args:
        assert "SHOP" in fleet_workflow.assignments(fleet.inventory()["iris"])


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"shopifyStore": "https://example.com"},
        {"shopifyStore": "a.myshopify.com.invalid"},
        {"shopifyStore": "example", "previewLimit": True},
        {"shopifyStore": "example", "themeLimit": 5},
        {"shopifyStore": "example", "clientPreview": "on"},
        {"shopifyStore": "example", "previewDatabase": "isolated"},
        {"shopifyStore": "example", "pickup": True, "lore": "sample"},
    ],
)
def test_invalid_shopify_settings(settings):
    with pytest.raises(ValueError):
        creation.validate_project(
            dict(workflow=creation.SHOPIFY, repository="example/store", settings=settings)
        )
