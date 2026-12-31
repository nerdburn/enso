"""One preview database per reviewed branch on a dedicated Neon preview endpoint.

Only the orchestrator sees the manager credential. The project supplies a trusted
recipe in workflow.env. Never run a candidate with the orchestrator environment.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit, urlunsplit


def require(ok: object, message: str) -> None:
    if not ok:
        raise SystemExit(message)


def run(args: list[str], **kw: Any) -> str:
    return subprocess.run(
        args, capture_output=True, check=True, text=True, timeout=180, **kw
    ).stdout.strip()


def private(path: Path) -> str:
    st = path.lstat()
    require(
        path.resolve() == path
        and stat.S_ISREG(st.st_mode)
        and st.st_uid == os.getuid()
        and not st.st_mode & 0o077
        and st.st_nlink == 1,
        "Expected a private preview file",
    )
    return path.read_text().strip()


def save(path: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        json.dump(data, f)
    os.replace(f.name, path)


def sql(uri: str, query: str) -> str:
    conn = urlsplit(uri)
    if not conn.username or not conn.password or not conn.hostname:
        raise SystemExit("Missing database connection details")
    return run(
        ["/usr/bin/psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"],
        input=query,
        env={
            "PATH": "/usr/bin:/bin",
            "PGHOST": conn.hostname,
            "PGUSER": unquote(conn.username),
            "PGPASSWORD": unquote(conn.password),
            "PGDATABASE": conn.path[1:],
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": "/etc/ssl/certs/ca-certificates.crt",
            "PGCONNECT_TIMEOUT": "15",
        },
    )


def setup_schema(uri: str, head: str, commands: list[list[str]]) -> None:
    # A remote build has no node_modules on the VM. Install inside the isolated
    # snapshot without any VM credentials. Only migration/seed get the branch URL.
    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory) / "source.tar"
        app = Path(directory) / "app"
        app.mkdir()
        run(["git", "archive", "-o", str(archive), head])
        run(["tar", "-xf", str(archive), "-C", str(app)])
        require(not os.path.lexists(app / "node_modules"), "Unexpected bundled dependencies")
        sandbox = [
            "bwrap",
            "--unshare-all",
            "--share-net",
            "--die-with-parent",
            "--new-session",
            "--ro-bind",
            "/usr",
            "/usr",
            "--symlink",
            "usr/bin",
            "/bin",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--ro-bind",
            "/etc/resolv.conf",
            "/etc/resolv.conf",
            "--ro-bind",
            "/etc/ssl/certs",
            "/etc/ssl/certs",
            "--bind",
            str(app),
            "/app",
            "--chdir",
            "/app",
        ]
        env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp"}
        for i, argv in enumerate(commands):
            require(
                isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv),
                "Expected a preview setup argument list",
            )
            run(
                sandbox + argv,
                env=dict(env, DATABASE_URL=uri) if i else env,
                stdin=subprocess.DEVNULL,
            )


def profile(env: Mapping[str, str]) -> dict:
    cfg = json.loads(env["WORKFLOW_PREVIEW_PROFILE"])
    require(
        cfg["repo"] == env["WORKFLOW_REPO"]
        and cfg["base"] == env["WORKFLOW_BASE"]
        and cfg["base"] not in ("main", "master", "production")
        and re.fullmatch(r"[a-z0-9-]+", cfg["base"])
        and re.fullmatch(r"[a-z0-9-]+", cfg["team"])
        and re.fullmatch(r"prj_[A-Za-z0-9]+", cfg["project"])
        and re.fullmatch(r"[a-z0-9-]+/[a-z][a-z0-9]{0,15}", cfg["prefix"])
        and re.fullmatch(r"[a-z0-9_-]+", cfg["directory"])
        and re.fullmatch(r"ep-[a-z0-9-]+(?:[.][a-z0-9-]+)+[.]neon[.]tech", cfg["host"])
        and re.fullmatch(r"[a-z0-9_]+_preview_manager", cfg["role"])
        and isinstance(cfg["setup"], list)
        and len(cfg["setup"]) >= 2
        and all(
            isinstance(cmd, list) and cmd and all(isinstance(a, str) for a in cmd)
            for cmd in cfg["setup"]
        ),
        "Invalid preview profile or repository binding",
    )
    return cfg


class Preview:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.repo = cfg["repo"]
        self.project = cfg["project"]
        self.base = cfg["base"]
        self.prefix = cfg["prefix"]
        self.root = Path.home() / ".config/enso-agent" / cfg["directory"]
        st = self.root.lstat()
        require(
            self.root.resolve() == self.root
            and st.st_uid == os.getuid()
            and not st.st_mode & 0o077,
            "Expected a private preview directory",
        )
        self.manager = private(self.root / "manager-url")
        u = urlsplit(self.manager)
        require(
            u.scheme in ("postgres", "postgresql")
            and u.hostname == cfg["host"]
            and u.username == cfg["role"]
            and u.password
            and u.port in (None, 5432),
            "Unexpected Neon preview manager",
        )
        self.label = "Enso preview " + self.repo + " " + self.prefix
        self.endpoint = u

    def key(self, branch: str) -> str:
        if branch == self.base:
            return self.prefix.split("/")[1] + "_base"
        require(
            re.fullmatch(re.escape(self.prefix) + r"-[1-9][0-9]{0,10}", branch),
            "Unexpected ticket branch",
        )
        return branch.split("/")[1]

    def api(self, path: str, body: dict | None = None, method: str = "GET") -> Any:
        args = ["vercel", "api", path, "--scope", self.cfg["team"], "-X", method]
        if body is not None:
            args += ["--input", "-"]
        return json.loads(run(args, input=json.dumps(body) if body else "") or "null")

    def binding(self, branch: str) -> str | None:
        project = self.api("/v9/projects/" + self.project)
        link = project["link"]
        require(
            project["id"] == self.project
            and link["productionBranch"] not in (branch, self.base)
            and (link["org"] + "/" + link["repo"]).lower() == self.repo.lower(),
            "Unexpected Vercel production branch or repository",
        )
        entries = [
            e
            for e in self.api(f"/v10/projects/{self.project}/env")["envs"]
            if e["key"] == "DATABASE_URL"
            and "preview" in e["target"]
            and e.get("gitBranch") in (None, "", branch)
        ]
        if not entries:
            return None
        require(
            len(entries) == 1
            and entries[0].get("gitBranch") == branch
            and entries[0].get("comment") == self.label
            and entries[0]["target"] == ["preview"]
            and entries[0]["type"] == "sensitive",
            "Conflicting preview database binding",
        )
        return entries[0]["id"]

    def identity(self, branch: str, record: dict) -> str:
        name = self.key(branch).replace("-", "_preview_")
        u = urlsplit(record["DATABASE_URL"])
        require(
            record["branch"] == branch
            and record["project"] == self.project
            and (u.hostname, u.username, u.path) == (self.endpoint.hostname, name, "/" + name)
            and re.fullmatch("[0-9a-f]{64}", u.password),
            "Preview database identity mismatch",
        )
        return name

    def provision(self, branch: str, head: str, path: Path, binding: str | None) -> dict:
        key = self.key(branch)
        name = key.replace("-", "_preview_")
        u = self.endpoint
        if not path.exists():
            require(not binding, "Restore missing preview state before provisioning")
            require(
                not sql(
                    self.manager,
                    f"SELECT 1 FROM pg_roles WHERE rolname='{name}' UNION "
                    f"SELECT 1 FROM pg_database WHERE datname='{name}'",
                ),
                "Preview name already in use",
            )
            uri = urlunsplit(
                (
                    "postgresql",
                    f"{name}:{secrets.token_hex(32)}@{u.hostname}",
                    "/" + name,
                    u.query,
                    "",
                )
            )
            save(path, dict(DATABASE_URL=uri, branch=branch, project=self.project))
        record = json.loads(private(path))
        self.identity(branch, record)
        require(not binding or binding == record.get("binding"), "Unexpected preview binding ID")
        uri = record["DATABASE_URL"]
        if not sql(self.manager, f"SELECT 1 FROM pg_roles WHERE rolname='{name}'"):
            sql(self.manager, f"CREATE ROLE {name} LOGIN PASSWORD '{urlsplit(uri).password}'")
        if not sql(self.manager, f"SELECT 1 FROM pg_database WHERE datname='{name}'"):
            sql(self.manager, f"CREATE DATABASE {name} TEMPLATE template0")
        sql(
            self.manager,
            f"REVOKE ALL ON DATABASE {name} FROM PUBLIC; "
            f"GRANT CONNECT, CREATE ON DATABASE {name} TO {name}",
        )
        sql(
            urlunsplit(u._replace(path="/" + name)),
            f"GRANT USAGE, CREATE ON SCHEMA public TO {name}",
        )
        require(
            sql(uri, "SELECT current_database() || '/' || current_user") == name + "/" + name,
            "Unexpected preview login",
        )
        if record.get("prepared_head") != head:
            setup_schema(uri, head, self.cfg["setup"])
            if self.cfg.get("qa_sql"):
                email = self.cfg["qa_email"]
                require(
                    re.fullmatch("[a-z0-9+._-]+@example.invalid", email),
                    "Expected a synthetic QA address",
                )
                record["qa_email"] = email
                password = record.setdefault("qa_password", secrets.token_urlsafe(24))
                salt = secrets.token_hex(16)
                digest = hashlib.scrypt(
                    password.encode(),
                    salt=salt.encode(),
                    n=131072,
                    r=8,
                    p=1,
                    maxmem=192 * 1024**2,
                    dklen=64,
                ).hex()
                sql(
                    uri,
                    self.cfg["qa_sql"]
                    .replace("{email}", email)
                    .replace("{hash}", salt + ":" + digest),
                )
            record["prepared_head"] = head
            save(path, record)
        return record

    def deploy(self, branch: str, head: str, path: Path, record: dict, binding: str | None) -> None:
        if not binding:
            record["redeploy"] = True
            save(path, record)
            self.api(
                f"/v10/projects/{self.project}/env",
                {
                    "key": "DATABASE_URL",
                    "type": "sensitive",
                    "value": record["DATABASE_URL"],
                    "target": ["preview"],
                    "gitBranch": branch,
                    "comment": self.label,
                },
                "POST",
            )
            record["binding"] = self.binding(branch)
            require(record["binding"], "Vercel did not confirm the preview binding")
            save(path, record)
        # Git may have started a build before the branch-specific setting existed.
        query = urlencode({"projectId": self.project, "branch": branch, "limit": 20})
        retried = False
        for _ in range(70):
            rows = self.api("/v6/deployments?" + query)["deployments"]
            dep = next(
                (
                    d
                    for d in rows
                    if d.get("target") in (None, "preview")
                    and (d.get("meta") or {}).get("githubCommitSha") == head
                    and d["meta"].get("githubCommitRef") == branch
                ),
                None,
            )
            if dep and dep["state"] in ("READY", "ERROR", "CANCELED"):
                if not retried and (record.get("redeploy") or dep["state"] != "READY"):
                    run(
                        [
                            "vercel",
                            "redeploy",
                            dep["uid"],
                            "--environment",
                            "preview",
                            "--scope",
                            self.cfg["team"],
                            "--no-wait",
                        ]
                    )
                    retried = True
                    original = dep["uid"]
                elif not retried or dep["uid"] != original:
                    require(dep["state"] == "READY", "Preview deployment failed")
                    require(
                        re.fullmatch(r"[a-z0-9-]+[.]vercel[.]app", dep["url"]),
                        "Invalid preview URL",
                    )
                    require(self.binding(branch) == record["binding"], "Preview binding changed")
                    require(
                        run(["git", "ls-remote", "origin", "refs/heads/" + branch]).split()[0]
                        == head,
                        "Branch moved during deployment",
                    )
                    record.pop("redeploy", None)
                    record.update(
                        deployment=dep["uid"],
                        preview_url="https://" + dep["url"] + "/",
                        ready_head=head,
                    )
                    save(path, record)
                    return
            time.sleep(3)
        raise SystemExit("Awaiting a ready preview for the reviewed commit")

    def cleanup(self, branch: str, path: Path) -> None:
        require(branch != self.base, "Cannot clean up the integration branch")
        if not path.exists():
            return
        record = json.loads(private(path))
        name = self.identity(branch, record)
        head = record.get("prepared_head")
        require(re.fullmatch("[0-9a-f]{40}", head or ""), "No prepared commit")
        query = urlencode(
            {"head": self.repo.split("/")[0] + ":" + branch, "state": "all", "per_page": 100}
        )
        prs = json.loads(run(["gh", "api", f"repos/{self.repo}/pulls?" + query]))
        if (
            len(prs) >= 100
            or any(pr["state"] == "open" for pr in prs)
            or not any(
                pr.get("merged_at")
                and pr["base"]["ref"] == self.base
                and pr["head"]["sha"] == head
                and pr["head"]["ref"] == branch
                and pr["head"]["repo"]["full_name"] == self.repo
                for pr in prs
            )
        ):
            return
        refs = json.loads(run(["gh", "api", f"repos/{self.repo}/git/matching-refs/heads/{branch}"]))
        if any(r["ref"] == "refs/heads/" + branch and r["object"]["sha"] != head for r in refs):
            return
        binding = self.binding(branch)
        if binding:
            require(binding == record.get("binding"), "Unexpected preview binding ID")
            self.api(f"/v9/projects/{self.project}/env/{binding}", method="DELETE")
        sql(self.manager, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        sql(self.manager, f"DROP ROLE IF EXISTS {name}")
        path.unlink()
        # Retire any private QA handoff for a manually merged preview, too.
        state = Path(__file__).resolve().parent / "state"
        for note in state.glob("*.qa.json"):
            info = json.loads(private(note))
            if (
                info.get("preview_url") == record.get("preview_url")
                and info.get("ready_head") == head
            ):
                note.unlink(missing_ok=True)

    def handle(self, mode: str, branch: str, head: str | None = None) -> None:
        key = self.key(branch)
        path = self.root / (key + ".json")
        with (self.root / (key + ".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if mode == "cleanup":
                return self.cleanup(branch, path)
            require(
                mode in ("before-push", "after-push", "sync-base")
                and (branch == self.base) == (mode == "sync-base"),
                "Invalid preview operation",
            )
            if head is None:
                raise SystemExit("Missing head")
            origin = run(["git", "remote", "get-url", "origin"])
            require(
                origin in (f"https://github.com/{self.repo}.git", f"git@github.com:{self.repo}.git")
                and re.fullmatch("[0-9a-f]{40}", head or "")
                and run(["git", "rev-parse", "HEAD"]) == head,
                "Expected a matching preview checkout",
            )
            if mode != "before-push":
                require(
                    run(["git", "ls-remote", "origin", "refs/heads/" + branch]).split()[0] == head,
                    "Remote branch moved during publish",
                )
            if (
                mode == "sync-base"
                and path.exists()
                and json.loads(private(path)).get("ready_head") == head
            ):
                return
            binding = self.binding(branch)
            record = self.provision(branch, head, path, binding)
            if mode != "before-push":
                self.deploy(branch, head, path, record, binding)
                if mode == "after-push":
                    task = os.environ["ENSO_TASK"]
                    require(re.fullmatch(r"[A-Z0-9]+-[0-9]+", task), "Invalid task reference")
                    state = Path(__file__).resolve().parent / "state"
                    state.mkdir(mode=0o700, exist_ok=True)
                    save(
                        state / (task + ".qa.json"),
                        {
                            k: record[k]
                            for k in ("ready_head", "preview_url", "qa_email", "qa_password")
                            if k in record
                        },
                    )


def main(argv: list[str]) -> None:
    os.umask(0o077)
    preview = Preview(profile(os.environ))
    if argv == ["sweep"]:
        for p in preview.root.glob(preview.prefix.split("/")[1] + "-*.json"):
            preview.handle("cleanup", preview.prefix.split("/")[0] + "/" + p.stem)
    else:
        preview.handle(*argv)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (Exception, KeyboardInterrupt) as exc:
        sys.exit(
            "Preview operation failed ("
            + type(exc).__name__
            + "). Check the private profile and provider access."
        )
