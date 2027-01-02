#!/usr/bin/env bash
# Merge the published candidate only after the current base is included and CI passes.
# A short-route base refresh always starts a new CI check on the refreshed head.
set -euo pipefail
# shellcheck source=/dev/null
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
cd "${ENSO_TASK_DIR:?merge needs the task worktree}"

pr="$(state "$ENSO_TASK" pr)"; approved="$(state "$ENSO_TASK" head)"
[ -n "$pr" ] || result block "No pull request is recorded for $ENSO_TASK; publish has not run."
view() { gh pr view "$pr" -R "$WORKFLOW_REPO" --json "$1" --jq "$2"; }
check_base() {
  local base
  base="$(view baseRefName .baseRefName)"
  [ "$base" = "$WORKFLOW_BASE" ] || result block "$pr targets $base. Task merges must go into $WORKFLOW_BASE; check the base and review the resulting diff."
}
# gh accepts a full PR URL even when -R names another repository.
number="${pr##*/}"
[[ "$number" =~ ^[1-9][0-9]*$ && "$pr" = "https://github.com/$WORKFLOW_REPO/pull/$number" ]] \
  || result block "The recorded PR does not belong to $WORKFLOW_REPO."
[[ "$approved" =~ ^[0-9a-f]{40}$ ]] || result block "Publish has no valid head recorded for $pr."
attempted_merge=no
# The Enso home owns the extension registry. Never source code from the task.
extension_event() {
  local event="$1" merged="${2:-}" payload reply code=0
  [ -n "${ENSO_HOME:-}" ] || return 0
  if [ ! -e "$ENSO_HOME/runtime/extensions.json" ] && [ ! -L "$ENSO_HOME/runtime/extensions.json" ] &&
     [ ! -e "$ENSO_HOME/extensions" ] && [ ! -L "$ENSO_HOME/extensions" ]; then
    return 0
  fi
  [ -n "${ENSO_PROJECT:-}" ] || return 1
  payload="$(python3 -I -c '
import json, sys
print(json.dumps(dict(zip(("repo", "target", "pr", "candidate", "merged"), sys.argv[1:]))))
' "$WORKFLOW_REPO" "$WORKFLOW_BASE" "$pr" "$approved" "$merged")" || return 1
  reply="$(cd "$here" && printf '%s\n' "$payload" | "$ENSO_BIN" extension emit "$event" \
    --project "$ENSO_PROJECT" --stage merge --task "$ENSO_TASK" --data - --json 2>/dev/null)" || code=$?
  python3 -I -c '
import json, sys
try:
    value = json.load(sys.stdin)
except ValueError:
    sys.exit(1)
if isinstance(value, dict):
    if sys.argv[1] == "0" and value.get("ok") is True and value.get("event") == sys.argv[2]:
        sys.exit(0)
    error = value.get("error")
    if isinstance(error, str) and error.isprintable():
        print(error[:400])
sys.exit(1)
' "$code" "$event" <<<"$reply"
}

