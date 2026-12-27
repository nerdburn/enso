# Work a task

A `[Task …]` block owns the run's scope, working directory, and available moves. On recovery,
inspect its timeline and existing work before continuing.

- `advance --output-file PATH` submits the stage deliverable; text files or `.json` results
  preserve the request it consumed. `return` uses the declared earlier destination.
- `--route NAME` selects a declared choice at intake or a decision stage. Read available
  choices and accepted input revisions from the Task block or `task show --json`.
- `block` records what must change before progress; `--after REF` identifies a dependency.

Advance/return submit a handoff; Enso moves the stage only after execution and checks pass.
State what changed, attach evidence, say what the next stage should verify, then end the
turn. If a check requests repair, fix the failure and resubmit. Inside a stage run, never
drop a task, use `--force`, release it for another attempt, or move another task; block
with the reason instead.

Use the Task block's worktree and target. Never edit, commit, or switch branches in the
main checkout. Commit task changes and leave tracked files clean before advancing; let
configured integration land them. Do not force-delete retained worktrees or branches.

## Evidence and board changes

Inspect with `enso task list` and `enso task show REF`; use `enso workflow show REF --json`
for acceptance/check history. Attach commits, paths, and URLs with `enso task ref REF KIND
VALUE` or `advance --ref KIND:VALUE`. Use `enso task note REF TEXT --attention` when a person
needs to look; omit `--attention` for ordinary context.

Record out-of-scope work separately with `enso task add TITLE --project KEY --from REF`;
use `--backlog` unless ready and `--after REF` for a dependency. `add --ref KIND:VALUE`
attaches evidence at creation; `--unique-ref KIND:VALUE` creates nothing when an unfinished
task already carries that ref and names it, so use that task instead. Outside stage runs, tasks
can be edited, resumed, or dropped. A live claim cannot be forced: wait for or stop its run.

## Stop a running task

When a person asks to stop, halt, or pause work a run is doing now (`task show` reports a
claim), use `enso task stop REF --message "<why, in their words>"`. It ends only that run;
never stop the service for one task. The task ends `blocked` with that reason, and stays
there until `enso task resume REF`. Report the line it prints: `stopped`, still stopping, or
that the run ended by itself first. If it says no run holds the task, use `block` or `drop`
as the person intends. It is refused inside a stage run: block your own task instead.

## Act on a person's answer

When a person answers a task notice, find its task reference, act, and reply in a line:

- Answers a blocked task's question: `enso task resume REF --message "<the answer>"`.
- Approves protected changes: read the diff in the worktree first, then `enso workflow
  approve-rules REF --message "<why it is sound>"`. A task blocked on it continues by itself.
- QA passed: approve any protected changes first, then `enso task advance REF --message "QA passed" --approve DIGEST`, using the current input digest from `task show`.
- QA found a problem: `enso task return REF --message "<what is wrong>"`.
- Starts a parked task: `enso task advance REF --message "<the decision>"`.
- Drops it: `enso task drop REF --message "<why>"`; if a run holds it, `enso task stop` first.

A `stopped` block is a person's own stop: resume it only when they ask. For a `failure` block, read `enso task show REF` and `enso workflow show REF --json`, fix the
cause, then resume; `enso workflow retry REF --message` restores an exhausted budget.

Do not rewrite a request to publish a plan or draft. Submit an output revision instead.
Correcting an input makes dependent evidence stale. An operator can use `workflow reroute`
to revisit the first missing or stale stage; resume only returns to the interrupted stage.
Legacy tasks are preserved and inactive. Never treat their old stages as newly accepted;
explicit `workflow adopt` restarts them on the selected current path with history intact.
