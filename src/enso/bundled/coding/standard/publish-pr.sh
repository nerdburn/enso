#!/usr/bin/env bash
# Stage command (publish): push the reviewed candidate and open, or update, its pull
# request against WORKFLOW_BASE. Prints the stage result as JSON; logs go to stderr.
set -euo pipefail
# shellcheck source=/dev/null
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
cd "${ENSO_TASK_DIR:?publish needs the task worktree}"

[ -z "$(git status --porcelain)" ] || result block "The worktree has uncommitted changes; Build must commit everything."
[ -n "$(git branch --show-current)" ] || result block "The worktree is not on a branch."
head="$(git rev-parse HEAD)"
git fetch -q origin "$WORKFLOW_BASE" >&2 || true
[ "$(git rev-list --count "origin/$WORKFLOW_BASE..HEAD" 2>/dev/null || echo 1)" != 0 ] \
  || result block "The candidate has no commits on top of $WORKFLOW_BASE."

# The task JSON goes through stdin: it holds every brief and handoff, too long for argv.
task_json="$(mktemp)"; trap 'rm -f "$task_json"' EXIT
"$ENSO_BIN" task show "$ENSO_TASK" --workspace "$ENSO_WORKSPACE" --json > "$task_json"
title="$(python3 -c 'import json, sys; print(json.load(sys.stdin)["title"])' < "$task_json")"
key="$(python3 -c 'import json, sys
refs = json.load(sys.stdin).get("refs") or []
print(next((r["value"] for r in refs if r.get("kind") == "lore"), ""))' < "$task_json")"

# People know the work by its Lore key, so the PR branch is named after it
# (agent/app-123); the enso ref only names the local worktree branch.
agent_slug="$(printf '%s' "$WORKFLOW_AGENT" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9' '-' | sed 's/^-*//; s/-*$//')"
branch="${agent_slug:-agent}/$(printf '%s' "${key:-$ENSO_TASK}" | tr '[:upper:]' '[:lower:]')"

# A push also updates any open PR from this branch. Check its target first.
open_prs="$(gh pr list -R "$WORKFLOW_REPO" --head "$branch" --state open --limit 100 \
  --json url,baseRefName,isCrossRepository --jq '.[] | select(.isCrossRepository == false) | [.baseRefName, .url] | @tsv')"
pr=""
while IFS=$'\t' read -r base url; do
  [ -n "$url" ] || continue
  [ "$base" = "$WORKFLOW_BASE" ] || result block "$url targets $base. Task PRs must target $WORKFLOW_BASE; check the base before publishing."
  pr="$url"
done <<< "$open_prs"

case "${WORKFLOW_PREVIEW_DB:-off}" in
  isolated)
    python3 -I "$here/preview_db.py" before-push "$branch" "$head" >&2 \
      || result block "Could not prepare the isolated preview database. Check the preview manager and setup recipe." ;;
  off|shared) ;;
  *) result block "Unrecognized preview database policy." ;;
esac

# --force-with-lease: a revised candidate replaces our own earlier push, but never a commit
# someone else pushed to the branch since.
git push --force-with-lease -u origin "HEAD:refs/heads/$branch" >&2 \
  || result block "Could not push $branch (someone else may have pushed to it); a person should look."

if [ -z "$pr" ]; then
  # The brief's "## For the PR" section (follow-ups for other people), if PM wrote one.
  notes="$(stage_output "$ENSO_TASK" pm | python3 -c 'import re, sys
m = re.search(r"^##+ *For the PR *\n(.*?)(?=^##+ |\Z)", sys.stdin.read(), re.M | re.S | re.I)
print(m.group(1).strip() if m else "")')"
  body="$(printf '%s\n\n%s---\n%s\nOpened by %s from task %s. Merge requires review, QA and passing checks.\n' \
    "$(stage_output "$ENSO_TASK" review)" "${notes:+$notes

}" "${key:+Lore: $key.}" "$WORKFLOW_AGENT" "$ENSO_TASK")"
  pr="$(gh pr create -R "$WORKFLOW_REPO" --base "$WORKFLOW_BASE" --head "$branch" --title "$title" --body "$body")"
fi
"$ENSO_BIN" task ref "$ENSO_TASK" url "$pr" --workspace "$ENSO_WORKSPACE" >/dev/null 2>&1 || true

preview_note=""
if [ "${WORKFLOW_PREVIEW_DB:-off}" = isolated ]; then
  python3 -I "$here/preview_db.py" after-push "$branch" "$head" >&2 \
    || result block "The isolated preview is not ready on the published commit. Check the deployment before QA."
  preview_note=$'\n'"Use the private preview details in ~/enso-preview.json in the QA sandbox or $here/state/$ENSO_TASK.qa.json on the VM. Never print or share credentials."
fi

mkdir -p "$here/state"
python3 -c 'import json, sys; json.dump({"pr": sys.argv[1], "head": sys.argv[2], "branch": sys.argv[3]}, open(sys.argv[4], "w"))' \
  "$pr" "$head" "$branch" "$here/state/$ENSO_TASK.json"
if [ "${WORKFLOW_QA_PLATFORM:-web}" = shopify ]; then
  if ! preview_note="$(python3 -I "$here/shopify_theme.py" publish "$ENSO_TASK" "$pr" "$head" "$branch")"; then
    result block "Shopify preview blocked. $preview_note"
  fi
  preview_note=$'\n'"$preview_note"
fi
result advance "Pushed ${head:0:8} to $branch: $pr" "Pull request: $pr
Branch: $branch
Head: ${head}${preview_note}"
