"""A finished call as a Markdown document, handed to the configured record command.

The broker sends each call's transcript when it ends. Enso keeps no copy: the command in
``phone.record`` files the document wherever the installation keeps project memory.
"""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import Config
from ..formatting import preview

RECORD_TIMEOUT = 120.0
TITLE_WIDTH = 80

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Record:
    """One call ready to file."""

    call: str
    title: str
    date: str  # YYYY-MM-DD, in the installation's local time
    caller: str
    text: str


def build(caller: str, call: dict[str, Any]) -> Record | None:
    """The document for a call, or ``None`` when the caller said nothing worth keeping."""
    turns = [
        (turn.get("role") == "caller", str(turn.get("text") or "").strip())
        for turn in call.get("turns") or []
        if isinstance(turn, dict)
    ]
    turns = [(mine, said) for mine, said in turns if said]
    if not any(mine for mine, _ in turns):
        return None
    started = call.get("started")
    when = (
        datetime.fromtimestamp(started).astimezone()
        if isinstance(started, (int, float)) and started > 0
        else datetime.now().astimezone()
    )
    topic = preview(str(call.get("title") or "").strip(), TITLE_WIDTH)
    title = f"Phone call with {caller}{f': {topic}' if topic else ''} ({when:%Y-%m-%d %H:%M})"
    lines = [f"# {title}", "", f"- When: {when:%Y-%m-%d %H:%M %Z}"]
    seconds = call.get("seconds")
    if isinstance(seconds, (int, float)) and seconds > 0:
        lines.append(f"- Length: {max(1, round(seconds / 60))} min")
    lines.append(f"- Caller: {caller}, by phone to the assistant")
    summary = str(call.get("summary") or "").strip()
    if summary:
        lines += ["", "## Summary", "", summary]
    lines += ["", "## Transcript", ""]
    lines += [f"**{caller if mine else 'Assistant'}:** {said}\n" for mine, said in turns]
    return Record(
        call=str(call.get("call") or ""),
        title=title,
        date=f"{when:%Y-%m-%d}",
        caller=caller,
        text="\n".join(lines).rstrip() + "\n",
    )


def run(config: Config, record: Record) -> bool:
    """Run ``phone.record`` on the document; ``False`` when it failed and should be retried.

    The command runs from the Enso home with the document's path in ``ENSO_CALL_FILE`` and
    its title, date, caller name and call id beside it. The file is removed afterwards.
    """
    with tempfile.TemporaryDirectory(prefix="enso-call-") as folder:
        path = Path(folder) / f"phone-call-{record.date}.md"
        path.write_text(record.text, encoding="utf-8")
        try:
            done = subprocess.run(
                config.phone.record,
                cwd=config.paths.home,
                env={
                    **os.environ,
                    "ENSO_CALL_FILE": str(path),
                    "ENSO_CALL_TITLE": record.title,
                    "ENSO_CALL_DATE": record.date,
                    "ENSO_CALL_FROM": record.caller,
                    "ENSO_CALL_ID": record.call,
                },
                capture_output=True,
                text=True,
                timeout=RECORD_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("phone record command failed: %s", exc)
            return False
    if done.returncode != 0:
        log.warning(
            "phone record command exited %s: %s", done.returncode, preview(done.stderr, 300)
        )
        return False
    return True
