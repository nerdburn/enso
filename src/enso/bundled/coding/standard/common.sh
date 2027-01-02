# Sourced by the workflow scripts beside it: settings plus small helpers.
# shellcheck shell=bash
here="$(cd "$(dirname "${BASH_SOURCE[1]}")" && pwd)"
# shellcheck source=/dev/null
. "$here/workflow.env"
export WORKFLOW_WIP_LIMIT="${WORKFLOW_WIP_LIMIT:-6}"
# A legacy direct-production project must migrate its release policy first.
if [ -x "$here/production-db" ] && [ "${WORKFLOW_BASE:-}" = main ]; then
  echo "Configure a separate integration branch before enabling the coding workflow." >&2
  exit 1
fi
if [ -x "$here/preview-db" ] && [ "${WORKFLOW_PREVIEW_DB:-off}" != isolated ]; then
  echo "Migrate the existing preview manager before running this workflow." >&2
  exit 1
fi

# stage_output REF STAGE: the latest accepted output of STAGE on task REF, or nothing.
stage_output() {
  "$ENSO_BIN" task show "$1" --workspace "$ENSO_WORKSPACE" --json | python3 "$here/stage_output.py" "$2"
}

# Read the linked ticket before forwarding a decision block. The PM can finish a
# ticket in Lore while its Enso task is still unwinding. Dispatch reconciles it.
decision_ticket_state() {
  if [ "${WORKFLOW_BOARD:-}" = off ]; then echo unlinked; return 0; fi
  (cd "$here" && python3 - "$ENSO_TASK" <<'PY'
import os, sys
if os.environ.get("LORE_QUEUE_BRIDGE"):
    sys.path.insert(0, os.path.dirname(os.environ["LORE_QUEUE_BRIDGE"]))
from lore_bridge import enso, lore, lore_key

code, task, error = enso("task", "show", sys.argv[1])
if code or not isinstance(task, dict):
    sys.exit(f"Cannot read task {sys.argv[1]}: {error}")
key = lore_key(task)
if key:
    _, item = lore("work", "show", key, "--json")
    if not isinstance(item, dict) or item.get("key") != key:
        sys.exit(f"Cannot read Lore ticket {key}")
    print("closed" if item.get("state") == "closed" or item.get("status") == "done" else "open")
else:
    print("unlinked")
PY
  )
}

# state REF FIELD: a field of publish-pr.sh's record for task REF (pr, head, branch).
state() {
  python3 -c 'import json, sys
try: print(json.load(open(sys.argv[1])).get(sys.argv[2], ""))
except (OSError, ValueError): print("")' "$here/state/$1.json" "$2"
}

# result OUTCOME MESSAGE [OUTPUT]: print a command stage's result and exit.
result() {
  python3 -c 'import json, sys; print(json.dumps({"outcome": sys.argv[1], "message": sys.argv[2], "output": sys.argv[3] or sys.argv[2]}))' "$1" "$2" "${3:-}"
  exit 0
}

# sync_base: bring the local base branch to origin's. enso cuts task worktrees from it and
# PM reads the checkout on it. Best effort; a failure is reported on stderr.
sync_base() {
  [ -n "${WORKFLOW_REPO_DIR:-}" ] || return 0
  if [ "$(git -C "$WORKFLOW_REPO_DIR" branch --show-current)" = "$WORKFLOW_BASE" ]; then
    git -C "$WORKFLOW_REPO_DIR" pull -q --ff-only origin "$WORKFLOW_BASE" >&2
  else
    git -C "$WORKFLOW_REPO_DIR" fetch -q origin "+$WORKFLOW_BASE:$WORKFLOW_BASE" >&2
  fi || { echo "could not update $WORKFLOW_BASE in $WORKFLOW_REPO_DIR from origin" >&2; return 1; }
}

# ticket TITLE: the Lore key a task title starts with ("APP-539: Book…" → APP-539).
ticket() { local k="${1%%:*}"; if [ "$k" != "$1" ] && [ "${#k}" -le 16 ]; then echo "$k"; else echo "${1:0:60}"; fi; }
# gist TEXT [N]: one line for a DM: git hints and worker chatter dropped, at most N characters.
gist() {
  python3 - "${2:-240}" "$1" <<'PY'
import re, sys
n, text = int(sys.argv[1]), sys.argv[2]
lines = [re.sub(r"\s*(\S+: )?hint:.*", "", l) for l in text.splitlines()
         if not re.match(r"\s*(hint:|enso-worker: \S+: turn \d+ started)", l)]
lines = [l for l in lines if l.strip()]
s = " ".join(" ".join(lines).split())
s = re.sub(r"^run [0-9a-f]{12} ended \(error\): ", "", s)
print(s if len(s) <= n else s[: n - 1].rsplit(" ", 1)[0] + "…")
PY
}
# operator TEXT: one short DM to the operator (the transport's notify target).
operator() { printf '%s\n' "$1" | "$ENSO_BIN" message send - --workspace "$ENSO_WORKSPACE" >/dev/null || echo "operator message not sent" >&2; }
