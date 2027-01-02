"""Manage only unpublished previews with a durable, project-local ownership receipt."""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

Data = dict[str, Any]
ENV = os.environ
ROOT = Path(__file__).resolve().parent
FOLDERS = ("assets", "blocks", "config", "layout", "locales", "sections", "snippets", "templates")


class PreviewError(Exception):
    """Safe operator-facing reason. Never forward CLI output or credentials."""


def require(ok: object, message: str) -> None:
    if not ok:
        raise PreviewError(message)


def run(args: list[str], cwd: Path, *, data: bytes = b"") -> bytes:
    shopify = args[0] == "shopify"
    if shopify:
        token = ENV.get("SHOPIFY_CLI_THEME_TOKEN", "")
        private = ROOT / "shopify.token"
        if private.exists() or private.is_symlink():
            require(
                private.is_file()
                and not private.is_symlink()
                and private.stat().st_uid == os.getuid()
                and not private.stat().st_mode & 0o077,
                "Expected an owner-only Shopify token file.",
            )
            token = private.read_text().strip()
        require(token, "Missing Shopify Theme Access token.")
        env = {k: ENV[k] for k in ("PATH", "HOME")}
        env["SHOPIFY_CLI_THEME_TOKEN"] = token
        env.update(SHOPIFY_CLI_NO_ANALYTICS="1", CI="1")
    else:
        env = {k: v for k, v in ENV.items() if not k.startswith("SHOPIFY_")}
    try:
        return subprocess.run(
            args,
            cwd=cwd,
            input=data,
            capture_output=True,
            check=True,
            env=env,
            timeout=240 if shopify else 45,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        # An incomplete upload can still allocate a new theme. Preserve its ID
        # for cleanup, but never accept a failed process as a successful push.
        if (
            args[:3] == ["shopify", "theme", "push"]
            and isinstance(exc, subprocess.CalledProcessError)
            and exc.stdout
        ):
            failed = json.loads(exc.stdout)
            if isinstance(failed, dict) and failed.get("status") == "partial":
                return bytes(exc.stdout)
        raise PreviewError(f"{' '.join(args[:3])} failed. Check CLI access and retry.") from exc


def theme(command: str, *args: str) -> Data:
    flags = ["--store", ENV["SHOPIFY_FLAG_STORE"], "--no-input"]
    if command in ("list", "push"):
        flags.append("--json")
    # Keep candidate .env files and shopify.theme.toml out of CLI discovery.
    with tempfile.TemporaryDirectory() as cwd:
        output = run(["shopify", "theme", command, *flags, *args], Path(cwd))
    if "--json" not in flags:
        return {}
    result: Data = json.loads(output)
    return result


def theme_id(item: Data) -> str:
    value = str(item["id"])
    require(re.fullmatch("[1-9][0-9]*", value), "Invalid Shopify theme ID.")
    return value


def inventory() -> dict[str, Data]:
    rows = theme("list")["themes"]
    result = {theme_id(item): item for item in rows}
    require(len(result) == len(rows) and len(live_ids(result)) == 1, "Expected one live theme.")
    return result


def live_ids(rows: dict[str, Data]) -> list[str]:
    return [key for key, item in rows.items() if item["role"] in ("live", "main")]


def available(rows: dict[str, Data]) -> bool:
    cap = int(ENV.get("WORKFLOW_SHOPIFY_PREVIEW_LIMIT", "5"))
    total = int(ENV.get("WORKFLOW_SHOPIFY_THEME_LIMIT", "20"))
    require(0 < cap < total <= 100, "Invalid Shopify theme limits.")
    return len(rows) < total and sum(i["name"].startswith("enso/") for i in rows.values()) < cap


def snapshot(repo: Path, ref: str, dest: Path) -> None:
    """Materialize regular theme blobs from the exact tree without running checkout filters."""
    tree = run(
        ["git", "ls-tree", "-rz", "--full-tree", ref, "--", *FOLDERS, ".shopifyignore"], repo
    )
    files: dict[str, str] = {}
    for entry in tree.decode().split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, kind, oid = meta.split()
        require(
            kind == "blob"
            and mode in ("100644", "100755")
            and not Path(path).is_absolute()
            and ".." not in Path(path).parts,
            "Unsafe theme entry. Use regular files only.",
        )
        files[path] = oid
    require("layout/theme.liquid" in files, "Missing layout/theme.liquid at the requested commit.")
    batch = "".join(oid + "\n" for oid in files.values()).encode()
    blobs = run(["git", "cat-file", "--batch"], repo, data=batch)
    start = 0
    for path, oid in files.items():
        line = blobs.index(b"\n", start)
        sha, kind, size = blobs[start:line].decode().split()
        require(sha == oid and kind == "blob", "Invalid theme snapshot.")
        end = line + 1 + int(size)
        target = dest / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blobs[line + 1 : end])
        start = end + 1


