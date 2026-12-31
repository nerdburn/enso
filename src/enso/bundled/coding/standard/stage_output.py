"""Print the latest accepted output of one stage from `enso task show REF --json` on stdin."""

import json
import sys

STAGE = sys.argv[1]


def text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "output", "summary", "message"):
            if isinstance(value.get(key), str):
                return value[key]
    return ""


task = json.load(sys.stdin)

# The contract lists revisions in task history order, including invalidated outputs.
contract = task.get("contract") or {}
rows = contract.get("outputs")
latest = ""
if isinstance(rows, list):
    current = [row for row in rows if row.get("stage") == STAGE and row.get("valid")]
    if current:
        latest = text(max(current, key=lambda row: row["revision"]).get("data"))
elif STAGE in (contract.get("inputs") or {}):
    row = contract["inputs"][STAGE]
    latest = text(row.get("data")) if row.get("valid", True) else ""
else:
    # Older Enso payloads expose only accepted runs.
    runs = [
        r
        for r in task.get("workflow") or []
        if isinstance(r, dict)
        and r.get("stage") == STAGE
        and r.get("status", "accepted") == "accepted"
        and text(r.get("output")).strip()
    ]
    if runs:
        newest = max(runs, key=lambda r: r.get("ended_at") or r.get("started_at") or "")
        latest = text(newest["output"])

print(latest.strip())
