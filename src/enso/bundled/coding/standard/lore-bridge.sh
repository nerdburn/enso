#!/usr/bin/env bash
# Run Lore's Enso bridge with this project's settings. Committed queues use the
# bridge shipped with the installed CLI.
#
#   ./lore-bridge.sh dispatch     the <prefix>-lore-dispatch job: heartbeat, admit, reconcile
#   ./lore-bridge.sh maintain     repair, review and sweep without admitting tickets
#   ./lore-bridge.sh pick-preview   check capacity and preview a goal pick without dispatch
#   ./lore-bridge.sh transition   PROJECT.md after_transition hook
#
# dispatch admits new tickets only while fewer than WORKFLOW_WIP_LIMIT tasks are active.
# Blocked and signoff tasks (waiting on a person) and backlog do not count, so unanswered questions do
# not hold capacity.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
. "$here/common.sh"   # workflow.env plus sync_base, ticket, gist, operator
cmd="${1:?usage: lore-bridge.sh dispatch|maintain|transition|queue-preview|pick-preview|shopify-readiness|worker-gate|worker-status}"

case "$cmd" in
  shopify-readiness) exec python3 -I "$here/shopify_theme.py" readiness ;;
  worker-gate|worker-status) exec python3 "$here/worker_health.py" "${cmd#worker-}" ;;
esac

bridge="$here/lore_bridge.py"
if [ -n "${LORE_QUEUE_LABEL:-}" ]; then
  bridge="${LORE_QUEUE_BRIDGE:?committed dispatch requires the installed Lore bridge}"
  : "${LORE_BIN:?committed dispatch requires its matching Lore CLI}"
fi
if [ "$cmd" = queue-preview ]; then
  exec python3 "$bridge" queue-preview
fi

# Each legacy repair runs after queue recovery and may consume another slot.
# Re-read active work before changing a blocked task. Fail closed on a CLI error.
repair_slot_available() {
  "$ENSO_BIN" task list --project "$ENSO_PROJECT" --workspace "$ENSO_WORKSPACE" --json \
    | python3 -c 'import json, sys
idle = {"backlog", "blocked", "signoff", "done", "cancelled"}
active = sum(t["stage"] not in idle for t in json.load(sys.stdin))
sys.exit(0 if active < int(sys.argv[1]) else 1)' "$WORKFLOW_WIP_LIMIT"
}