confirm_merge() {
  local merged landed_head proof branch rc=0
  check_base
  merged="$(view mergeCommit .mergeCommit.oid)"
  [[ "$merged" =~ ^[0-9a-f]{40}$ ]] || result block "GitHub has not reported the merge commit for $pr."
  landed_head="$(view headRefOid .headRefOid)"
  if [ "$landed_head" != "$approved" ]; then
    # Preserve a deliberate operator receipt. Otherwise prove the integration.
    if ! "$ENSO_BIN" task show "$ENSO_TASK" --workspace "$ENSO_WORKSPACE" --json | python3 -I -c '
import json, sys
data = json.load(sys.stdin)
wanted = {"kind":"commit", "value":sys.argv[1]}
operator = any(e["kind"]=="ref" and e.get("payload")==wanted and
               e["actor"].startswith("user:") and not e.get("run_id")
               for e in data.get("events", []))
sys.exit(0 if operator and wanted in data["refs"] else 1)
' "$merged"; then
      branch="$(state "$ENSO_TASK" branch)"
      [ -n "$branch" ] && [ "$branch" != "$WORKFLOW_BASE" ] &&
        [ "$(view headRefName,isCrossRepository 'select(.isCrossRepository == false) | .headRefName')" = "$branch" ] \
        || result block "Cannot establish the original source branch of $pr."
      brief="$(stage_output "$ENSO_TASK" pm)" || result block "Missing instructions for $pr."
      [ -n "$brief" ] && ! grep -Eqi 'do[[:space:]]+not[[:space:]]+merge|on hold' <<<"$brief" \
        || result block "Check the original merge instructions for $pr."
      proof="$(python3 -I "$here/reconcile_merge.py" "$approved" "$landed_head" "$merged" "$pr")" || rc=$?
      if [ "$rc" = 2 ]; then
        result block "Integration pending: $proof for $pr at $merged."
      fi
      [ "$rc" = 0 ] || result block "$pr landed at $merged. $proof"
      case "${WORKFLOW_MERGE_RECOVERY:-on}" in
        on) ;;
        report) result block "Report only: $proof for $pr at $merged. No closure recorded." ;;
        *) result block "Unknown WORKFLOW_MERGE_RECOVERY mode." ;;
      esac
      check_base
      [ "$(view mergeCommit .mergeCommit.oid)" = "$merged" ] &&
        [ "$(view headRefOid .headRefOid)" = "$landed_head" ] &&
        [ "$(state "$ENSO_TASK" head)" = "$approved" ] &&
        [ "$(state "$ENSO_TASK" pr)" = "$pr" ] \
        || result block "Integration changed during verification of $pr."
      original="$approved"
      approved="$landed_head"
      if ! refusal="$(extension_event before-merge)"; then
        result block "Extension held integration of $pr. $refusal"
      fi
      approved="$original"
    fi
  fi
  "$ENSO_BIN" task ref "$ENSO_TASK" commit "$merged" --workspace "$ENSO_WORKSPACE" >/dev/null
  if [ "${WORKFLOW_PREVIEW_DB:-off}" = isolated ]; then
    python3 -I "$here/preview_db.py" cleanup "$(state "$ENSO_TASK" branch)" >&2 || echo "preview cleanup deferred" >&2
    rm -f "$here/state/$ENSO_TASK.qa.json"
  fi
  if [ "${WORKFLOW_QA_PLATFORM:-web}" = shopify ]; then
    python3 -I "$here/shopify_theme.py" cleanup "$ENSO_TASK" "$pr" >&2 || echo "Shopify cleanup deferred" >&2
  fi
  if [ "${attempted_merge:-}" = yes ] && [ "$landed_head" = "$approved" ]; then
    extension_event after-merge "$merged" >/dev/null || echo 'Could not notify after-merge observers.' >&2
  fi
  result advance "Verified $pr merged into $WORKFLOW_BASE as ${merged:0:8}." "Merged $pr
Merge commit: $merged
Merged head: $landed_head
${proof:-}"
}
check_base
pr_state="$(view state .state)"
if [ "$pr_state" = MERGED ]; then
  confirm_merge
fi
[ "$pr_state" = OPEN ] || result block "$pr is not open ($pr_state)."

if [ "${WORKFLOW_QA_PLATFORM:-web}" = shopify ]; then
  export WORKFLOW_MERGE_REFRESH=off
  [ "${WORKFLOW_SHOPIFY_GITHUB:-off}" = on ] || result block "Confirm the Shopify GitHub integration before merging."
  python3 -I "$here/shopify_theme.py" link "$ENSO_TASK" "$pr" "$approved" >&2 \
    || result block "Verify the Shopify preview for the approved head before merging."
fi
candidate="$(git rev-parse HEAD)"
[ "$candidate" = "$approved" ] \
  || result block "The worktree is at ${candidate:0:8} but ${approved:0:8} was published; publish again before merging."