def contents(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for name in FOLDERS
        for p in (folder / name).rglob("*")
        if p.is_file()
    }


def readiness(rows: dict[str, Data]) -> bool:
    repo, base = Path(ENV["WORKFLOW_REPO_DIR"]), ENV["WORKFLOW_BASE"]
    ref = "refs/heads/" + base
    tip = run(["git", "ls-remote", "--exit-code", "origin", ref], repo).decode().split()[0]
    require(re.fullmatch("[a-f0-9]{40}", tip), "Invalid remote base.")
    with tempfile.TemporaryDirectory() as tmp:
        local, live = Path(tmp) / "base", Path(tmp) / "live"
        live.mkdir()
        snapshot(repo, tip, local)
        theme("pull", "--theme", live_ids(rows)[0], "--path", str(live))
        a, b = contents(local), contents(live)
    drift = [
        p
        for p in a.keys() | b.keys()
        if a.get(p) != b.get(p)
        and p != "config/settings_data.json"
        and not re.fullmatch(r"templates/[^/]+\.json", p)
    ]
    ci = run(
        ["git", "ls-tree", "--name-only", tip, "--", ".github/workflows/theme-check.yml"], repo
    )
    checks = {
        "store": True,
        "liveTheme": not drift,
        "themeSlots": available(rows),
        "themeCheck": bool(ci),
        "githubConnected": ENV.get("WORKFLOW_SHOPIFY_GITHUB") == "on",
    }
    print(json.dumps(dict(checks=checks, themes=len(rows), driftFiles=len(drift))))
    return all(checks.values())


def github(pr: str, branch: str) -> Data:
    repo = ENV["WORKFLOW_REPO"]
    require(
        re.fullmatch("https://github.com/" + re.escape(repo) + r"/pull/[1-9]\d*", pr),
        "Expected a pull request in this repository.",
    )
    info: Data = json.loads(
        run(
            [
                "gh",
                "pr",
                "view",
                pr,
                "-R",
                repo,
                "--json",
                "state,headRefName,headRefOid,baseRefName,isCrossRepository",
            ],
            ROOT,
        )
    )
    require(
        info["baseRefName"] == ENV["WORKFLOW_BASE"]
        and info["isCrossRepository"] is False
        and info["headRefName"] == branch,
        "Pull request source or target changed.",
    )
    return info


def verify(item: Data, name: str) -> None:
    require(
        item["name"] == name and item["role"] == "unpublished" and not item.get("processing"),
        "Theme renamed, processing or no longer unpublished. Inspect it before retrying.",
    )


def save(path: Path, receipt: Data) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(receipt))
    temp.replace(path)


def receipt_for(path: Path, pr: str) -> Data:
    record: Data = json.loads(path.read_bytes())
    require(
        record["pr"] == pr
        and record["store"] == ENV["SHOPIFY_FLAG_STORE"]
        and record["name"] == "enso/" + path.stem,
        "Shopify preview ownership mismatch.",
    )
    return record


def url(record: Data) -> str:
    return f"https://{record['store']}/?preview_theme_id={theme_id(record)}"


