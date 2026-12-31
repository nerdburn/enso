#!/usr/bin/env python3
"""Close Lore tickets whose work was merged outside the workflow (dispatch, before the pick).

    merged_tickets.py      WORKFLOW_MERGED_TICKETS=off|shadow|on (default on)

A person can finish a ticket without the agent: claim it or not, open a pull request,
merge it. Nothing then tells Lore, and the agent would pick the ticket up later. Every
half hour this reads the pull requests merged into WORKFLOW_BASE in the last
WORKFLOW_MERGED_DAYS days (default 14) and compares them with Lore's open tickets.

A ticket is closed (moved to `done`, with the pull request as evidence) only on a strong
match, a pull request merged after the ticket was created that either

  - says it closes the ticket: `Closes APP-123`, `Fixes APP-123`, `Resolves APP-123`
    (any tense; several keys may follow one word) in its title or description; or
  - comes from a branch named for the ticket (`app-123-new-tabs`, `dev/APP-123`).

A pull request that only mentions a ticket, or reverts it, is a weak match: the ticket
stays open and the operator is told once, so a ticket with several pull requests is not
closed by the first. The first run reports no weak matches: it only records the ones that
exist, and later runs report new ones.

Only `todo`, `in_progress` and `blocked` tickets are looked at. A ticket in `review` is
delivered work waiting on a person, and stays there.

Tickets this workflow holds (LORE_HOLDER's claims) are left alone: the bridge closes
those itself. A ticket set to an open status after the pull request merged, by a person
or by Lore's own reading of the work, is a decision and stays open; so does a ticket a
person moves back after it was closed here.

    shadow   tell the operator what it would close, close nothing
    on       close strong matches and tell the operator
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODE = os.environ.get("WORKFLOW_MERGED_TICKETS", "on") or "on"
PROJECT = os.environ.get("LORE_PROJECT", "")
REPO = os.environ.get("WORKFLOW_REPO", "")
BASE = os.environ.get("WORKFLOW_BASE", "")
HOLDER = os.environ.get("LORE_HOLDER", "")
DAYS = int(os.environ.get("WORKFLOW_MERGED_DAYS", "14") or 14)
EVERY = int(os.environ.get("WORKFLOW_MERGED_EVERY", "1800") or 1800)
STATE = HERE / "state" / "merged-tickets.json"
# `review` is left alone: there the work is delivered and waits on a person's check.
OPEN = {"todo", "in_progress", "blocked"}
KEY = r"[A-Za-z][A-Za-z0-9]*-\d+"
CLOSES = re.compile(
    rf"\b(?:clos(?:e|es|ed|ing)|fix(?:es|ed|ing)?|resolv(?:e|es|ed|ing))\b:?\s+({KEY}(?:(?:\s*,\s*|\s+and\s+|\s*&\s*|\s+){KEY})*)",
    re.I,
)


def keys_of(ticket: dict) -> list[str]:
    """The ticket's Lore key and, when it mirrors a tracker issue, that issue's key."""
    found = [str(ticket.get("key") or "")]
    external = ticket.get("external")
    if isinstance(external, dict) and re.fullmatch(KEY, str(external.get("key") or "")):
        found.append(str(external["key"]))
    return [k.upper() for k in found if k]


def mentions(text: str, key: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(key)}(?!\d)", text, re.I) is not None


def closing_keys(text: str) -> set[str]:
    found: set[str] = set()
    for m in CLOSES.finditer(text):
        found.update(k.upper() for k in re.findall(KEY, m.group(1)))
    return found


def is_revert(pr: dict) -> bool:
    """A revert names the ticket whose work it takes back out."""
    return "revert" in str(pr.get("headRefName") or "").lower() or str(
        pr.get("title") or ""
    ).lower().startswith("revert")


def match(ticket: dict, pr: dict) -> str:
    """`strong`, `weak` or `` for one ticket and one merged pull request."""
    created = str(ticket.get("created") or "")[:10]
    if created and str(pr.get("mergedAt") or "")[:10] < created:
        return ""
    text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
    branch = str(pr.get("headRefName") or "")
    revert = is_revert(pr)
    closes = closing_keys(text)
    weak = False
    for key in keys_of(ticket):
        if not revert and (key in closes or mentions(branch, key)):
            return "strong"
        weak = weak or mentions(text, key) or mentions(branch, key)
    return "weak" if weak else ""


def decide(
    tickets: list[dict], prs: list[dict], state: dict, holder: str = ""
) -> tuple[list[tuple[dict, dict]], list[tuple[dict, dict]]]:
    """(to close, to mention): each a list of (ticket, pull request)."""
    closed, told = state.get("closed", {}), state.get("told", {})
    close, mention = [], []
    for t in tickets:
        if t.get("status") not in OPEN:
            continue
        claim = t.get("claim") or {}
        if holder and claim.get("holder") == holder:
            continue
        key = str(t.get("key"))
        strong = [
            p for p in prs if match(t, p) == "strong" and p["number"] not in closed.get(key, [])
        ]
        latest = max(strong, key=lambda p: str(p.get("mergedAt"))) if strong else None
        # Work that was merged and then reverted is not finished.
        reverted = latest is not None and any(
            is_revert(p)
            and match(t, p) == "weak"
            and str(p.get("mergedAt")) > str(latest.get("mergedAt"))
            for p in prs
        )
        if latest is not None and not reverted:
            close.append((t, latest))
            continue
        for p in prs:
            if (
                match(t, p) == "weak"
                and p["number"] not in told.get(key, [])
                and p["number"] not in closed.get(key, [])
            ):
                mention.append((t, p))
    return close, mention


def kept_open(history: list[dict], merged_at: str) -> str:
    """Why the ticket stays open: someone (a person, or Lore's own reading of the work) set
    an open status after the pull request merged. Empty when nobody did."""
    for e in reversed(history or []):
        move = (e.get("change") or {}).get("status")
        if (
            str(e.get("at") or "") > merged_at
            and isinstance(move, list)
            and len(move) == 2
            and move[1] in OPEN | {"review"}
        ):
            return str(e.get("reason") or f"moved to {move[1]} by {e.get('by')}")[:160]
    return ""


def run(*args: str, timeout: int = 180) -> str:
    out = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])}: {(out.stderr or out.stdout).strip()[:300]}")
    return out.stdout


def operator(text: str) -> None:
    enso = os.environ.get("ENSO_BIN", "enso")
    subprocess.run(
        [enso, "message", "send", "-", "--workspace", os.environ.get("ENSO_WORKSPACE", "")],
        input=text,
        text=True,
        capture_output=True,
    )


def label(t: dict, p: dict) -> str:
    return f"*{t['key']}* {str(t.get('title') or '')[:70]} (<{p['url']}|#{p['number']}>)"


def main() -> int:
    if MODE not in ("shadow", "on") or not (PROJECT and REPO and BASE):
        return 0
    first = not STATE.exists()
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        state = {}
    if time.time() - float(state.get("checked", 0)) < EVERY and not os.environ.get("MERGED_DRY"):
        return 0
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=DAYS)).date().isoformat()
    prs = json.loads(
        run(
            "gh",
            "pr",
            "list",
            "-R",
            REPO,
            "--state",
            "merged",
            "--base",
            BASE,
            "--search",
            f"merged:>={since}",
            "--limit",
            "300",
            "--json",
            "number,title,body,headRefName,mergedAt,url",
        )
    )
    tickets = json.loads(run("lore", "work", "list", "--json", "-p", PROJECT))
    close, mention = decide(tickets, prs, state, HOLDER)
    if os.environ.get("MERGED_DRY"):
        for t, p in close:
            shown = json.loads(run("lore", "work", "show", t["key"], "--json", "-p", PROJECT))
            why = kept_open(shown.get("history") or [], str(p.get("mergedAt") or ""))
            print(
                f"{'left open, reopened after the merge' if why else 'would close'} "
                f"{t['key']} ({t.get('status')}): PR #{p['number']} {p.get('headRefName')}"
            )
        for t, p in mention:
            print(f"mentions only {t['key']} ({t.get('status')}): PR #{p['number']}")
        return 0
    return reconcile(state, close, mention, first)


def reconcile(state: dict, close: list, mention: list, first: bool) -> int:
    done, failed = [], []
    held = []
    for t, p in close:
        try:
            shown = json.loads(run("lore", "work", "show", t["key"], "--json", "-p", PROJECT))
            why = kept_open(shown.get("history") or [], str(p.get("mergedAt") or ""))
        except Exception as exc:
            failed.append(f"{label(t, p)}: {str(exc)[:120]}")
            continue
        if why:
            # Opened again after the merge: a decision, not an oversight. Say so once.
            if p["number"] not in state.get("told", {}).get(t["key"], []):
                state.setdefault("told", {}).setdefault(t["key"], []).append(p["number"])
                held.append(f"{label(t, p)}: {why}")
            continue
        if MODE == "on":
            try:
                run(
                    "lore",
                    "work",
                    "move",
                    t["key"],
                    "done",
                    "-p",
                    PROJECT,
                    "--source",
                    p["url"],
                    "--reason",
                    f"Merged outside the agent workflow: pull request #{p['number']} into {BASE}",
                    "--by",
                    HOLDER or "enso",
                )
            except Exception as exc:  # a claim or a sync conflict: say so, try again next time
                failed.append(f"{label(t, p)}: {str(exc)[:120]}")
                continue
        state.setdefault("closed", {}).setdefault(t["key"], []).append(p["number"])
        done.append(label(t, p))
    for t, p in mention:
        state.setdefault("told", {}).setdefault(t["key"], []).append(p["number"])
    lines = []
    if done:
        head = (
            "Closed in Lore, merged outside the workflow"
            if MODE == "on"
            else "Would close in Lore (shadow mode), merged outside the workflow"
        )
        lines.append(f"{head}: " + "; ".join(done) + ".")
    if held and not first:
        lines.append(
            "Merged, but set open again afterwards, so left open: " + "; ".join(held) + "."
        )
    if failed:
        lines.append("Could not close: " + "; ".join(failed) + ".")
    if mention and not first:
        by_ticket: dict[str, list[str]] = {}
        for t, p in mention:
            by_ticket.setdefault(f"*{t['key']}* {str(t.get('title') or '')[:60]}", []).append(
                f"<{p['url']}|#{p['number']}>"
            )
        shown = [f"{name} ({', '.join(links)})" for name, links in list(by_ticket.items())[:12]]
        more = f"; and {len(by_ticket) - 12} more" if len(by_ticket) > 12 else ""
        lines.append(
            "Mentioned by a merged pull request but left open for review: "
            + "; ".join(shown)
            + more
            + "."
        )
    if lines:
        operator("\n".join(lines))
    state["checked"] = time.time()
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state))
    print(f"merged tickets: {len(done)} closed, {len(mention)} mentioned, {len(failed)} failed")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # never break dispatch; the error line reaches the job log
        print(f"merged_tickets.py: {exc}", file=sys.stderr)
        sys.exit(0)
