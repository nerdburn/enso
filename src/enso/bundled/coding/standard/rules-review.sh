#!/usr/bin/env bash
# rules-review.sh REF: decide a task blocked on "Changed tests or check files need approval".
# Called by dispatch (lore-bridge.sh) for each such task.
#
# Claude, with no tools, reads the edits to the protected files introduced by the task
# relative to its configured target branch, plus the brief, and answers approve or escalate:
#   approve   the edits only add or tighten tests, or update them for behaviour the brief
#             asks to change, and check-file edits are routine (a script, a dependency);
#             recorded with `enso workflow approve-rules`, reason in the message.
#   escalate  anything that could hide a regression: assertions removed or loosened, tests
#             skipped, thresholds or CI/lint settings relaxed. The operator gets the files
#             and the reviewer's reason, and approves by hand.
# Each version of the edits is judged once (state/REF.rules), so a tick never repeats it.
set -euo pipefail
# shellcheck source=/dev/null
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
ref="${1:?usage: rules-review.sh REF}"
E() { env -u ENSO_RUN_ID "$ENSO_BIN" "$@" --workspace "$ENSO_WORKSPACE"; }

show="$(mktemp)"; out_file="$(mktemp)"; trap 'rm -f "$show" "$out_file" "$out_file.prompt"' EXIT
E task show "$ref" --json > "$show"
field() { python3 -c 'import json, sys
d = json.load(open(sys.argv[1])); h = d.get("handoff") or {}
print({"msg": str(h.get("message", "")), "title": d.get("title", "")}[sys.argv[2]])' "$show" "$1"; }
msg="$(field msg)"; title="$(field title)"
# RULES_REVIEW_DRY=1 RULES_REVIEW_MSG="Changed tests…: a, b. Review them…" prints the verdict only.
[ -n "${RULES_REVIEW_MSG:-}" ] && msg="$RULES_REVIEW_MSG"
[[ "$msg" == "Changed tests or check files need approval:"* ]] || exit 0

files="${msg#Changed tests or check files need approval: }"; files="${files%. Review them, then run enso workflow approve-rules "$ref".}"
# The worktree and its trusted start, read-only from enso's database.
IFS=$'\t' read -r wt start <<<"$(python3 - "${ENSO_HOME:-$HOME/.enso}/enso.db" "$ref" <<'PY'
import sqlite3, sys
con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
row = con.execute("SELECT path, start_revision FROM _enso_worktrees WHERE ref=?", (sys.argv[2],)).fetchone()
print(*(row or ("", "")), sep="\t")
PY
)"
[ -d "$wt" ] || { echo "rules-review: no worktree for $ref" >&2; exit 0; }
[ -n "$start" ] || exit 0
head="$(git -C "$wt" rev-parse HEAD)"
# Only subtract history shared with the configured remote target. A newer target
# tip may contain changes the task never integrated. Keep the trusted start if
# the remote ref is absent, the merge base is ambiguous, or history diverged.
baseline="$start"
if shared="$(git -C "$wt" merge-base --all "$head" "refs/remotes/origin/${WORKFLOW_BASE:?}" 2>/dev/null)" \
    && [[ "$shared" != *$'\n'* ]] && git -C "$wt" merge-base --is-ancestor "$start" "$shared"; then
  baseline="$shared"
fi
mark="$here/state/$ref.rules"; key="target-diff-v2 ${WORKFLOW_SETTINGS_REVIEW:-review} $baseline $head $(printf '%s' "$files" | cksum | cut -d' ' -f1)"
[ -z "${RULES_REVIEW_DRY:-}" ] && [ "$(cat "$mark" 2>/dev/null)" = "$key" ] && exit 0

IFS=',' read -r -a list <<<"$files"
paths=(); for f in "${list[@]}"; do f="${f# }"; [ -n "$f" ] && paths+=("$f"); done
review_model() {
  brief="$(stage_output "$ref" pm 2>/dev/null | head -c 6000 || true)"
  handoff="$(stage_output "$ref" build 2>/dev/null | head -c 2000 || true)"
  # Other changed files the handoff names (a compatibility case list, a fixture): the gate
  # does not list them, but they can be where a check moved to.
  mentioned=()
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    case " ${paths[*]} " in *" $f "*) continue ;; esac
    base="$(basename "$f")"
    if [[ "$handoff" == *"$f"* || "$handoff" == *"${base%.*}"* ]]; then mentioned+=("$f"); fi
  done < <(git -C "$wt" diff --name-only "$baseline" "$head")
  related=""
  [ "${#mentioned[@]}" -gt 0 ] && related="$(git --literal-pathspecs -C "$wt" diff "$baseline" "$head" -- "${mentioned[@]}" | head -c 25000 || true)"

  schema='{"type":"object","properties":{"verdict":{"type":"string","enum":["approve","escalate"]},"reason":{"type":"string"}},"required":["verdict","reason"]}'
  prompt="You review edits an AI coding agent made to existing tests and check files, before a
person would have to. The diff is relative to the target history the task incorporated.
Lines of unchanged context may come from other tasks. Approve only if every edit keeps or strengthens what the tests check:
new tests or cases, extra assertions, imports, fixtures, a count that grew because the
change adds items, or a test rewritten because the brief changes that behaviour on purpose
(the new test must check the new behaviour at least as strictly). For package.json and
similar files, approve routine additions (a script, a dependency, a version bump the change
needs). Escalate if anything removes or loosens an assertion without the brief requiring it,
skips or deletes a test, relaxes a threshold, timeout, lint or type setting, or changes CI,
or if you are unsure. Reason: one or two plain sentences naming what changed.

