#!/usr/bin/env bash
# Lifecycle hook (after:blocked, after:signoff): tell the right person a task needs them.
#
#   question from pm/build/qa  → configured triage channel, otherwise project approvers
#   ready for signoff          → the client channel: summary, PR, preview, "approve?"
#   failure / approval of edited tests / a block from publish or merge
#                              → the operator (the transport's notify target)
#   a person's own stop or block (no stage run) → nothing
#
# Best effort: a failed hook would hold the task until retried, so a lost notice only logs.
set -euo pipefail
# shellcheck source=/dev/null
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

ref="$ENSO_TASK"
title="${ENSO_TASK_TITLE:-$ref}"
message="${ENSO_MESSAGE:-}"
mentions="$(for u in $WORKFLOW_APPROVERS; do printf '<@%s> ' "$u"; done)"

source_thread() {
  [ "${WORKFLOW_SOURCE_THREAD:-off}" = on ] || return 0
  "${LORE_BIN:-lore}" work show "$key" -p "$LORE_PROJECT" --json 2>/dev/null | python3 -c '
import json, re, sys
from urllib.parse import urlparse, parse_qs
try: sources = json.load(sys.stdin).get("sources") or []
except ValueError: sources = []
for url in sources:
    if not isinstance(url, str): continue
    parsed = urlparse(url)
    if parsed.scheme != "https" or not re.fullmatch(r"([a-z0-9-]+\.)?slack\.com", parsed.netloc):
        continue
    m = re.fullmatch(r"/archives/([A-Z0-9]+)/p(\d{10})(\d{6})/?", parsed.path)
    if m and m[1] == sys.argv[1]:
        ts = parse_qs(parsed.query).get("thread_ts", [f"{m[2]}.{m[3]}"])[0]
        if re.fullmatch(r"\d{10}\.\d{6}", ts):
            print(ts)
            break' "$1" || true
}

post() {  # Fall back only within the same channel if the thread disappeared.
  local text out
  text="$(cat)"
  if [ -n "$2" ] && out="$(printf '%s\n' "$text" | "$ENSO_BIN" slack send - \
    --channel "$1" --thread "$2" --workspace "$ENSO_WORKSPACE" "${@:3}")"; then
    printf '%s\n' "$out"
    return 0
  fi
  printf '%s\n' "$text" | "$ENSO_BIN" message send - --to "slack:$1" --workspace "$ENSO_WORKSPACE" "${@:3}"
}

send() {
  post "$1" "${2:-}" >/dev/null \
    || echo "notify.sh: not sent to ${1:-operator}: $ref" >&2
}

# A block made outside a stage run (no ENSO_RUN_ID) is a person's, or the agent acting on
# a person's word in chat (pause, defer, handoff): that thread already has the answer.
[ "$ENSO_TO_STAGE" = blocked ] && [ -z "${ENSO_RUN_ID:-}" ] && exit 0
# The maintenance pass owns bounded integration retries and one exhaustion notice.
[ "$ENSO_TO_STAGE" = blocked ] && [ "${ENSO_FROM_STAGE:-}" = merge ] && [[ "$message" == "Integration pending: "* ]] && exit 0
# A run cancelled by a restart of enso: dispatch resumes the task on its own.
[ "$ENSO_TO_STAGE" = blocked ] && [[ "$message" == *"(enso stopped)" ]] && exit 0
# Edited tests waiting for approval: dispatch's reviewer (rules-review.sh) approves sound
# edits and sends the operator only the ones it escalates.
[ "$ENSO_TO_STAGE" = blocked ] && [[ "$message" == "Changed tests or check files need approval:"* ]] && exit 0
# A handoff refused because the operator changed the workflow mid-run: dispatch resumes it.
[ "$ENSO_TO_STAGE" = blocked ] && [[ "$message" == "workflow changed during execution"* ]] && exit 0

# A remote worker's infrastructure error: dispatch resumes it, and tells the operator only
# if it keeps failing.
[ "$ENSO_TO_STAGE" = blocked ] && [[ "$message" == *"ended (error): enso-worker:"* ]] && exit 0

# Out of verification attempts: dispatch resets it when no check failed, else tells the operator.
[ "$ENSO_TO_STAGE" = blocked ] && [[ "$message" == "Verification budget exhausted"* ]] && exit 0