if [ "$cmd" = maintain ]; then
  if [ "${WORKFLOW_QA_PLATFORM:-web}" = shopify ]; then
    python3 -I "$here/shopify_theme.py" sweep >&2 || echo "Shopify cleanup deferred" >&2
  fi
  export WORKER_ACCESS=clear
  if [ -n "${WORKFLOW_HEALTH_JOBS:-}" ] && ! python3 "$here/worker_health.py" maintain; then
    if [ "${WORKFLOW_WORKER_HEALTH:-shadow}" = on ]; then WORKER_ACCESS=hold; fi
  fi
  mkdir -p "$here/state"
  if [ "${WORKFLOW_RELEASE_STATUS:-off}" = on ]; then
    "$here/main-merge-check" >&2 || echo "Release migration status refresh needs a retry" >&2
  fi
  recovery="$(python3 "$here/queue_health.py" repair)" || { echo "technical repair deferred" >&2; exit 1; }
  # A paused project or concurrent owner must also suppress legacy repair paths.
  [ "$recovery" != skip ] || exit 0
  export NATIVE_RETRY=""
  if [ "${recovery%%$'\n'*}" = native ]; then
    NATIVE_RETRY=on
    while read -r incident status cause refs; do
      [[ "$incident" =~ ^[0-9]+$ ]] || continue
      mark="$here/state/review-$incident-$status.sent"
      case "$status" in
        escalated) advice="Automatic retries exhausted. Inspect the last failed run." ;;
        waiting) advice="Still waiting on GitHub after three reviews. Check the PR and CI." ;;
        unverified) advice="Enso couldn't verify a fix after three reviews. Check the blocker." ;;
        needs-adapter) advice="No automatic check is installed. Verify the prerequisite." ;;
        *) continue ;;
      esac
      if mkdir "$mark" 2>/dev/null; then
        printf '%s\n' "$refs ($cause). $advice See enso task show ${refs%%,*}." |
          "$ENSO_BIN" message send - --workspace "$ENSO_WORKSPACE" >/dev/null ||
          { rmdir "$mark"; echo "Recovery notice delivery deferred" >&2; }
      fi
    done <<<"$recovery"
  fi
  if [ "${WORKFLOW_PREVIEW_DB:-off}" = isolated ]; then
    python3 -I "$here/preview_db.py" sweep >&2 || echo "preview cleanup deferred" >&2
    (cd "$WORKFLOW_REPO_DIR" && python3 -I "$here/preview_db.py" sync-base "$WORKFLOW_BASE" "$(git rev-parse HEAD)") >&2 \
      || echo "integration preview refresh deferred" >&2
  fi
  # One repair for a CI failure several pull requests share; the others wait for it.
  python3 "$here/ci_shared.py" >&2 || echo "shared CI check deferred" >&2
  # Blocks nobody decided, put back automatically:
  #  - a restart of enso cancels in-flight stage runs ("… cancelled (enso stopped)");
  #  - a remote worker's run died on an infrastructure error ("ended (error): enso-worker:
  #    …") while its sandbox may still be working; the next run adopts the sandbox.
  #  - an operator changed the workflow while a run worked ("workflow changed during
  #    execution"): enso refuses that handoff; the next run hands the work off again.
  #  - edited tests that came from the base, not the task (see below).
  # At most 3 automatic resumes per task in 6 hours, so a persistent fault reaches a person.
  # A resume refused because the block's hooks are still pending is retried next run.
  for ref in $("$ENSO_BIN" task list --project "$ENSO_PROJECT" --workspace "$ENSO_WORKSPACE" --json \
      | python3 -c 'import json, sys
print(" ".join(t["ref"] for t in json.load(sys.stdin) if t.get("stage") == "blocked"))'); do
    why="$("$ENSO_BIN" task show "$ref" --workspace "$ENSO_WORKSPACE" --json | python3 -c 'import json, os, sys, datetime as dt
d = json.load(sys.stdin); h = d.get("handoff") or {}; msg = str(h.get("message", ""))
if h.get("actor") != "enso" or h.get("to_stage") != "blocked":
    sys.exit(0)
since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=6)
def recent(reason):  # automatic resumes for this same reason in the last 6 hours
    return sum(1 for e in d.get("events") or [] if f"Resumed automatically: {reason}" in str(e.get("message"))
               and dt.datetime.fromisoformat(e["created_at"]) > since)
why = ""
if os.environ.get("NATIVE_RETRY") and h.get("from_stage") in ("build", "review", "qa", "merge") and (
        msg.startswith("Integration pending: ") or "ended (error): enso-worker:" in msg or msg.endswith("(enso stopped)")):
    sys.exit(0)
if msg.startswith("Integration pending: "):
    why = "integration verification is pending"
elif msg.endswith("(enso stopped)"):
    why = "a restart of enso interrupted its run"
elif "ended (error): enso-worker:" in msg:
    if os.environ.get("WORKER_ACCESS") == "hold" and "vercel sandbox list failed" in msg:
        sys.exit(0)
    why = "its remote worker hit an infrastructure error"
elif msg.startswith("workflow changed during execution"):
    why = "the workflow was updated while its run was working"
elif msg.startswith("Changed tests or check files need approval"):
    why = "approval"
elif msg.startswith("Verification budget exhausted"):
    why = "budget"
BUDGET = "its attempts went to worker errors or approval gates"
if why == "budget" and recent(BUDGET) >= 3:
    print("stuck|it keeps running out of attempts")
elif why in ("approval", "budget") or not why:
    print(why)
elif why.startswith("the workflow was updated"):
    print(why)  # caused by an operator change, not a fault: never capped
elif recent(why) >= 3:
    print("stuck|" + why)  # the operator hears once; see below