# Work that must never merge (a preview or workshop branch): the PM brief says "Do not
# merge". The approval stands; a person decides what happens to the pull request.
# An order constraint also needs evidence that its condition was satisfied.
brief="$(stage_output "$ENSO_TASK" pm)" || result block "Cannot verify the PM instructions for $pr."
if grep -Eqi 'do[[:space:]]+not[[:space:]]+merge' <<<"$brief"; then
  result block "Operator: $pr is approved, but its brief says it must not merge, so I left it open. Merge or close it yourself, then finish the task (enso task drop, or resume it to merge after all)."
fi
# GitHub can report the PR's earlier base SHA after another PR lands. Resolve
# the branch itself. Only cache ancestry for immutable pairs of commit IDs.
# An exact-head approval or iOS report cannot be carried over to another commit.
# Only the short path can integrate a clean, mechanically produced base update.
refreshes=0
limit="${WORKFLOW_MERGE_REFRESHES:-4}"
[[ "$limit" =~ ^[1-9]$ ]] || result block "Set WORKFLOW_MERGE_REFRESHES to a number from 1 to 9."
case "${WORKFLOW_MERGE_REFRESH:-on}" in on|off) ;; *) result block "Invalid merge refresh mode." ;; esac

refresh_branch() {
  local tip="$1" branch new tree route rc wait
  route="$("$ENSO_BIN" task show "$ENSO_TASK" --workspace "$ENSO_WORKSPACE" --json |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["contract"]["route"])')" \
    || result block "Cannot verify the approval route for $pr."
  if [ "${WORKFLOW_MERGE_REFRESH:-on}" = off ] || [ "$route" != short ] ||
      [ -n "${ENSO_IOS_MERGE:-}" ] || [ "${WORKFLOW_QA_PLATFORM:-web}" = ios ]; then
    result return "$pr is behind $WORKFLOW_BASE. Refresh the branch in Build and get fresh checks and review for the new commit."
  fi
  (( refreshes < limit )) || result block "$WORKFLOW_BASE moved again after $limit refreshes. Resume $pr to retry."
  branch="$(state "$ENSO_TASK" branch)"
  git check-ref-format "refs/heads/$branch" && [ "$branch" != "$WORKFLOW_BASE" ] &&
    [ "$(view headRefName,isCrossRepository 'select(.isCrossRepository == false) | .headRefName')" = "$branch" ] \
    || result block "Cannot verify the published branch for $pr."
  [ "$(git rev-parse HEAD)" = "$approved" ] && [ -z "$(git status --porcelain)" ] \
    || result block "Expected a clean worktree at ${approved:0:8} for $pr."
  git fetch -q --no-tags origin "refs/heads/$WORKFLOW_BASE" >&2 \
    || result block "Cannot fetch $WORKFLOW_BASE."
  [ "$(git rev-parse FETCH_HEAD)" = "$tip" ] || result block "Base changed during fetch. Resume $pr to retry."

  # Compute the merge without touching the index or using a local conflict resolution.
  if tree="$(git merge-tree --write-tree "$approved" "$tip")"; then
    new="$(git commit-tree "$tree" -p "$approved" -p "$tip" -m "Merge $WORKFLOW_BASE into $branch")" \
      || result block "Cannot create a base refresh for $pr."
  else
    rc=$?
    [ "$rc" = 1 ] || result block "Could not compute a clean merge for $pr. Check Git and the checkout."
    result return "$pr conflicts with $WORKFLOW_BASE at ${tip:0:8}. Resolve conflicts in Build and repeat review."
  fi
  git merge --ff-only --quiet "$new" >&2 || result block "Could not update the task checkout."
  if [ "${WORKFLOW_PREVIEW_DB:-off}" = isolated ] &&
     ! python3 -I "$here/preview_db.py" before-push "$branch" "$new" >&2; then
    git reset --keep "$approved" >&2 || true
    result block "Preview preparation failed for $pr. Check the sandbox database."
  fi
  if ! git push -q --force-with-lease="refs/heads/$branch:$approved" origin "$new:refs/heads/$branch" >&2; then
    git reset --keep "$approved" >&2 || true
    result block "Refresh push failed. Check the remote head of $pr before resuming."
  fi
  for wait in {1..12}; do
    [ "$(view headRefOid .headRefOid)" = "$new" ] && break
    [ "$wait" != 12 ] || result block "Cannot confirm the refreshed commit of $pr."
    sleep 5
  done
  # Preserve the reviewed commit separately. A resumed run must use the new head.
  python3 -I - "$here/state/$ENSO_TASK.json" "$approved" "$new" "$pr" "$branch" <<'PYTHON' \
    || result block "Could not record refreshed publication for $pr."
import json, os, pathlib, sys, tempfile
path = pathlib.Path(sys.argv[1])
old, new, pr, branch = sys.argv[2:]
state = json.loads(path.read_bytes())
if (state["head"], state["pr"], state["branch"]) != (old, pr, branch):
    raise SystemExit("Publication changed during refresh")
state.setdefault("reviewed_head", old)
state["head"] = new
with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
    json.dump(state, out)
os.replace(out.name, path)
PYTHON
  approved="$new"
  verified_tip=""
  ci_noted=""
  refreshes=$((refreshes + 1))
  "$ENSO_BIN" task note "$ENSO_TASK" "Integrated $WORKFLOW_BASE at ${tip:0:8} into $pr. Waiting for CI on ${new:0:8}." \
    --workspace "$ENSO_WORKSPACE" >/dev/null || true
}

