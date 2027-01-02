"""Materialize disabled, validated projects for a fresh installation."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path

from . import __version__, fleet_target, fleet_workflow, frontmatter, maintenance, workflow_setup
from .config import Config, Paths, parse_project
from .creation import CODING_WORKFLOWS, SHOPIFY, THEME_CHECK, Data, digest, projects

RECOVERY_PROMPT = """
When your only blocker is another task's pull request in this same project,
use the exact block message `Operator: [merged-pr] APP-12 #24 into develop`.
Substitute the actual ticket, PR number and base branch. Enso checks the
completed task and GitHub before resuming. For a missing prerequisite, use
`Operator: [worker-access] ...`, `[sandbox-db]`, `[environment]`, `[document]`,
`[lore]` or `[evidence]` with the specific check needed. Ask a plain question
for decisions or multiple conditions. Keep credentials out of the message.
"""

SHOPIFY_SAFETY = """
Only work on theme files in Git. Enso manages the unpublished preview. Never run
Shopify write commands, change store settings, publish a theme or request store tokens.
Previews share live products, customers and checkout. Never place an order, submit a
real form, log in as a customer or change customer data. Flag app embeds, checkout
and other settings outside the theme for the store owner.
"""

PROMPTS = {
    "pm": "Write the task brief, acceptance criteria, dependencies and any decisions still needed.",
    "qa": "Exercise the brief on the exact published preview. Report evidence and risks. "
    "Only conclude with **Signoff route:** short for verified low-impact work.",
    "publish": "Publish the reviewed candidate.",
    "route": "Apply the project approval policy.",
    "merge": "Verify the integrated change.",
}


def coding_definition(row: Data) -> Data:
    names = ["pm", "build", "review", "publish", "qa", "route", "signoff", "merge"]
    routes = ["full", "short"]
    checks = [{"name": k, "command": v} for k, v in row["checks"].items()]
    stages = [
        dict(name="pm", worktree=False, routes=routes, default_route="full"),
        dict(name="build", inputs=["request", "pm"], worktree=True, checks=checks),
        dict(name="review", inputs=["request", "pm", "build"], worktree=True, return_to="build"),
        dict(
            name="publish",
            inputs=["pm", "build", "review"],
            worktree=True,
            command="./publish-pr.sh",
        ),
        dict(
            name="qa", inputs=["pm", "build", "review", "publish"], worktree=True, return_to="build"
        ),
        dict(
            name="route",
            inputs=["qa"],
            command="./signoff-route.sh",
            routes=routes,
            default_route="full",
        ),
        dict(
            name="signoff", inputs=["pm", "review", "publish", "qa"], human=True, return_to="build"
        ),
        dict(
            name="merge",
            inputs=["build", "review", "publish", "qa", "signoff?"],
            worktree=True,
            command="./merge-pr.sh",
            return_to="build",
        ),
    ]
    settings = row.get("settings", {})
    hooks = {
        "after:build": "./refresh-branch.sh",
        "after:blocked": "./notify.sh",
        "after:signoff": "./notify.sh",
    }
    if settings.get("lore"):
        hooks["after_transition"] = "./lore-bridge.sh transition"
    result: Data = dict(
        paths=dict(full=names, short=[*names[:-2], "merge"]),
        stages=stages,
        default_path="full",
        max_concurrency=settings.get("stageRuns", 9),
        hooks=hooks,
    )
    if row["workflow"] == "mobile@1":
        result["ios_qa"] = row["repository"]
    return result


def definition(row: Data, key: str, repo: Path | None) -> Data:
    from .cli.workflows import preset

    wf = row["workflow"]
    if wf in CODING_WORKFLOWS:
        entry = coding_definition(row)
    elif wf == "custom@1":
        entry = row["definition"].copy()
    else:
        checks = row.get("checks", {})
        entry = {"stages": preset(wf.split("@")[0], checks.get("lint"), checks.get("tests"))}
    entry.update(name=row.get("name", key), workflow=2, enabled=False)
    if repo:
        entry.update(repo=str(repo), base=row["base"])
    if row.get("setup"):
        entry["setup"] = row["setup"]
    return entry


def validate_definition(ws: str, key: str, row: Data) -> list[str]:
    from .cli.workflows import PROMPTS as BASIC_PROMPTS

    repo = Path("/checkout") if "repository" in row else None
    entry = definition(row, key, repo)
    errors: list[str] = []
    project = parse_project(Paths.from_env(), ws, key, entry, errors, check_checkout=False)
    prompts = {**BASIC_PROMPTS, **PROMPTS, **row.get("prompts", {})}
    if errors or any(
        not isinstance(prompts.get(s.name), str) or not prompts[s.name].strip()
        for s in project.stages
        if not s.human
    ):
        raise ValueError(f"invalid project definition or missing stage prompts for {key}")

    names = [s.name for s in project.stages if not s.human]
    if row["workflow"] in CODING_WORKFLOWS:
        names.append("lore-maintenance")
        if row.get("settings", {}).get("lore"):
            names.append("lore-dispatch")
    return [f"{key.lower()}-{name}" for name in names]


def checkout(paths: Paths, key: str, row: Data) -> Path | None:
    if "repository" not in row:
        return None
    root = paths.home / "checkouts"
    if root.is_symlink():
        raise ValueError("checkout directory cannot be a symlink")
    root.mkdir(mode=0o700, exist_ok=True)
    repo = root / key
    url = "https://github.com/" + row["repository"] + ".git"
    if not os.path.lexists(repo):
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            dest = Path(tmp) / "tree"
            subprocess.run(
                ["git", "clone", "--quiet", "--branch", row["base"], "--", url, str(dest)],
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                capture_output=True,
                timeout=300,
                check=True,
            )
            dest.rename(repo)
    if repo.is_symlink() or not (repo / ".git").is_dir():
        raise ValueError("unsafe project checkout")
    origin = subprocess.check_output(["git", "remote", "get-url", "origin"], cwd=repo, text=True)
    if origin.strip() != url:
        raise ValueError("checkout belongs to another repository")
    return repo


def environment(spec: Data, ws: str, key: str, row: Data, repo: Path) -> str:
    s = row.get("settings", {})
    channels = spec["workspaces"][ws].get("channels", [])
    values: Data = dict(
        ENSO_WORKSPACE=ws,
        ENSO_PROJECT=key,
        WORKFLOW_REPO=row["repository"],
        WORKFLOW_REPO_DIR=str(repo),
        WORKFLOW_BASE=row["base"],
        WORKFLOW_AGENT=spec["name"],
        WORKFLOW_CHANNEL=s.get("channel", channels[0] if channels else ""),
        WORKFLOW_APPROVERS=" ".join(s.get("approvers", [spec["chat"]["owner"]])),
        WORKFLOW_CI_WAIT=2700,
        WORKFLOW_SIGNOFF_MODE=s.get("signoff", "material"),
        WORKFLOW_WIP_LIMIT=s.get("activeTickets", 6),
        WORKFLOW_PICK="on" if s.get("selection") == "goals" else "off",
        WORKFLOW_MERGED_TICKETS="on",
        WORKFLOW_PREVIEW_DB=s.get("previewDatabase", "off"),
        WORKFLOW_QA_PLATFORM="ios" if row["workflow"] == "mobile@1" else "web",
        LORE_PROJECT=s.get("lore", ""),
        LORE_ASSIGNEE=spec["name"],
        LORE_HOLDER="enso:" + spec["name"],
        WORKFLOW_BOARD="lore" if s.get("lore") else "off",
        LORE_QUEUE_LABEL="up-next" if s.get("lore") else "",
        LORE_MAX_NEW=1 if s.get("pickup") else 0,
        LORE_MAX_IN_FLIGHT=s.get("activeTickets", 6),
        LORE_STATUS_MAP=json.dumps(
            dict(pm="in_progress", publish="review", route="review", signoff="review")
        ),
        TZ=spec["config"].get("timezone", "UTC"),
    )
    if row["workflow"] == SHOPIFY:
        values.update(
            WORKFLOW_QA_PLATFORM="shopify",
            SHOPIFY_FLAG_STORE=s["shopifyStore"],
            WORKFLOW_SHOPIFY_PREVIEW_LIMIT=s["previewLimit"],
            WORKFLOW_SHOPIFY_THEME_LIMIT=s["themeLimit"],
            WORKFLOW_SHOPIFY_CLIENT_PREVIEW="on" if s["clientPreview"] else "off",
            WORKFLOW_SHOPIFY_GITHUB="on" if s["githubConnected"] else "off",
            WORKFLOW_MERGE_REFRESH="off",
            WORKFLOW_SETUP=row["setup"],
            WORKFLOW_CHECKS="theme-check: " + THEME_CHECK,
            FLEET_CI_WORKFLOW="theme-check.yml",
            FLEET_VERCEL_PROJECT="off",
            FLEET_NEON_ENV="off",
            FLEET_MIGRATION_WORKFLOW="off",
        )
    if s.get("lore"):
        cli = Path(shutil.which("lore") or Path.home() / ".local/bin/lore")
        values["LORE_BIN"] = str(cli)
        values["LORE_QUEUE_BRIDGE"] = str(
            cli.resolve().parent.parent / "integrations/enso/lore_bridge.py"
        )
    return 'export ENSO_BIN="$(command -v enso)"\n' + "".join(
        f"export {k}={shlex.quote(str(v))}\n" for k, v in values.items()
    )


def place(path: Path, data: bytes, mode: int = 0o600) -> None:
    if path.resolve() != path.absolute():
        raise ValueError(f"unsafe destination for {path.name}")
    if path.exists():
        if path.read_bytes() != data or path.stat().st_mode & 0o777 != mode:
            raise ValueError(f"local changes to {path.name} prevent resuming")
        return
    maintenance.write_bytes(path, data, mode)


def script_version() -> str:
    return "coding-" + digest([__version__, fleet_workflow.coding_scripts()])[:32]


def coding_files(paths: Paths, spec: Data, ws: str, key: str, row: Data, repo: Path) -> None:
    root = paths.project(ws, key)
    place(root / "workflow.env", environment(spec, ws, key, row, repo).encode())
    scripts = fleet_workflow.coding_scripts()
    for name, text in scripts.items():
        mode = 0o700 if name.endswith(".sh") and name != "common.sh" else 0o600
        place(root / name, text.encode(), mode)
    record = dict(
        version=script_version(),
        enso=__version__,
        files=fleet_target.inspect_files(root, set(scripts)),
        policy=fleet_target.observe(root),
    )
    receipt = paths.runtime_dir / "fleet-workflows" / ws / key / "installed.json"
    if receipt.exists() and maintenance.read_json(receipt) != record:
        raise ValueError("workflow settings changed after creation")
    maintenance.write_json(receipt, record)


def scheduled(config: Config, ws: str, key: str, row: Data) -> None:
    paths = config.paths
    script = paths.project(ws, key) / "lore-bridge.sh"
    actions = ["maintenance"]
    if row.get("settings", {}).get("lore"):
        actions.append("dispatch")
    for action in actions:
        path = paths.workspace_jobs(ws) / f"{key.lower()}-lore-{action}" / "JOB.md"
        fields = dict(
            name=f"{key}: {action}",
            schedule="*/5 * * * *",
            enabled=False,
            command=shlex.join([str(script), "maintain" if action == "maintenance" else action]),
            timeout=1800 if action == "maintenance" else 300,
        )
        place(path, workflow_setup._job_text(path, fields, "", config))


def configure(config: Config, spec: Data) -> list[str]:
    from .cli.workflows import PROMPTS as BASIC_PROMPTS

    paths = config.paths
    missing = []
    for ws, key, row in projects(spec):
        repo = checkout(paths, key, row)
        directory = paths.project(ws, key)
        entry = definition(row, key, repo)
        problems: list[str] = []
        project = parse_project(paths, ws, key, entry, problems)
        if problems:
            raise ValueError(f"{key} failed project validation: {problems[0]}")
        updated = replace(config, projects={**config.projects, key: project})
        prompts = {**BASIC_PROMPTS, **PROMPTS, **row.get("prompts", {})}
        if row["workflow"] in CODING_WORKFLOWS:
            for stage in ("build", "review", "qa"):
                prompts[stage] += RECOVERY_PROMPT
        if row["workflow"] == SHOPIFY:
            for stage in ("pm", "build", "review"):
                prompts[stage] += SHOPIFY_SAFETY
            prompts["qa"] += (Path(__file__).parent / "bundled/coding/qa-shopify.md").read_text()
            missing.append(
                f"{key}: verify Shopify CLI, Theme Access, GitHub sync and preview access"
            )
        jobs = workflow_setup._job_changes(
            paths, config, project, prompts, [], updated, allow_identical=True
        )
        place(directory / "PROJECT.md", frontmatter.render(entry, "").encode())
        for path, change in jobs:
            place(path, change.after)
        if row["workflow"] in CODING_WORKFLOWS and repo:
            scheduled(updated, ws, key, row)
            coding_files(paths, spec, ws, key, row, repo)
            if not shutil.which("gh"):
                missing.append(f"{key}: install GitHub CLI")
            if row.get("settings", {}).get("lore"):
                missing.append(f"{key}: verify Lore bridge and worker access")
        missing.append(f"{key}: verify and activate paused workflow and jobs")
    return missing
