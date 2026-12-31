#!/usr/bin/env bash
# Return the route to Enso. Only an explicit low-impact QA decision can skip
# signoff in material mode. Both paths have already passed through QA.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

mode="${WORKFLOW_SIGNOFF_MODE:-material}"
case "$mode" in
  always) route=full ;;
  off) route=short ;;
  material)
    qa="$(stage_output "$ENSO_TASK" qa)"
    decision="$(sed -n 's/^\*\*Signoff route:\*\*[[:space:]]*//p' <<<"$qa")"
    route=full
    [[ "$decision" != short ]] || route=short
    ;;
  *) echo "Unknown signoff mode" >&2; exit 1 ;;
esac
python3 - "$mode" "$route" <<'PYTHON'
import json
import sys

mode, route = sys.argv[1:]
print(json.dumps({"route": route, "message": f"Signoff policy {mode} selected {route}.",
                  "output": f"{mode}: {route}"}))
PYTHON