# Technical failures stay on the task and in the job log. Decision and signoff hooks
# below still deliver questions to the people who can answer them.
if [ "$ENSO_TO_STAGE" = blocked ] && [ "${ENSO_BLOCK_KIND:-}" = failure ]; then
  exit 0
fi

# A verified prerequisite can clear without interrupting the operator.
if [ "$ENSO_TO_STAGE" = blocked ] && [[ "$message" == Operator* || "$message" == "CI still running on "* ]] &&
   python3 "$here/queue_health.py" managed "$ref" 2>/dev/null; then
  exit 0
fi

# A fault the operator was already told about on another task (stages/qa.md): no second
# notice. The reason stays on the task, and the job health notice lists every blocked task.
[ "$ENSO_TO_STAGE" = blocked ] && [[ "$message" =~ ^Operator\ \(same\ as\ [A-Z0-9]+-[0-9]+\): ]] && exit 0

# Operator notices are one short line: the ticket key and what is needed.
key="$(ticket "$title")"
# A question only the operator can answer (access, credentials): never to the client.
if [ "$ENSO_TO_STAGE" = blocked ] && [[ "$message" == Operator:* ]]; then
  operator "*$key* needs you: $(gist "${message#Operator:}" 300)"
  exit 0
fi

case "$ENSO_TO_STAGE:${ENSO_BLOCK_KIND:-}:${ENSO_FROM_STAGE:-}" in
  blocked:stopped:*)
    exit 0 ;;
  blocked:decision:pm | blocked:decision:build | blocked:decision:qa)
    ticket_state="$(decision_ticket_state)"
    [ "$ticket_state" = closed ] && exit 0
    if [ -n "${WORKFLOW_QUESTION_CHANNEL:-}" ]; then
      # Never fall back to the project channel on a failed internal delivery.
      triage_mentions="$(for u in ${WORKFLOW_QUESTION_MENTIONS:-}; do printf '<@%s> ' "$u"; done)"
      printf '%sQuestion on *%s* (not sent to the client yet):\n%s\n\nAnswer here, or tell me to ask the client.\n' \
        "$triage_mentions" "$title" "$message" | send "$WORKFLOW_QUESTION_CHANNEL"
    else
      printf '%sQuick question on *%s*:\n%s\n' "$mentions" "$title" "$message" | send "$WORKFLOW_CHANNEL" "$(source_thread "$WORKFLOW_CHANNEL")"
    fi ;;
  blocked:failure:*)
    operator "*$key* stopped at ${ENSO_FROM_STAGE:-?}: $(gist "$message")" ;;
  blocked:*)
    operator "*$key* needs you at ${ENSO_FROM_STAGE:-?}: $(gist "$message")" ;;
  signoff:*)
    [ "${WORKFLOW_SIGNOFF_MODE:-material}" != off ] || exit 0
    channel="${WORKFLOW_SIGNOFF_CHANNEL:-$WORKFLOW_CHANNEL}"
    mentions="$(for u in ${WORKFLOW_SIGNOFF_MENTIONS:-$WORKFLOW_APPROVERS}; do printf '<@%s> ' "$u"; done)"
    source="$(source_thread "$channel")"
    if [ -n "${ENSO_EVENT_ID:-}" ] && python3 "$here/signoff_sent.py" "$channel" "$mentions" "$source"; then
      exit 0
    fi
    qa="$(stage_output "$ref" qa)"
    reason="$(sed -n 's/^\*\*Approval reason:\*\*[[:space:]]*//p' <<<"$qa" | head -1)"

    # Short: what was done, anything to confirm, the link, "can I ship it?". Review's other
    # sections and QA's report stay on the task; the screenshots go into the thread.
    pr="$(state "$ref" pr)"
    # Preview links from the Vercel bot's comment on the PR (one per Vercel project; an
    # API-only project has nothing to look at). The statuses only link to the dashboard.
    previews=""
    ios_run=""
    if [ "${WORKFLOW_QA_PLATFORM:-web}" = ios ]; then
      ios_run="$(stage_output "$ref" qa | grep -oE 'https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[0-9]+' \
        | grep -Fi "https://github.com/$WORKFLOW_REPO/actions/runs/" | head -1 || true)"
    elif [ "${WORKFLOW_QA_PLATFORM:-web}" = shopify ]; then
      if [ "${WORKFLOW_SHOPIFY_CLIENT_PREVIEW:-off}" = on ]; then
        previews="$(python3 -I "$here/shopify_theme.py" link "$ref" "$pr" "$(state "$ref" head)")" || previews=""
      fi
    elif [ -n "$pr" ]; then
      previews="$(gh pr view "$pr" -R "$WORKFLOW_REPO" --json comments \
      --jq '.comments[] | select(.author.login | test("vercel"; "i")) | .body' 2>/dev/null \
      | grep -oE 'https://[a-z0-9-]+\.vercel\.app' | sort -u | grep -vE '^https://[a-z0-9-]*api-git-' | head -4 || true)"
    fi
    receipt="$(stage_output "$ref" review | SIGNOFF_REASON="$reason" ENSO_HOOK_DIR="$here" python3 -c 'import os, re, sys
