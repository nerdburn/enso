"""Add missing Shopify repository starter files on a disposable branch."""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .creation import THEME_CHECK

WORKFLOW = (
    """name: Theme Check
on: [pull_request, push]
permissions:
  contents: read
jobs:
  theme-check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - uses: actions/setup-node@v4
        with:
          node-version: '22.x'
      - run: npm install --global @shopify/cli@5.2.9
      - run: """
    + THEME_CHECK
    + """ --no-allow-custom-checks
"""
)
BASELINE = ".theme-check.yml"
STARTER = {
    ".shopifyignore": ".git/\n.github/\n.env*\nnode_modules/\nshopify.theme.toml\n",
    ".github/workflows/theme-check.yml": WORKFLOW,
    BASELINE: "",
}


def command(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("SHOPIFY_")}
    if args[0] == "shopify":
        env = dict(PATH=env["PATH"], HOME=env["HOME"], CI="1", SHOPIFY_CLI_NO_ANALYTICS="1")
    result = subprocess.run(
        args,
        cwd=root,
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=180,
    )
    if result.returncode and not (
        args[0] == "shopify" and "--json" in args and result.returncode == 1
    ):
        raise ValueError(f"{' '.join(args[:2])} failed. Check access and Theme Check locally.")
    return result.stdout.strip()


def baseline(root: Path) -> str:
    result = json.loads(command(root, *THEME_CHECK.split(), "--no-allow-custom-checks", "--json"))
    ignores: dict[str, set[str]] = {}
    for issue in result["issues"]:
        if issue["severity"] != "error":
            continue
        check = issue["check"]
        path = (root / issue["filePath"]).resolve().relative_to(root.resolve()).as_posix()
        if not re.fullmatch(r"[A-Za-z0-9_/-][\w./-]*", path) or not re.fullmatch(
            "[A-Za-z0-9]+", check
        ):
            raise ValueError("Review this baseline manually. Unexpected path or Theme Check rule.")
        ignores.setdefault(check, set()).add(path)
    return "extends: theme-check:recommended\n" + "".join(
        f"{rule}:\n  ignore: {json.dumps(sorted(paths))}\n"
        for rule, paths in sorted(ignores.items())
    )


def starter(repo: str, base: str, *, open_pr: bool) -> dict[str, Any]:
    if (
        not re.fullmatch(r"[\w-]+/[A-Za-z0-9][\w.-]*", repo)
        or not re.fullmatch(r"[A-Za-z0-9][\w./-]*", base)
        or ".." in base
    ):
        raise ValueError("Expected owner/repo and a base branch")
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        command(root, "gh", "repo", "clone", repo, ".", "--", "--branch", base, "--depth=1")
        if (
            any(p.is_symlink() for p in root.rglob("*"))
            or not (root / "layout/theme.liquid").is_file()
        ):
            raise ValueError("Expected a theme checkout without symlinks")
        added = [path for path in STARTER if not (root / path).exists()]
        result: dict[str, Any] = dict(repo=repo, base=base, added=added)
        if not added:
            return result
        for name in added:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            content = STARTER[name]
            if name == BASELINE:
                content = baseline(root)
                result["baseline"] = content
            path.write_text(content)
        command(root, *THEME_CHECK.split(), "--no-allow-custom-checks")
        if open_pr:
            branch = "enso/shopify-starter"
            title = "ci: add Shopify Theme Check starter"
            command(root, "git", "switch", "-c", branch)
            command(root, "git", "add", "--", *added)
            command(root, "git", "commit", "-m", title)
            command(root, "git", "push", "origin", f"HEAD:refs/heads/{branch}")
            result["pr"] = command(
                root,
                "gh",
                "pr",
                "create",
                "--repo",
                repo,
                "--base",
                base,
                "--head",
                branch,
                "--title",
                title,
                "--body",
                "Review stock errors ignored per rule and file before requiring Theme Check.",
            )
        return result
