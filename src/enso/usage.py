"""The usage ledger: what each provider turn consumed, kept after its run is pruned.

Jobs, chat turns and heartbeats all append here, one row per model per turn. The ledger
answers what a workspace or project cost over a period. A row's cost is the provider
CLI's estimate at list prices; on a subscription it measures work, not an invoice.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from typing import Literal

from . import db
from .config import Paths
from .providers import Usage

log = logging.getLogger(__name__)

Source = Literal["job", "chat", "heartbeat"]

# What a report may group by, and the expression that yields each group's name.
GROUPS: dict[str, str] = {
    "workspace": "workspace",
    "project": "COALESCE(project, '')",
    "task": "COALESCE(task, '')",
    "source": "source",
    "ref": "ref",
    "model": "model",
    "day": "substr(at, 1, 10)",
}


@dataclass(frozen=True)
class Total:
    """One group's consumption over the period asked for."""

    name: str
    turns: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float
    unpriced: int  # rows the provider gave no price for; their cost is not in cost_usd

    def as_dict(self) -> dict:
        return asdict(self)


def record(
    paths: Paths,
    usage: Sequence[Usage],
    *,
    workspace: str,
    source: Source,
    provider: str,
    ref: str = "",
    run_id: str | None = None,
    project: str | None = None,
    task: str | None = None,
) -> None:
    """Append one turn's consumption. Bookkeeping must never fail the work it describes."""
    if not usage:
        return
    at = db.now()
    try:
        with db.transaction(paths) as con:
            con.executemany(
                """INSERT INTO _enso_usage
                   (at, workspace, source, ref, run_id, project, task, provider, model,
                    input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        at,
                        workspace,
                        source,
                        ref,
                        run_id,
                        project,
                        task,
                        provider,
                        used.model,
                        used.input_tokens,
                        used.output_tokens,
                        used.cache_read_tokens,
                        used.cache_write_tokens,
                        used.cost_usd,
                    )
                    for used in usage
                ],
            )
    except sqlite3.Error, db.UnsupportedDatabaseError, OSError:
        log.warning("could not record usage for %s %s", source, ref or workspace, exc_info=True)


def totals(
    paths: Paths,
    *,
    by: str = "workspace",
    since: date | None = None,
    until: date | None = None,
    workspace: str | None = None,
) -> list[Total]:
    """Sum the ledger by one dimension; ``since`` and ``until`` are whole UTC days, inclusive."""
    key = GROUPS[by]
    where, values = ["1"], []
    if since is not None:
        where.append("at >= ?")
        values.append(since.isoformat())
    if until is not None:
        where.append("at < ?")
        values.append((until + timedelta(days=1)).isoformat())
    if workspace is not None:
        where.append("workspace = ?")
        values.append(workspace)
    with db.reader(paths) as con:
        rows = con.execute(
            f"""SELECT {key} AS name, COUNT(DISTINCT at || ref) AS turns,
                       SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens,
                       SUM(cache_read_tokens) AS cache_read_tokens,
                       SUM(cache_write_tokens) AS cache_write_tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                       SUM(cost_usd IS NULL) AS unpriced
                FROM _enso_usage WHERE {" AND ".join(where)}
                GROUP BY name ORDER BY cost_usd DESC, name""",
            values,
        ).fetchall()
    return [Total(**dict(row)) for row in rows]