text, mentions, title, pr, previews, ios_run = sys.stdin.read(), *sys.argv[1:]
def field(name):
    m = re.search(r"\*\*" + name + r":?\*\*:?[ \t]*(.*?)(?=\n\s*\*\*[A-Z][^*\n]*:?\*\*|\Z)", text, re.S)
    return m.group(1).strip() if m else ""
changed = " ".join(field("Changed").split()) or " ".join(text.strip().split("\n\n")[0].split())[:200]
asks = [re.sub(r"^[-*•\d.)\s]+", "", l).strip() for l in field("To decide").splitlines()]
asks = [a for a in asks if a]
out = f"{mentions}I finished *{title}*" + (f": {changed[:1].lower() + changed[1:]}" if changed else ".")
if reason := os.environ.get("SIGNOFF_REASON"):
    out += "\n" + reason[:300]
if asks:
    out += "\n\nBefore I ship it, can you confirm:\n" + "\n".join("• " + a for a in asks)
links = [u for u in previews.split() if u]
if links and os.environ.get("WORKFLOW_QA_PLATFORM") != "shopify" and os.environ.get("WORKFLOW_CLIENT_PREVIEWS"):
    import subprocess
    sys.path.insert(0, os.environ["ENSO_HOOK_DIR"])
    from client_previews import client_links
    try:
        links = client_links(pr, links)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        print("Could not resolve the PR for client preview sharing", file=sys.stderr)
        links = []
def label(u):  # app-web-git-agent-app-1-team.vercel.app -> web
    return u.split("//", 1)[1].split("-git-", 1)[0].split("-")[-1]
if ios_run:
    ask = f"Here’s the <{ios_run}|iPhone Simulator test run>. Can I ship it?"
elif len(links) == 1:
    ask = f"Take a peek at the preview ({links[0]}) and let me know: can I ship it?"
elif links:
    ask = "Take a peek at the previews (" + ", ".join(f"{label(u)}: {u}" for u in links) + ") and let me know: can I ship it?"
elif pr:
    ask = f"Here is the pull request: {pr}. Can I ship it?"
else:
    ask = "Can I ship it?"
out += f"\n\n{ask} Reply *approve*, or tell me what to change."
print(out)' "$mentions" "$title" "$pr" "$previews" "$ios_run" \
      | post "$channel" "$source" --json 2>/dev/null)" \
      || { echo "notify.sh: signoff not sent: $ref" >&2; exit 0; }
    thread="$(python3 -c 'import json, sys; r = json.loads(sys.argv[1]); print(r.get("ts") or r.get("message_id") or "")' "$receipt" 2>/dev/null || true)"
    if [[ -n "$thread" && -n "$source" ]]; then thread="$source"; fi
    head="$(state "$ref" head)"
    caption="$(sed -n 's/^\*\*Visual evidence:\*\*[[:space:]]*//p' <<<"$qa" | head -1)"
    if [[ -n "$thread" && -n "$caption" && "$head" =~ ^[0-9a-f]{40}$ && "$ref" =~ ^[A-Z0-9]+-[0-9]+$ ]]; then
      prefix="$(printf '%s' "$ENSO_PROJECT" | tr '[:upper:]' '[:lower:]')"
      dir="/tmp/$prefix-qa/$ref"
      shot="$dir/approval-$head.png"
      if [[ -f "$shot" && "$(realpath "$shot")" == "$(realpath /tmp)/$prefix-qa/$ref/approval-$head.png" ]] && [[ "$(file -b --mime-type "$shot")" == image/png ]]; then
        SLACK_UPLOAD_COMMENT="${caption:0:240}" python3 "$here/slack-upload.py" "$channel" "$thread" "$shot" >&2 \
          || echo "notify.sh: approval image not uploaded: $ref" >&2
      fi
    fi ;;
esac
