#!/usr/bin/env python3
"""Choose the agent's next Lore ticket from the project's goals (dispatch, before the bridge).

    pick.py            WORKFLOW_PICK=off|shadow|on (default off)

Lore owns the order: the roadmap's current goals (`lore recall roadmap`) name the tickets
that support them, and `lore work list` is the ranked backlog. A candidate is an open,
unclaimed `todo` ticket assigned to no one, that supports a current goal and has no
`no-agent` label. Candidates are ordered by goal priority, then short-term goals first,
then Lore's rank.

With TYPESAFE_API_KEY, Jev screens the first few candidates (one request each, three
yes/no judgments): is it work an agent can do (code, not contracts or accounts), can a
brief be written without a client decision, and does it introduce UI the client has not
seen (which the design route will use). Without a key, the screen is skipped.

    shadow  tell the operator once a day (or when the choice changes) what it would pick
    on      refill a labeled queue, or assign directly for legacy assignment dispatch

Pick at most one ticket when there is capacity and no eligible commitment is waiting.
Assignment-only installations check existing assignments instead of a queue label.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import signal
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
MODE = os.environ.get("WORKFLOW_PICK", "off")
PROJECT = os.environ.get("LORE_PROJECT", "")
ASSIGNEE = os.environ.get("LORE_ASSIGNEE", "")
QUEUE = os.environ.get("LORE_QUEUE_LABEL", "").strip()
CLI = os.environ.get("LORE_BIN") or "lore"
CURRENT = {"planned", "in_progress", "active", "open"}
PRIORITY = {"P1": 0, "P2": 1, "P3": 2}
SCREEN = int(os.environ.get("WORKFLOW_PICK_SCREEN", "10"))
# Two projects on one tracker (an app's web and API repos): {"web": {"assignee": "…",
# "about": "what lives in that repo"}, "api": {…}, "both": "api"}. Jev routes each pick;
# a ticket needing both goes to the "both" project, whose PM adds a ticket for the other.
ROUTES = json.loads(os.environ.get("WORKFLOW_PICK_ROUTES") or "{}")
ASSIGNEES = {r["assignee"].lower() for k, r in ROUTES.items() if isinstance(r, dict)} or {
    ASSIGNEE.lower()
}


def lore(*args: str) -> Any:
    out = subprocess.run([CLI, *args, "-p", PROJECT], capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise RuntimeError(f"lore {' '.join(args[:2])} failed (exit {out.returncode})")
    if "--json" in args:
        return json.loads(out.stdout)


def goals() -> list[dict]:
    data = lore("recall", "roadmap", "--json")
    found = (data.get("roadmap") or {}).get("goals") if isinstance(data, dict) else None
    if found is None and isinstance(data, dict):
        found = data.get("goals")
    if not isinstance(found, list):
        raise ValueError("invalid Lore roadmap")
    return [
        g
        for g in found
        if str(g.get("status", "planned")) in CURRENT and g.get("kind", "goal") == "goal"
    ]


GOALS: list[dict] = []


def normalized(value: str) -> str:
    return " ".join(value.lower().split())


def queue_label(value: str) -> bool:
    label = normalized(value)
    return label in (normalized(QUEUE), "up-next") or label.startswith("up-next-")


def waiting(tickets: list[dict]) -> bool:
    for t in tickets:
        if t["status"] != "todo" or t.get("claim"):
            continue
        owner = (t.get("assignee") or "").strip().lower()
        if not QUEUE:
            if owner in ASSIGNEES:
                return True
            continue
        labels = {normalized(x) for x in t.get("labels") or []}
        if (
            owner in ("", ASSIGNEE.strip().lower())
            and normalized(QUEUE) in labels
            and "no-agent" not in labels
        ):
            return True
    return False


def deferred(key: str) -> bool:
    """An explicit queue removal must survive subsequent empty-queue passes."""
    item = lore("work", "show", key, "--json")
    if item["key"] != key:
        raise ValueError("unexpected Lore ticket")
    for entry in item["history"]:
        change = entry.get("change", {}).get("labels")
        if change:
            before, after = change
            if any(queue_label(x) for x in before or []) and not any(
                queue_label(x) for x in after or []
            ):
                return True
    return False


def candidates(tickets: list[dict]) -> list[dict]:
    support: dict[str, dict] = {}
    GOALS[:] = goals()
    for g in GOALS:
        for key in g.get("work_items") or []:
            best = support.get(key)
            rank = (
                PRIORITY.get(g.get("priority", ""), 3),
                0 if g.get("horizon") == "short_term" else 1,
            )
            if best is None or rank < best["_rank"]:
                support[key] = {**g, "_rank": rank}
    out, loose = [], []
    for i, t in enumerate(tickets):
        labels = [normalized(x) for x in t.get("labels") or []]
        if t.get("status") != "todo" or t.get("claim") or t.get("assignee") or "no-agent" in labels:
            continue
        if QUEUE and any(queue_label(x) for x in labels):
            continue
        if t.get("key") in support:
            g = support[t["key"]]
            out.append({**t, "goal": g, "_order": (*g["_rank"], i)})
        elif "nightly" not in labels:
            # An automated check report alone is not a user-facing regression.
            # A goal link or explicit queue label can still prioritize it.
            loose.append({**t, "goal": None, "_order": (9, 9, i)})
    # Goal-linked tickets first; then the rest of the ranked backlog, which Jev must
    # judge to advance one of the current goals.
    return sorted(out, key=lambda t: t["_order"]) + loose


QUESTIONS = {
    "agent_work": {
        "type": "noul",
        "instructions": (
            "Is `ticket` software work a coding agent could carry out in the "
            "project's code (build, fix, change or test something), rather than "
            "work only people can do (contracts, legal, accounts, meetings, "
            "research with clients, content the client must write)?"
        ),
        "criteria": {
            "true": "Code or configuration work an agent can do",
            "false": "Needs people, not code",
        },
    },
    "ready": {
        "type": "noul",
        "instructions": (
            "Could a brief for `ticket` be written from what it says, or would the "
            "agent first need a decision from the client that the ticket leaves "
            "open (scope, which option, approval of an approach)?"
        ),
        "criteria": {
            "true": "Clear enough to start; small details can be asked later",
            "false": "Blocked on an open client decision",
        },
    },
    "new_ui": {
        "type": "noul",
        "instructions": (
            "Does `ticket` introduce user interface the client has not seen yet: a "
            "new screen, page, component, flow or layout, rather than changing "
            "copy, styling, behaviour or bugs in existing screens?"
        ),
        "criteria": {
            "true": "New UI that needs design approval",
            "false": "No new UI, or changes to existing UI only",
        },
    },
}


def typesafe_key() -> str:
    """From the environment, else the agent's env file (read at service start only)."""
    if os.environ.get("TYPESAFE_API_KEY"):
        return os.environ["TYPESAFE_API_KEY"]
    env = Path.home() / ".config" / "enso-agent" / "env"
    try:
        for line in env.read_text().splitlines():
            line = line.strip().removeprefix("export ")
            if line.startswith("TYPESAFE_API_KEY="):
                return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def screen(t: dict) -> dict | None:
    key = typesafe_key()
    if not key:
        return None
    state: dict = {
        "ticket": {
            "key": t["key"],
            "title": t.get("title", ""),
            "labels": t.get("labels") or [],
            "description": str(t.get("description") or "")[:3000],
        },
    }
    questions = dict(QUESTIONS)
    if t["goal"]:
        state["goal"] = {"outcome": t["goal"].get("item", ""), "why": t["goal"].get("why", "")}
    else:
        state["goals"] = [str(g.get("item", ""))[:300] for g in GOALS[:15]]
        questions["defect"] = {
            "type": "noul",
            "instructions": (
                "Is `ticket` a defect in existing behaviour that users or the client "
                "run into (something broken, wrong or missing that should already "
                "work), rather than new work or a nice-to-have?"
            ),
            "criteria": {
                "true": "A real bug or regression people hit",
                "false": "New work, a request, or not a defect",
            },
        }
        questions["goal_fit"] = {
            "type": "noul",
            "instructions": (
                "Would finishing `ticket` clearly move one of the project's current "
                "`goals` forward, rather than being unrelated housekeeping?"
            ),
            "criteria": {
                "true": "Clearly advances a listed goal",
                "false": "Unrelated to the listed goals, or only marginal",
            },
        }
    routes = {k: r for k, r in ROUTES.items() if isinstance(r, dict)}
    if routes:
        criteria = {k: f"Only the {k} repository: {r.get('about', k)}" for k, r in routes.items()}
        criteria["both"] = "Needs changes in more than one of these repositories"
        questions["repo"] = {
            "type": "choice",
            "instructions": "Which code repository does `ticket` need changed?",
            "criteria": criteria,
        }
    body = json.dumps(
        {"model": os.environ.get("JEV_MODEL", "jev-latest"), "state": state, "questions": questions}
    ).encode()
    req = urllib.request.Request(
        "https://api.typesafe.ai/v1/systemone",
        data=body,
        method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        answers = json.load(resp).get("answers", {})
    out: dict = {
        k: float((answers.get(k) or {}).get("noul", 0.0))
        for k, q in questions.items()
        if q["type"] == "noul"
    }
    if "repo" in questions:
        out["repo"] = (answers.get("repo") or {}).get("choice")
    return out


def has_capacity() -> bool:
    """Recheck active work, signoffs and human blockers for this project."""
    from queue_health import counts  # type: ignore[import-not-found]  # Deployed sibling adapter.

    enso = os.environ.get("ENSO_BIN", "enso")
    out = subprocess.run(
        [
            enso,
            "task",
            "list",
            "--project",
            os.environ.get("ENSO_PROJECT", ""),
            "--workspace",
            os.environ.get("ENSO_WORKSPACE", ""),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if out.returncode:
        raise RuntimeError("cannot check the queue before picking")
    active, waiting_count = counts(json.loads(out.stdout))
    waiting_limit = os.environ.get("WORKFLOW_PICK_WAITING_MAX") or "3"
    return active < int(os.environ.get("WORKFLOW_WIP_LIMIT", "6")) and (
        waiting_limit == "off" or waiting_count < int(waiting_limit)
    )


def operator(text: str) -> None:
    enso = os.environ.get("ENSO_BIN", "enso")
    subprocess.run(
        [enso, "message", "send", "-", "--workspace", os.environ.get("ENSO_WORKSPACE", "")],
        input=text,
        text=True,
        capture_output=True,
    )


def skip(reason: str) -> int:
    if os.environ.get("PICK_DRY"):
        print(f"No goal pick: {reason}")
    return 0


def destination(verdict: dict | None) -> tuple[str, str] | None:
    """Each labeled dispatcher fills only its own repository's queue."""
    if not ROUTES:
        return ASSIGNEE, ""
    if not verdict:
        return None
    repo = verdict.get("repo")
    route = ROUTES.get("both") if repo == "both" else repo
    target = ROUTES.get(route)
    if not isinstance(target, dict) or (QUEUE and target["assignee"].lower() != ASSIGNEE.lower()):
        return None
    note = f" ({route} repo)"
    if repo == "both":
        note += ", brief to include a follow-up for the other repository"
    return target["assignee"], note


def main() -> int:
    if MODE not in ("shadow", "on") or not PROJECT or not ASSIGNEE:
        return 0
    if int(os.environ.get("LORE_MAX_NEW", "0") or 0) <= 0 or not has_capacity():
        return skip("admission or waiting limit reached")
    if "," in QUEUE or normalized(QUEUE) == "no-agent":
        raise ValueError("expected a single queue label")
    tickets = lore("work", "list", "--json")
    if waiting(tickets):
        return skip("eligible work is already waiting")
    return choose(tickets)


def choose(tickets: list[dict]) -> int:
    cands = candidates(tickets)
    pick, verdict, skipped = None, None, []
    for t in cands[:SCREEN]:
        v = screen(t)
        if v is None and t["goal"] is None:
            continue  # without Jev, only goal-linked tickets are picked
        fits = v is not None and (
            t["goal"] is not None
            or (GOALS and v.get("goal_fit", 0) >= 0.6)
            or v.get("defect", 0.0) >= 0.7
        )
        if v is None or (v["agent_work"] >= 0.6 and v["ready"] >= 0.5 and fits):
            dest = destination(v)
            if dest is None:
                skipped.append(f"{t['key']} (other or unknown repository)")
                continue
            if QUEUE and deferred(t["key"]):
                skipped.append(f"{t['key']} (previously removed from queue)")
                continue
            target, route_note = dest
            pick, verdict = t, v
            break
        why_not = (
            "not agent work"
            if v["agent_work"] < 0.6
            else "needs a client decision"
            if v["ready"] < 0.5
            else "not tied to a current goal"
        )
        skipped.append(f"{t['key']} ({why_not})")
    if pick is None:
        return skip("no eligible candidate passed screening")
    goal = pick["goal"]
    if goal:
        why = (
            f"supports “{str(goal.get('item', ''))[:90]}” "
            f"({goal.get('priority', '?')}, {str(goal.get('horizon', '')).replace('_', ' ')})"
        )
    else:
        why = (
            "a user-facing bug, next in Lore's backlog"
            if verdict and verdict.get("defect", 0) >= 0.7 and verdict.get("goal_fit", 0) < 0.6
            else "next in Lore's backlog that advances a current goal (Jev)"
        )
    why += route_note
    ui = ", new UI, so designs first" if verdict and verdict["new_ui"] >= 0.5 else ""
    line = f"*{pick['key']}* {pick.get('title', '')[:80]}: {why}{ui}"
    if QUEUE:
        line += f" → {QUEUE}"
    if os.environ.get("PICK_DRY"):
        print(
            f"would pick: {line}"
            + (f" | screened {verdict}" if verdict else "")
            + (f" | skipped {skipped}" if skipped else "")
        )
        return 0
    if MODE == "shadow":
        mark = HERE / "state" / "pick.shadow"
        stamp = f"{dt.date.today()} {pick['key']}"
        if (mark.read_text().strip() if mark.exists() else "") != stamp:
            extra = f" Skipped: {', '.join(skipped)}." if skipped else ""
            operator(f"Would pick next (shadow mode): {line}.{extra}")
            mark.parent.mkdir(exist_ok=True)
            mark.write_text(stamp)
        print(f"pick (shadow): {pick['key']}")
        return 0
    reason = (
        "--reason",
        f"Picked by the agent: {why}{ui}",
        "--by",
        os.environ.get("LORE_HOLDER", "enso"),
    )
    if QUEUE:
        # Screening can take time. Yield to changes in commitments, rank or ownership.
        # Only add the label. Lore checks rank and ownership again on the actual claim.
        if not has_capacity() or lore("work", "list", "--json") != tickets:
            print("Goal pick deferred because capacity or the backlog changed")
            return 0
        lore("work", "label", pick["key"], "--add", QUEUE, *reason)
    else:
        lore("work", "set", pick["key"], "--assignee", target, *reason)
    print(f"picked {pick['key']}: {why}")
    return 0


def expired(*_: object) -> None:
    raise TimeoutError("goal selection timed out")


if __name__ == "__main__":
    # Bound the optional picker so a slow screen cannot starve claim renewal.
    signal.signal(signal.SIGALRM, expired)
    signal.alarm(90)
    try:
        sys.exit(main())
    except Exception as exc:  # never break dispatch; the error line reaches the job log
        print(
            f"pick.py: {exc if isinstance(exc, RuntimeError) else type(exc).__name__}",
            file=sys.stderr,
        )
        sys.exit(1)
