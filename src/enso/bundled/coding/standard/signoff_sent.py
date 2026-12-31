"""Recognize a previously delivered Slack signoff for the same reviewed version."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path


def version(tx: dict) -> tuple[str, str, dict] | None:
    # Before the route stage existed, QA itself entered signoff. Both events
    # identify the same immutable QA output even though their transactions differ.
    qa = tx.get("accepted_output") if tx["stage"] == "qa" else tx["inputs"].get("qa")
    signoff = next((s for s in tx["definition"]["stages"] if s["name"] == "signoff"), None)
    if tx["stage"] in ("qa", "route") and tx.get("candidate") and qa and signoff:
        return tx["candidate"], qa, signoff
    return None


def delivered(
    db: sqlite3.Connection, event: dict, channel: str, mentions: str, thread: str = ""
) -> bool:
    prefix = f"{mentions}I finished *{event['title']}*"
    for attempt in event.get("deliveries", []):
        if attempt.get("status") != "passed":
            continue
        end = datetime.fromisoformat(attempt["at"])
        start = end - timedelta(milliseconds=attempt["duration_ms"] + 1000)
        # A best-effort hook can exit successfully after a Slack error. Require
        # a sent Slack message (top-level, or a reply in the ticket's source thread)
        # with a receipt in this delivery window.
        if db.execute(
            """
            SELECT 1 FROM messages WHERE workspace=? AND transport='slack' AND target=?
            AND (thread IS NULL OR thread=?) AND status='sent' AND message_id IS NOT NULL
            AND message_id!='' AND created_at BETWEEN ? AND ? AND substr(text,1,length(?))=? LIMIT 1
        """,
            (
                event["workspace"],
                channel,
                thread or None,
                start.isoformat(),
                end.isoformat(),
                prefix,
                prefix,
            ),
        ).fetchone():
            return True
    return False


def already_sent(
    db: sqlite3.Connection, ref: str, event_id: str, channel: str, mentions: str, thread: str = ""
) -> bool:
    rows = db.execute(
        """
        SELECT e.data, t.data FROM _enso_workflow_events e
        JOIN _enso_workflow_transactions t ON t.id=e.transaction_id
        WHERE e.task_ref=? AND json_extract(e.data,'$.name')='after:signoff'
        ORDER BY e.rowid
    """,
        (ref,),
    )
    previous: list[tuple[tuple[str, str, dict] | None, dict]] = []
    for event_json, tx_json in rows:
        event = json.loads(event_json)
        identity = version(json.loads(tx_json))
        if event["event_id"] == event_id:
            return bool(
                identity
                and any(
                    prior == identity and delivered(db, old, channel, mentions, thread)
                    for prior, old in previous
                )
            )
        previous.append((identity, event))
    return False


if __name__ == "__main__":
    try:
        uri = (Path(os.environ["ENSO_HOME"]) / "enso.db").resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=3) as db:
            found = already_sent(
                db, os.environ["ENSO_TASK"], os.environ["ENSO_EVENT_ID"], *sys.argv[1:]
            )
    except (KeyError, ValueError, TypeError, sqlite3.Error, OSError):
        print(
            "Could not verify a previous approval delivery; sending the request.", file=sys.stderr
        )
        found = False
    sys.exit(0 if found else 1)
