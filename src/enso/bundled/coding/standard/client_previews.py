"""Build external review links only for configured protected branch previews."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urlencode, urlsplit

TEAM = os.environ.get("WORKFLOW_CLIENT_TEAM", "")
PROJECTS = json.loads(os.environ.get("WORKFLOW_CLIENT_PREVIEWS") or "{}")
TTL = 14 * 86400


def vercel(path: str, body: dict | None = None) -> dict:
    command = ["vercel", "api", path, "--scope", TEAM]
    if body is not None:
        command += ["--method", "PATCH", "--input", "-"]
    result = subprocess.run(
        command,
        input=json.dumps(body) if body is not None else "",
        text=True,
        capture_output=True,
        timeout=20,
    )
    if result.returncode:
        raise RuntimeError("Vercel preview sharing request failed")
    return json.loads(result.stdout)


def active_share(data: dict) -> str | None:
    for key, grant in (data.get("protectionBypass") or {}).items():
        if (
            grant.get("scope") == "shareable-link"
            and (grant.get("expires") or float("inf")) > time.time()
        ):
            return key
    return None


def client_links(pr: str, urls: list[str] | None = None) -> list[str]:
    repo = os.environ.get("WORKFLOW_REPO", "")
    if not (
        re.fullmatch(r"[a-z0-9-]+", TEAM)
        and re.fullmatch(r"[\w.-]+/[\w.-]+", repo)
        and re.fullmatch(r"https://github\.com/" + re.escape(repo) + r"/pull/[1-9][0-9]*", pr, re.I)
    ):
        return []
    head = json.loads(
        subprocess.check_output(
            [
                "gh",
                "pr",
                "view",
                pr,
                "--json",
                "headRefName,headRefOid" + (",comments" if urls is None else ""),
            ],
            text=True,
            timeout=20,
        )
    )
    if urls is None:
        urls = sorted(
            {
                url
                for comment in head["comments"]
                if comment["author"]["login"] in ("vercel", "vercel[bot]")
                for url in re.findall(r"https://[a-z0-9-]+\.vercel\.app", comment["body"])
            }
        )
    links = []
    for url in urls:
        host = urlsplit(url).hostname or ""
        name = next(
            (
                key
                for key in PROJECTS
                if re.fullmatch(r"[a-z0-9-]+", key)
                and re.fullmatch(
                    re.escape(key) + r"-git-[a-z0-9-]+-" + re.escape(TEAM) + r"\.vercel\.app", host
                )
            ),
            None,
        )
        if not name:
            continue
        project, path = PROJECTS[name]
        if not re.fullmatch(r"prj_[A-Za-z0-9]+", project) or not re.fullmatch(
            r"/[a-zA-Z0-9/_-]*", path
        ):
            continue
        try:
            alias = vercel("/v4/aliases/" + host)
            if alias.get("alias") != host or alias.get("projectId") != project:
                continue
            deployment = vercel("/v13/deployments/" + alias["deploymentId"])
            meta = deployment.get("meta") or {}
            if (
                deployment.get("projectId") != project
                or deployment.get("readyState") != "READY"
                or deployment.get("target") == "production"
                or meta.get("githubCommitSha") != head["headRefOid"]
                or meta.get("githubCommitRef") != head["headRefName"]
            ):
                continue
            share = active_share(alias)
            if not share:
                try:
                    share = active_share(
                        vercel("/aliases/" + alias["uid"] + "/protection-bypass", {"ttl": TTL})
                    )
                except RuntimeError:
                    # A concurrent signoff may already have created this branch's link.
                    share = active_share(vercel("/v4/aliases/" + host))
            if share:
                links.append("https://" + host + path + "?" + urlencode({"_vercel_share": share}))
        except (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError):
            print("Could not prepare client preview for " + host, file=sys.stderr)
    return links


if __name__ == "__main__":
    for link in client_links(sys.argv[1]):
        print(link)