# If provisioning was interrupted, re-verify the isolated preview before retrying CI.
ensure_preview() {
  [ "${WORKFLOW_PREVIEW_DB:-off}" = isolated ] || return 0
  if [ "$(state "$ENSO_TASK.qa" ready_head)" != "$approved" ]; then
    python3 -I "$here/preview_db.py" after-push "$(state "$ENSO_TASK" branch)" "$approved" >&2 \
      || result block "Waiting for the isolated preview on ${approved:0:8}. Check the deployment."
  fi
}

verified_tip=""
check_candidate() {
  local tip ancestor remote_head current
  check_base
  current="$(view state .state)"
  if [ "$current" = MERGED ]; then confirm_merge; fi
  [ "$current" = OPEN ] || result block "$pr is not open ($current)."
  remote_head="$(view headRefOid .headRefOid)"
  [ "$remote_head" = "$approved" ] \
    || result block "$pr changed after review of ${approved:0:8}. Verify the new head and repeat review."
  tip="$(gh api "repos/$WORKFLOW_REPO/git/ref/heads/$WORKFLOW_BASE" --jq .object.sha)" \
    || result block "Cannot read the current $WORKFLOW_BASE tip for $pr."
  [[ "$tip" =~ ^[0-9a-f]{40}$ ]] || result block "Invalid $WORKFLOW_BASE tip for $pr."
  if [ "$tip" != "$verified_tip" ]; then
    ancestor="$(gh api "repos/$WORKFLOW_REPO/compare/$tip...$approved?per_page=1" --jq .merge_base_commit.sha)" \
      || result block "Cannot verify $pr against $WORKFLOW_BASE at ${tip:0:8}."
    [[ "$ancestor" =~ ^[0-9a-f]{40}$ ]] || result block "Missing merge base for $pr."
    if [ "$ancestor" != "$tip" ]; then
      [ "$ancestor" != "$approved" ] || result block "$WORKFLOW_BASE already contains ${approved:0:8}. Check the integration of $pr."
      refresh_branch "$tip"
      return 0
    fi
    verified_tip="$tip"
  fi
}