def publish(path: Path, pr: str, head: str, branch: str) -> None:
    require(
        re.fullmatch("[a-f0-9]{40}", head)
        and run(["git", "rev-parse", "HEAD"], Path.cwd()).decode().strip() == head,
        "Candidate changed. Publish again.",
    )
    info = github(pr, branch)
    require(
        info["state"] == "OPEN" and info["headRefOid"] == head, "PR is closed or its head moved."
    )
    name = "enso/" + path.stem
    rows = inventory()
    record = receipt_for(path, pr) if path.exists() else {}
    previous = theme_id(record) if record else ""
    if previous in rows:
        verify(rows[previous], name)
        if record.get("head") == head:
            print(f"Shopify unpublished theme {previous} for {head}: {url(record)}")
            return
        flags = ["--theme", previous]
        # A failed push may partially modify the old preview. Invalidate its old evidence first.
        record.update(head=None)
        save(path, record)
    else:
        require(
            not any(i["name"] == name for i in rows.values()),
            "An unowned theme already has this task name. Check ownership.",
        )
        require(available(rows), "No Shopify preview slots. Close a preview or free a theme slot.")
        flags = ["--unpublished", "--theme", name]
    with tempfile.TemporaryDirectory() as tmp:
        snapshot(Path.cwd(), head, Path(tmp))
        result = theme("push", *flags, "--path", tmp)
    item = result["theme"]
    key = theme_id(item)
    require(key == previous if previous in rows else key not in rows, "Unexpected Shopify target.")
    require(
        item["name"] == name
        and item["role"] == "unpublished"
        and item.get("storeDomain") in (None, ENV["SHOPIFY_FLAG_STORE"]),
        "Unexpected Shopify preview target.",
    )
    record = dict(
        store=ENV["SHOPIFY_FLAG_STORE"], id=key, name=name, pr=pr, branch=branch, head=None
    )
    save(path, record)
    require(
        result.get("status") == "success" and result.get("issues") == [],
        "Incomplete Shopify upload. Resolve errors before QA.",
    )
    verify(inventory()[key], name)
    info = github(pr, branch)
    require(
        info["state"] == "OPEN" and info["headRefOid"] == head, "PR changed during preview upload."
    )
    note = f"Shopify unpublished theme {key} for {head}: {url(record)}"
    run(["gh", "pr", "comment", pr, "-R", ENV["WORKFLOW_REPO"], "--body", note], ROOT)
    record.update(head=head)
    save(path, record)
    print(note)


def link(path: Path, pr: str, head: str) -> None:
    record = receipt_for(path, pr)
    require(head and record["head"] == head, "No verified Shopify preview for this head.")
    info = github(pr, record["branch"])
    require(info["state"] == "OPEN" and info["headRefOid"] == head, "PR changed since publication.")
    verify(inventory()[theme_id(record)], record["name"])
    print(url(record))


def cleanup(path: Path, pr: str) -> None:
    if not path.exists():
        return
    record = receipt_for(path, pr)
    if github(pr, record["branch"])["state"] not in ("MERGED", "CLOSED"):
        return
    rows = inventory()
    key = theme_id(record)
    if key in rows:
        verify(rows[key], record["name"])
        theme("delete", "--theme", key, "--force")
    path.unlink()


def main(action: str, *args: str) -> bool:
    os.umask(0o077)
    store = ENV.get("SHOPIFY_FLAG_STORE", "")
    require(
        ENV.get("WORKFLOW_QA_PLATFORM") == "shopify"
        and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.myshopify\.com", store),
        "Set SHOPIFY_FLAG_STORE to the project's .myshopify.com domain.",
    )
    if action == "readiness":
        return readiness(inventory())
    if action == "capacity":
        require(
            ENV.get("WORKFLOW_SHOPIFY_GITHUB") == "on" and available(inventory()),
            "Shopify GitHub integration or theme slots unavailable.",
        )
        return True
    root = ROOT / "state" / "shopify" / store
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    locks = Path.home() / ".local/state/enso/shopify"
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (locks / store).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if action == "sweep":
            ok = True
            for path in root.glob("*.json"):
                try:
                    cleanup(path, json.loads(path.read_bytes())["pr"])
                except (PreviewError, ValueError, OSError, KeyError, TypeError):
                    ok = False
            return ok
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", args[0]), "Invalid task key.")
        path = root / (args[0] + ".json")
        if action == "publish":
            publish(path, *args[1:])
        elif action == "cleanup":
            cleanup(path, *args[1:])
        elif action == "link":
            link(path, *args[1:])
        else:
            raise PreviewError("Unknown Shopify action.")
    return True


if __name__ == "__main__":
    try:
        sys.exit(0 if main(*sys.argv[1:]) else 1)
    except PreviewError as exc:
        print(str(exc))
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        print(
            "Invalid Shopify configuration, CLI response or preview record. Verify before retrying."
        )
    sys.exit(1)