## Task
$title

## Brief (excerpt)
$brief

## Build's handoff
$handoff

## Diff of the protected files
$diff

## Other changed files the handoff mentions (not gated; context)
${related:-none}"

  printf '%s' "$prompt" > "$out_file.prompt"
  out="$(cd /tmp && timeout 600 "$(cat "$HOME/.config/enso-agent/claude-path" 2>/dev/null || echo claude)" -p --model opus --tools "" --strict-mcp-config \
    --no-session-persistence --output-format json --json-schema "$schema" < "$out_file.prompt" 2>/dev/null)" \
    || { echo "rules-review: reviewer did not answer for $ref" >&2; exit 0; }
  printf '%s' "$out" > "$out_file"
  verdict_of() { python3 -c 'import json, sys
r = json.load(open(sys.argv[1])); s = r.get("structured_output")
if not isinstance(s, dict):
    try: s = json.loads(r.get("result", ""))
    except Exception: s = {}
v = s.get("verdict") if s.get("verdict") in ("approve", "escalate") else "escalate"
print(v if sys.argv[2] == "verdict" else " ".join(str(s.get("reason") or "no reason given").split()))' "$out_file" "$1"; }
  verdict="$(verdict_of verdict)"; reason="$(verdict_of reason)"
}

# Check the displayed path list against Git before treating an empty diff as
# inherited. A truncated handoff or a filename containing a comma is ambiguous.
if ! python3 - "$wt" "$start" "$head" "$files" <<'PYFILES'
import os, subprocess, sys
wt, start, head, text = sys.argv[1:]
raw = subprocess.check_output(["git", "-C", wt, "diff", "--no-renames", "--name-only",
                               "-z", start, head, "--"])
changed = {os.fsdecode(path) for path in raw.split(b"\0") if path}
paths = text.split(", ")
sys.exit(0 if paths and all(p in changed for p in paths)
         and not any(("," in p or "\n" in p) and p in text for p in changed) else 1)
PYFILES
then
  verdict=escalate; reason="Could not verify the protected file list against the task history."
else
  git --literal-pathspecs -C "$wt" diff --no-ext-diff --no-textconv --no-renames --binary \
    "$baseline" "$head" -- "${paths[@]}" > "$out_file"
  if [ ! -s "$out_file" ]; then
    verdict=approve; reason="All flagged files match the target revision incorporated by the task."
  elif [ "$(wc -c < "$out_file")" -gt 60000 ]; then
    verdict=escalate; reason="The protected file diff exceeds the reviewer's 60000-byte limit."
  else
    diff="$(cat "$out_file")"
    review_model
    # Opt-in standing authorization only covers recognized configuration files.
    # A mixed change, an ambiguous list or CI paths still need normal review.
    if [ "$verdict" = escalate ] && [ "${WORKFLOW_SETTINGS_REVIEW:-review}" = auto ]; then
      settings=yes
      for file in "${paths[@]}"; do
        case "/$file" in */.github/*) settings=no ;; esac
        case "${file##*/}" in
          package.json|package-lock.json|pnpm-lock.yaml|yarn.lock|tsconfig.json|tsconfig.*.json|.prettierrc|.eslintrc) ;;
          *) [[ "${file##*/}" =~ ^(vite|vitest|jest|eslint|prettier)\.config\.(ts|js|mjs|cjs|mts|cts)$ ]] || settings=no ;;
        esac
      done
      if [ "$settings" = yes ]; then
        verdict=approve
        reason="Settings-only approval by project policy. Reviewer noted: $reason"
      fi
    fi
  fi
fi

if [ -n "${RULES_REVIEW_DRY:-}" ]; then echo "$verdict: $reason"; exit 0; fi
# A review can outlive the blocked handoff or a newer worker commit.
[ "$(git -C "$wt" rev-parse HEAD)" = "$head" ] || exit 0
E task show "$ref" --json > "$show"
[ "$(field msg)" = "$msg" ] || exit 0
if [ "$verdict" = approve ]; then
  approval_rc=0
  res="$(E workflow approve-rules "$ref" --message "Protected check review: $reason" 2>&1)" || approval_rc=$?
  case "$res" in
    *"still active"*|*"in use"*) echo "rules-review: $ref run still active; next tick" >&2; exit 0 ;;
  esac
  if [[ "$res" == *"budget exhausted"* ]]; then
    # Approval gates count as attempts; a task revised after review can run out of them.
    E workflow retry "$ref" --message "Test edits approved by the reviewer; the attempts went to approval gates." >/dev/null 2>&1 || true
    E task resume "$ref" --message "Resumed automatically: the edited tests were approved; hand off again." >/dev/null 2>&1 || true
  elif [ "$approval_rc" -ne 0 ]; then
    echo "rules-review: approval did not complete for $ref; retry next tick" >&2
    exit 0
  fi
  echo "$key" > "$mark"; echo "$ref: test edits approved ($reason)" >&2
elif python3 "$here/ci_shared.py" linked "$ref" 2>/dev/null; then
  # Its pull request fails CI the way others do and one task is repairing that: its own
  # copy of the fix is not worth an approval request. It is judged again after the repair,
  # when only the edits it still contributes are left.
  echo "$ref: test edits held for the shared CI repair" >&2
else
  operator "*$(ticket "$title")* needs you: protected check configuration to review. $(gist "$reason" 300) If fine: \`enso workflow approve-rules $ref --message ok\`" || exit 0
  echo "$key" > "$mark"; echo "$ref: test edits escalated ($reason)" >&2
fi