else:
    print(why)')"
    if [[ "$why" == stuck\|* ]]; then
      # Three automatic resumes in six hours did not get it through: tell the operator once.
      mark="$here/state/$ref.stuck"; stamp="$(printf '%s' "$why" | cksum | cut -d' ' -f1)-$(date +%Y%m%d)"
      if [ "$(cat "$mark" 2>/dev/null)" != "$stamp" ]; then
        title="$("$ENSO_BIN" task show "$ref" --workspace "$ENSO_WORKSPACE" --json | python3 -c 'import json, sys; print(json.load(sys.stdin).get("title", ""))')"
        echo "*$(ticket "$title")* is stuck: ${why#stuck|}, 3 times in 6 hours. Look at it, then \`enso task resume $ref\`." >&2 && echo "$stamp" > "$mark"
      fi
      why=""
    fi
    if [ -n "$why" ]; then
      repair_slot_available || continue
    fi
    if [ "$why" = budget ]; then
      # Out of verification attempts. Attempts spent on worker errors and approval gates
      # are not a failing change: reset and hand off again (counted as an automatic resume).
      # Checks that failed are: the operator hears once.
      why=""
      shown="$("$ENSO_BIN" workflow show "$ref" --workspace "$ENSO_WORKSPACE" 2>/dev/null || true)"
      if grep -qE ': failed \(attempt' <<<"$shown"; then
        mark="$here/state/$ref.budget"; stamp="$(date +%Y%m%d)-$(grep -c . <<<"$shown")"
        if [ "$(cat "$mark" 2>/dev/null)" != "$stamp" ]; then
          title="$("$ENSO_BIN" task show "$ref" --workspace "$ENSO_WORKSPACE" --json | python3 -c 'import json, sys; print(json.load(sys.stdin).get("title", ""))')"
          echo "*$(ticket "$title")* is stuck: its checks keep failing and it is out of attempts. \`enso workflow show $ref\`" >&2 && echo "$stamp" > "$mark"
        fi
      elif env -u ENSO_RUN_ID "$ENSO_BIN" workflow retry "$ref" --workspace "$ENSO_WORKSPACE" \
          --message "Attempts went to worker errors or approval gates, not failed checks." >/dev/null 2>&1; then
        why="its attempts went to worker errors or approval gates, not failed checks"
      fi
    fi
    if [ "$why" = approval ]; then
      # Build rebased onto the base itself (resolving conflicts the after:build hook could
      # not), so the base's own test edits look like the task's. `task rebase` moves the
      # trusted start to the base it now contains; then only the task's own edits count.
      # Its own edits, if any, block again on the next handoff and wait for a person.
      why=""
      if env -u ENSO_RUN_ID "$ENSO_BIN" task rebase "$ref" --workspace "$ENSO_WORKSPACE" --json 2>/dev/null \
          | python3 -c 'import json, sys; sys.exit(0 if json.load(sys.stdin).get("changed") else 1)'; then
        why="its branch now contains the latest $WORKFLOW_BASE, so only its own test edits count"
      else
        # The task's own edits: the reviewer approves sound ones and escalates the rest.
        "$here/rules-review.sh" "$ref" || true
      fi
    fi
    if [ -n "$why" ]; then
      # Not as this dispatch run: enso lets a run move only the task it claimed. The resume
      # is the operator's standing policy above, carried out by dispatch.
      env -u ENSO_RUN_ID "$ENSO_BIN" task resume "$ref" --workspace "$ENSO_WORKSPACE" \
        --message "Resumed automatically: $why." >&2 \
        && echo "$ref: resumed ($why)" >&2 || true
    fi
  done
  # Stage results recorded under an older workflow definition (an operator changed
  # PROJECT.md) go stale, and enso then silently skips the task. Send it back to the first
  # stale stage; the committed work carries over and is handed on again.
  for ref in $("$ENSO_BIN" task list --project "$ENSO_PROJECT" --workspace "$ENSO_WORKSPACE" --json \
      | python3 -c 'import json, sys
print(" ".join(t["ref"] for t in json.load(sys.stdin)
               if t.get("stage") not in ("backlog", "blocked", "done", "cancelled") and not t.get("claim_run_id")))'); do
    shown="$("$ENSO_BIN" task show "$ref" --workspace "$ENSO_WORKSPACE" 2>/dev/null || true)"
    grep -q "required work is missing or stale" <<<"$shown" || continue
    repair_slot_available || continue
    route="$("$ENSO_BIN" task show "$ref" --workspace "$ENSO_WORKSPACE" --json | python3 -c 'import json, sys; print(json.load(sys.stdin).get("route") or "full")')"
    env -u ENSO_RUN_ID "$ENSO_BIN" workflow reroute "$ref" --workspace "$ENSO_WORKSPACE" --route "$route" \
      --message "Resumed automatically: its earlier stage results went stale after a workflow settings change." >&2 \
      && echo "$ref: rerouted (stale results)" >&2 || true
  done
  # Remote workers: stop sandboxes whose task has moved on (best effort).
  if [ "$WORKER_ACCESS" = clear ] && [ -x "$HOME/.local/bin/enso-worker" ] && [ -s "$HOME/.config/enso-agent/worker-jobs" ]; then
    "$HOME/.local/bin/enso-worker" sweep >&2 || true
  fi
  exit 0
fi

if [ "$cmd" = dispatch ] || [ "$cmd" = pick-preview ]; then
  # New tasks start from the local base branch: keep it at origin's.
  if [ "$cmd" = dispatch ]; then sync_base || true; fi
  counts="$("$ENSO_BIN" task list --project "$ENSO_PROJECT" --workspace "$ENSO_WORKSPACE" --json \
    | python3 "$here/queue_health.py" counts)"
  read -r active waiting <<<"$counts"
  room=$(( WORKFLOW_WIP_LIMIT - active ))
  (( room < 0 )) && room=0
  (( room < LORE_MAX_NEW )) && LORE_MAX_NEW=$room
  export LORE_MAX_NEW
  if [ "$cmd" = pick-preview ]; then
    export PICK_DRY=1 WORKFLOW_PICK=on
    exec python3 "$here/pick.py"
  fi
  # Close tickets a person finished and merged outside the workflow, before any is picked.
  python3 "$here/merged_tickets.py" >&2 || true
  if [ "${WORKFLOW_WORKER_HEALTH:-shadow}" = on ] && [[ " ${WORKFLOW_HEALTH_JOBS:-} " == *"-build "* ]] &&
      ! python3 "$here/worker_health.py" gate; then
    LORE_MAX_NEW=0  # renew existing claims but do not feed a paused build pool
  fi
  if [ -n "${LORE_QUEUE_LABEL:-}" ] && [ "${WORKFLOW_PICK_WAITING_MAX:-3}" != off ] &&
      (( waiting >= ${WORKFLOW_PICK_WAITING_MAX:-3} )); then
    LORE_MAX_NEW=0
  fi
  if (( LORE_MAX_NEW > 0 )) && [ "${WORKFLOW_QA_PLATFORM:-web}" = shopify ] &&
      ! python3 -I "$here/shopify_theme.py" capacity >&2; then
    LORE_MAX_NEW=0
  fi
  # The picker may replenish the queue. The bridge still owns claims and admission.
  if (( LORE_MAX_NEW > 0 )) && [[ "${WORKFLOW_PICK:-off}" =~ ^(on|shadow)$ ]]; then
    python3 "$here/pick.py" >&2 || echo "Goal selection deferred. Continuing normal dispatch." >&2
  fi
fi
if [ "$cmd" != dispatch ]; then
  # Keep long technical output in Enso. Oversized Lore comments prevent reconciliation.
  message="${ENSO_MESSAGE:-}"
  if [ "$cmd" = transition ] && [ "${#message}" -gt 4000 ]; then
    export ENSO_MESSAGE="${ENSO_MESSAGE:0:4000} … (truncated; full message on the enso task)"
  fi
  if [[ "$cmd:${ENSO_TO_STAGE:-}:${ENSO_BLOCK_KIND:-}" == transition:blocked:decision ]]; then
    ticket_state="$(decision_ticket_state)"
    [ "$ticket_state" = closed ] && exit 0
  fi
  exec python3 "$bridge" "$cmd"
fi
# Record dispatch errors in Enso history for the maintenance job.
exec python3 "$bridge" dispatch