wait_for_ci() {
local deadline=$(( SECONDS + WORKFLOW_CI_WAIT ))
while :; do
  ci="$(gh api --paginate "repos/$WORKFLOW_REPO/commits/$approved/check-runs?per_page=100" --jq '
    [.check_runs[] | {name, status, conclusion}]' )"
  statuses="$(gh api --paginate "repos/$WORKFLOW_REPO/commits/$approved/status?per_page=100" --jq '[.statuses[] | {context, state}]')"
  verdict="$(python3 - 3<<<"$ci" 4<<<"$statuses" <<'PY'
import json, os
def pages(fd):
    return [item for page in os.fdopen(fd) for item in json.loads(page)]
runs, statuses = pages(3), pages(4)
failed = [r["name"] for r in runs if r["status"] == "completed" and r["conclusion"] not in ("success", "neutral", "skipped")]
failed += [s["context"] for s in statuses if s["state"] in ("failure", "error")]
pending = [r["name"] for r in runs if r["status"] != "completed"] + [s["context"] for s in statuses if s["state"] == "pending"]
if failed:
    print("failed " + ", ".join(sorted(set(failed))))
elif pending or not any(r["conclusion"] == "success" for r in runs):
    print("pending " + (", ".join(sorted(set(pending))) or "no successful check runs yet"))
else:
    print("passed")
PY
)"
  case "$verdict" in
    passed)
      [ -z "${ci_noted:-}" ] || "$ENSO_BIN" task note "$ENSO_TASK" "CI passed on ${approved:0:8}; merging." \
        --workspace "$ENSO_WORKSPACE" >/dev/null 2>&1 || true
      break ;;
    failed*)
      # Name the first failing job, command and error, and park the task instead when its
      # only failure is one other pull requests share and one task is repairing (ci_shared.py).
      if [ -f "$here/ci_shared.py" ] && shared="$(python3 "$here/ci_shared.py" verdict "$ENSO_TASK" "$approved" 2>/dev/null)" \
          && outcome="$(python3 -c 'import json, sys; d = json.loads(sys.argv[1]); print(d["outcome"]); print(d["message"])' "$shared" 2>/dev/null)"; then
        result "${outcome%%$'\n'*}" "${outcome#*$'\n'} See $pr."
      fi
      result return "CI failed on ${approved:0:8}: ${verdict#failed }. Fix it in Build; see $pr." ;;
    pending*) (( SECONDS < deadline )) || result block "CI still running on ${approved:0:8} after $(( WORKFLOW_CI_WAIT / 60 )) minutes (${verdict#pending }). Resume the task to wait again."
              # Say so on the timeline once: otherwise the task only reads as "in merge".
              if [ -z "${ci_noted:-}" ]; then
                ci_noted=1
                "$ENSO_BIN" task note "$ENSO_TASK" "Waiting for CI on ${approved:0:8}: ${verdict#pending }. See $pr." \
                  --workspace "$ENSO_WORKSPACE" >/dev/null 2>&1 || true
              fi
              sleep 30 ;;
  esac
done
}

check_conflicts() {
  local mergeable attempt
  for attempt in 1 2 3 4 5; do
    mergeable="$(view mergeable .mergeable)"
    case "$mergeable" in
      CONFLICTING) result return "$pr conflicts with $WORKFLOW_BASE. Resolve the conflicts in Build and submit the updated head for review." ;;
      MERGEABLE) return 0 ;;
      *) [ "$attempt" = 5 ] || sleep 2 ;;
    esac
  done
  result block "GitHub could not establish mergeability for $pr. Retry after GitHub recalculates it."
}
while :; do
  check_candidate
  ensure_preview
  checked="$approved"
  wait_for_ci
  check_candidate
  [ "$checked" = "$approved" ] || continue
  check_conflicts
  if ! refusal="$(extension_event before-merge)"; then
    result block "Before merging $pr, Enso held the task. ${refusal:-Check the extension registry and receiver version.}"
  fi
  gh pr ready "$pr" -R "$WORKFLOW_REPO" >/dev/null 2>&1 || true
  check_candidate
  [ "$checked" = "$approved" ] || continue
  attempted_merge=yes
  gh pr merge "$pr" -R "$WORKFLOW_REPO" --merge --match-head-commit "$approved" >/dev/null 2>&1 || true
  # The request may have succeeded even if the client lost the response.
  check_candidate
  [ "$checked" = "$approved" ] || continue
  check_conflicts
  result block "GitHub has not confirmed the merge of $pr at ${approved:0:8}. Check its state before resuming."
done
