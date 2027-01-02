# Changelog

All notable changes to Enso are documented here, following
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.12.0] - 2027-01-01

### Added

- Create Shopify theme projects on the shared coding workflow, preview
  reviewed commits on unpublished themes, check store readiness and
  prepare an optional Theme Check starter pull request.

- Review blocked coding tasks independently of intake, verify merged dependencies
  and timed-out CI, retry missing handoffs and group persistent operator notices.
  Generated maintenance jobs now use the name required for queue recovery.

- Create a standalone or fleet agent with `enso create`, preview private definitions
  and resume interrupted setup by name.

- Recover interrupted coding workers and verify external merges against Git and CI.

- Build the standard coding workflow from Enso with `enso fleet prepare-coding`.
  Short-route merges can incorporate a clean base update and rerun CI.
  Native evidence and human signoff remain bound to the reviewed commit.

## [0.11.0] - 2026-12-30

### Added

- Opt dedicated mobile projects into `ios_qa` to defer pending Mac runs,
  check native evidence at QA, require human approval and recheck regression
  before merge. Check a base branch with `enso fleet ios-readiness`.
- Inspect targeted simulator evidence for a published PR head with
  `enso workflow ios-evidence`. Use `enso workflow ios-preflight` to find missing
  workflow files, configuration and runs before starting QA. It flags PR
  runs that may have tested a merge commit.
- Build a private workflow release directly from selected local scripts with
  `enso fleet package`, even when the source directory is outside Git.

## [0.10.1] - 2026-12-29

### Fixed

- Coding dispatch and maintenance now check capacity when writing a task, so
  simultaneous jobs cannot both take the last active slot.

## [0.10.0] - 2026-12-28

### Added

- Inspect project capacity and verify blocked prerequisites with `enso workflow queue`.
  Operators can prepare a private workflow using the bundled queue adapter and
  export a sandbox CLI that validates route choices before recording a handoff.
- Fleet operators can pin versioned project scripts, inspect drift, preview and apply
  an upgrade, and restore the previous workflow per project. Multiple projects
  can share an agent. Optional release aliases resolve when pinned.

## [0.9.1] - 2026-12-28

### Fixed

- Long Claude chats and accumulated notifications no longer overflow the command
  line. Chat background context is bounded and a failed launch leaves it unread.
  Custom Claude wrappers must forward standard input for chat turns.

## [0.9.0] - 2026-12-27

### Added

- Project owners can allow ordinary test edits while retaining checks and explicit
  protections. Operators can mute runner alerts per transport and keep threaded
  heartbeat diagnostics in history. Existing installations keep their defaults.
- Install private extensions with workflow hooks, supervised services and
  workspace content. Fleet can assign reviewed packages to new installations
  and report changes to their files, service status and last explicit health test.

## [0.8.0] - 2026-12-26

### Added

- Enso now records the tokens and list-price cost of every Claude turn, for jobs, chat and
  heartbeats. `enso usage` totals them by workspace, project, task, source, model or day.
  The update adds a ledger table to `enso.db`; turns from before the update are not counted.
- The repository now holds a phone broker for Cloudflare Workers in `phone-broker/`, with
  scripts that create an ElevenLabs voice agent and attach a Twilio number. It deploys
  separately from Enso. See [Phone](docs/phone.md).
- Manage an optional local inventory of agents with `enso fleet`. Bootstrap a new agent on
  an SSH host or exe.dev VM, see current setup progress, reapply a preset, and inspect
  chat and preset readiness separately.
- A stage job can run several tasks at once: `parallel: N` in `JOB.md` starts one instance
  per waiting task, up to N, each with its own run row, claim and worktree. The project's
  `max_concurrency` still caps the total. One job with `parallel` replaces numbered copies
  of the same stage job.

## [0.7.0] - 2026-12-18

### Added

- Inspect Lore tickets and remote workflow tasks from a mapped checkout with
  `enso client status` and `enso client ticket KEY`. Use `enso client take KEY` and
  `enso client return KEY` to work locally on a reserved VM task. Shared checkouts group
  results by Lore project, and related repositories can read the board.
- Optional voice calls: with `phone.enabled`, Enso links to a phone broker and answers a
  voice agent's `status`, `ticket`, `ask`, and `result` tools for paired callers. A spoken
  request runs in `phone.workspace`, or the caller's direct-message workspace, and is
  answered on the call.
  `phone.summary` names a command whose output opens every call's briefing.
  `phone.record` names a command that files each finished call's transcript.
  `enso phone status` shows the setup. See [Phone](docs/phone.md).
- Agent jobs and stage jobs now see their provider-time allowance: ordinary agent prompts
  start with a `[Time — written by Enso]` line, the Task block gains a `Time:` line, and
  follow-up and repair turns state the time remaining.

### Changed

- The development preset's build prompt states what a finished build includes instead of a
  fixed docs-then-tests-then-code order. The bundled `enso-jobs` skill adds guidance for
  writing agent prompts: goals and completion criteria, `effort` instead of emphatic
  wording, and checks instead of "double-check" instructions. This guidance reaches
  existing homes through normal bundle updates; existing preset job prompts are unchanged.

### Fixed

- The protected-file check on a task's changes reads the whole changed-file list. A long
  diff, such as a base merge into a build branch, no longer makes the check fail.

## [0.6.1] - 2026-11-27

### Added

- `enso task rebase REF` moves an unclaimed task's branch onto its base's current tip and
  trusts that tip as the task's start, so edited-test checks still see only the task's own
  changes. A person runs it, or a project's lifecycle script for its own task (for example
  `hooks["after:build"]`, so work picked up again never builds on a stale base).

## [0.6.0] - 2026-11-24

### Added

- `enso task add` accepts `--ref KIND:VALUE` to attach refs as the task is created, and
  `--unique-ref KIND:VALUE` to refuse a second unfinished task carrying the same ref, so an
  external tracker can keep one open task per ticket.
- `enso task stop REF --message TEXT` lets a person, at a terminal or in chat, end the one
  run working on a task without stopping the service. The run's owner terminates only that
  provider or stage command and leaves the task blocked and unclaimed with the message as
  the reason, the person as the actor, and the new block kind `stopped`; `after:blocked`
  hooks see `ENSO_BLOCK_KIND=stopped`. Hooks that branch on the block kind should handle it.

## [0.5.1] - 2026-11-16

### Changed

- Releases and update checks now come from the maintained fork at
  [nerdburn/enso](https://github.com/nerdburn/enso). Existing homes keep their recorded feed
  until it is changed.

### Fixed

- The memory job no longer fails when the agent's first two answers each break a different
  rule. Rejections now list every problem at once, naming the entry and the rule (including the
  banned `[`, `]`, `<`, and `>` characters), the prompt states those rules, and the job allows
  two corrections.

## [0.5.0] - 2026-09-29

### Added

- Workflows can declare named paths, stage inputs, and versioned outputs. Agents, commands,
  and people can make permitted routing decisions; rerouting revisits missing or stale work.
  Human approval binds to the exact inputs and, for repository work, the candidate commit.
  The CLI, agent Task block, and viewer show the same contract and accepted results.

### Changed

- **Breaking:** Home revision 9 preserves existing workflows, stage jobs, and tasks as
  inactive legacy material; their stage automation stops after upgrade. To resume it,
  define `workflow: 2` stages and jobs, enable the workflow and intended jobs, then adopt
  or recreate outstanding tasks. Standalone jobs keep running. Follow the
  [manual replacement steps](docs/migration.md#legacy-workflows-and-manual-replacement).
- `enso workflow init --preset dev` now creates `build → review → qa → merge`: a separate
  review job uses another configured provider when available, a person tests the task
  worktree in QA, and Enso merges locally. Generated definitions and jobs start paused;
  a generated hook sends a notice for blocked tasks and tasks ready for QA.
- The task page shows an oldest-first timeline grouped by stage visit. Rows identify the
  actor and fold messages into Markdown previews; handoffs open to show checks, repairs,
  landing, and acceptance evidence. Lifecycle deliveries appear where they happened,
  replacing the separate Workflow history and Lifecycle scripts sections.
- Task worktrees default to `.worktrees/<REF>` beside the project's `PROJECT.md` instead of
  inside the repository. Existing task paths and explicit `worktree_root` settings are
  unchanged; home backups should skip `.worktrees/`.
- For projects with an integration stage, edits to existing tests or check files require
  approval when work lands. `enso workflow approve-rules` can continue a handoff blocked
  on those edits without a separate resume and verify. Projects without integration still
  check at each checked stage.
- When a stage run blocks its task, `hooks["after:blocked"]` owns the notice if configured;
  otherwise the runner sends one short alert with the cause, without the agent's reply.
  Lifecycle hooks receive the handoff or block reason, block kind, and task title.
- In current workflows, an interrupted lifecycle delivery waits for an operator to record
  a receipt or authorize a retry; Enso does not replay an uncertain external effect.

### Removed

- **Breaking:** `enso project add --flow` and its `support` and `marketing` stage lists.
  `--stages` defaults to one `work` stage, and `enso workflow init --preset` is the only
  preset.

### Fixed

- Database readers can recreate missing SQLite WAL sidecars after another process closes
  the last writer, avoiding transient read failures in the viewer, schedulers, and bundled
  memory job while keeping application reads query-only.

## [0.4.1] - 2026-09-23

### Added

- A bundled, enabled `enso-memory` job logs notable chat decisions, commitments,
  corrections, and results hourly as timestamped bullets in shared `Memory/YYYY-MM-DD.md`.
  It reads Slack and Telegram turns from Claude and Codex session history and runs with the
  default agent only when there are new turns. Setup, config apply, and managed upgrades
  install it in `default`; it starts from the day it first runs.
- The web viewer edits home and workspace `AGENTS.md` on new **Instructions** tabs. A save
  never overwrites changes made on disk or by an agent after the page loaded.
- Knowledge notes can be pinned from their page in the web viewer. Pinned notes lead the
  Knowledge home, above **Recently updated**, and their own folder's listing. They stay pinned
  when a note moves. Pins live in `enso.db`, so updating an existing home runs home
  migration 8 (database schema 5).

### Changed

- The bundled home `AGENTS.md` is shorter, grouped into persona, trust, knowledge, skills,
  secrets, files, replies, and long-running work, and says where chat memory is kept.
  Upgrades refresh only an untouched copy.
- The starter guide describes the `enso-memory` log format for `Memory/`.
- The web sidebar puts Knowledge second and groups Workspaces, Jobs, Skills, and Secrets under
  **Setup**, with Health at its foot. On phones, Knowledge joins the bottom bar and Runs moves
  to More. Skills has its own entry, the home has a page under Workspaces, and workspace pages
  split into Overview, Instructions, and Files tabs.
- Knowledge's **In this folder** panel starts collapsed and remembers the browser's choice,
  leaving more room for reading. On smaller screens it opens above the note.
- Knowledge rows show shared note locations from their folder, such as
  `Areas / Meteor / Meteor.md`, without a leading `Shared`.
- Knowledge search has no **Search** button, matching every other search field: press Enter
  to search, and **All knowledge** reruns a search that has text.
- Jobs groups its rows under workspace headings, like Skills. Rows show the job's directory
  name and drop the now-repeated workspace column.

### Fixed

- Markdown tables keep readable columns without splitting ordinary words, preserve column
  alignment, and scroll horizontally with keyboard access when they exceed the reading area.
- Markdown task lists show disabled checkboxes with their saved checked or unchecked state.

## [0.4.0] - 2026-09-22

### Added

- The web sidebar shows the running Enso version.
- Command jobs run recurring scripts without an LLM. Concurrency groups support explicit
  `wait` or `skip` policies, fair waiting, and optional deadlines.
- Encrypted secrets managed through the web UI or `enso secret`, with explicit injection
  into jobs and commands. The master key stays outside the Enso home; back it up separately.
- Fresh installations receive an editable knowledge guide, index, note templates, and
  standard folders including `!Inbox/`. Existing collections and later user changes are
  preserved; no knowledge automation is enabled.
- `enso doctor --notify` sends health reports directly. Bundled health audits and release
  checks now run without an LLM and stay quiet when no attention is needed.

### Changed

- **Breaking:** Workspace overrides move from `WORKSPACE.md` to `workspace.json`. Upgrades
  preserve settings but discard Markdown and YAML comments; move any wanted guidance to
  `AGENTS.md` before upgrading.
- **Breaking:** `JOB.md` nests provider settings under `agent`, replaces `prerun` with
  `gate`, and gives hooks explicit commands and timeouts. Upgrades migrate existing jobs;
  custom generators must use the new format. Existing concurrency groups retain `skip`.
- **Breaking:** The `default` operator workspace is required. If removed, restore it with
  `enso workspace create default` before running Enso.
- **Breaking:** Knowledge commands default to shared knowledge regardless of
  `ENSO_WORKSPACE`; use `--workspace NAME` for existing workspace notes.
- **Breaking:** Browser automation uses Playwright CLI instead of the bundled browser
  helper and MCP connection. Install Node.js, a supported browser, and `@playwright/cli`;
  remove old Enso browser MCP registrations and update integrations using the old helper.
- Leaner home/workspace instructions and focused skills. `enso-config` and `enso-messages`
  replace the generic `enso` skill; `enso-projects` replaces `enso-tasks` and `enso-workflow`.
  Update custom references to those names. Bundle refreshes preserve local edits.
- New workspaces use `work/` for output and shared knowledge for durable notes. Existing
  workspace knowledge and drafts remain supported, and fixing audits respect their removal.
- Knowledge Browse opens directly on shared content, orders notes by recent updates, and
  improves search with folder matches first, name-based ranking, and typo tolerance.

### Removed

- **Breaking:** Automatic loading of `secrets/*.env`. Existing files remain untouched;
  recreate needed values with `enso secret`, declare job secrets, and use `enso secret run`
  for other commands. Values are not imported automatically.
- **Breaking:** Conversation capture and workspace memory, including their CLI, viewer,
  skills, jobs, and processing/run history. Existing Markdown notes remain untouched.

### Fixed

- Jobs keep dispatching despite impossible schedules or slow lifecycle hooks. Cleanup
  interruptions no longer leave completed runs holding task claims, and workflow repairs
  retain correct postrun attempt counts.
- Scheduler or readiness-reporting failures stop the service for supervisor recovery.
- Outbound sends no longer fail because an unrelated binding names a missing workspace.
- Large knowledge collections reuse unchanged notes efficiently while detecting file edits,
  moves, and deletions. Viewer navigation remains usable without JavaScript.

### Security

- **Breaking:** The viewer rejects unrecognized host names to prevent DNS rebinding. Add
  tunnel/proxy names to `web.hosts` and restart the viewer.

## [0.3.0] - 2026-09-18

### Added

- The source checkout now provides `scripts/eval-skills` to compare bundled skill versions
  through installed Codex or Claude CLIs with explicit model and reasoning effort. Reports
  show correctness, tokens, tool calls, failures, and duration, with saved traces for review.
- Tasks now shows project navigation and readable workflows with stage counts, checks,
  return paths, and links to agent stage instructions. Workspace filters, origin labels,
  and links from workspace details connect projects and tasks, including empty projects.
- Chat conversations can select a configured provider, model, and effort with Slack `!use`
  or Telegram's `/use` picker, then return to their workspace default without clearing
  provider sessions.

### Changed

- Every lock file now lives under `runtime/locks/` and is never deleted, so Heartbeat pruning
  no longer removes or reclaims lock files. Upgrading runs home revision 1, which removes the
  old root `.config.lock`, `.skills.lock`, `.knowledge.lock` and `.memory.lock`, the
  `.workflow-locks/` and top-level `heartbeat/` directories, each job's `.run.lock`, and the
  `runtime/.concurrency/` and `runtime/worktree-locks/` directories.
- **Breaking:** Shared knowledge moves from `~/.enso/knowledge/` to the new
  `~/.enso/shared/knowledge/`, and its scope is renamed from `general` to `shared` with no
  fallback: in links (`[[shared:Reference/Topic]]`), `--json` output, errors, `enso doctor`,
  and viewer URLs and labels. `--shared` and `--to-shared` are unchanged. Upgrading runs home
  revision 2, which moves the directory and rewrites `general:` links to `shared:` in
  knowledge and memory notes without changing `updated`; a `general:` link written afterward
  is broken. Existing workspace `AGENTS.md` files, customized bundled files, and your own
  instructions, jobs, skills, and scripts that name `~/.enso/knowledge` are not rewritten,
  so update them. The audit reports a leftover top-level `knowledge/`, or anything but
  `knowledge/` in `shared/`, as unexpected; a top-level `memory/` is now reported the same
  way, as a warning rather than a memory error.
- Agents now file new knowledge notes in the current workspace, and in shared knowledge only
  when you ask, in conversation or in a rule you wrote such as an `AGENTS.md` or `JOB.md`.
  The CLI is unchanged. Existing workspace `AGENTS.md` files and customized bundled files
  are not rewritten, and agents may read their old shared-reference lines as your rule, so
  update them.

### Fixed

- Link checks, note moves, and home revision 2 no longer treat links inside inline code
  that wraps onto a second line, or inside fenced code after a form feed or Unicode line
  separator, as links. `scripts/import-knowledge.py` no longer leaves a lock file beside
  its destination.

## [0.2.1] - 2026-09-18

### Added

- The workspace audit warns, with check id `script`, when a project's `setup`, stage
  `command`, check `command`, or `hooks` entry is a bare `./script` beside `PROJECT.md`
  that is missing or not executable. `--fix` never writes a script.

### Changed

- New homes no longer receive a copy of the Slack app manifest; `enso slack manifest`
  remains the source for setup. Upgrades remove untouched old copies and preserve edits.
- Knowledge opens as a folder hierarchy over shared and workspace roots, with configurable
  recently updated notes above the Workspaces list at its Index. The former Recent view is
  removed; All notes is now newest-first and its page size is configurable in `web.knowledge`.
- Knowledge rows keep folder counts and chevrons on one line and show calendar dates for
  notes older than seven days.
- Reduce the default `enso-memory` job schedule from every 15 minutes to hourly.
- Simplify memory viewer rows to a status dot, readable note name, source count, and relative
  occurrence time. Memory titles omit generated UUID suffixes in lists and detail views.

### Fixed

- Scheduled memory jobs now retry brief shared-writer collisions, so workspaces starting
  together do not fail their prerun while another workspace prepares a batch.
- Heartbeat retention now removes a closed beat's script directory, record, and lock file
  together, removes the record last so an interrupted pass is retried, reclaims lock files
  left by earlier pruning, and keeps a beat with an unreconciled action or undelivered
  notification, logging why.

## [0.2.0] - 2026-09-17

### Breaking

- The bundled workspace memory job is now `enso-memory`, referenced as
  `<workspace>:enso-memory`. Unreleased development homes with the old bundled `memory`
  job must retire it when installing the new job to avoid duplicate harvests; an operator's
  separate `memory` job is preserved.
- 0.2.0 does not read a 0.1.x home, configuration, or database. Automatic migrations
  start at 0.2.0; conversion from older versions is unsupported.
- Automatic discovery and adoption of old home-level worktrees are removed. Task worktrees
  use their configured root or recorded path; existing files elsewhere remain untouched.

### Changed

- Memory harvesting now records only notable events: a decision, a commitment, a change,
  or an outcome. The bundled `enso-memory` job, skill, and batch guidance state that most
  batches produce no note and that an explicit `no_memory` result is a successful run,
  so ordinary discussion no longer becomes a memory.
- The official installer keeps its own uv executable and defaults to GitHub releases,
  including local-bundle installs. Update checks also work for unmanaged installations
  and explain adoption; terminal `enso update apply` needs no workspace argument.
- Home migrations have ordered, cumulative revisions for database, configuration, and
  file changes; fresh homes record the latest revision directly.
- Updates snapshot the new release's declared paths, including absent destinations, and
  restore code and data together on migration or startup failure. Completed upgrades and
  rollbacks clean their snapshots and failed candidates; repeated upgrades retain only the
  latest operation and at most two runtimes. Retired untouched bundles are removed safely.

- The audit now covers installation hygiene from one core layout definition shared by
  setup, the scaffold, and `enso workspace audit`. It classifies each top-level entry as
  required, managed, user-owned, extension, or unexpected; reports unexpected entries in
  the home as well as in a workspace, irregular optional links and operating roots,
  `config.json`/`runtime/`/`secrets/` with group or other access, and SQLite sidecars left
  by a removed `enso.db`. `--fix` removes shared access while preserving owner permissions,
  repairs a missing `workspaces/` root, and still never deletes anything. `--json` gains
  `layout` and `attention` per root and per finding.

- `enso doctor --attention` exits 1 for anything worth reporting rather than health
  problems alone, and `--json` gains `attention` on the report and each section. Plain
  `enso doctor` keeps its exit codes. The bundled `enso-audit` job uses the new flag, so a
  working but untidy home is reported; an orphan workspace or an unedited `AGENTS.md`
  template still keeps it silent.

- The read-only web viewer now has a Memory page with workspace-scoped memories and
  capture evidence, receipt-based processing status, source links, and paginated filters.

- Setup explains binding trust and shared memory, and home/workspace guidance routes current
  reference and dated recall through their respective skills. Setup and offline initialization
  reject obsolete homes before seeding content.

- Viewer workspace routes now reject linked workspace directories and avoid scanning roots
  outside the workspace. Health retains diagnostic context and detailed note-audit commands
  when findings exist.

- `enso doctor` now summarizes knowledge and memory audits with bounded findings, note
  counts, and paths, including invalid roots and capture sources; detailed scoped audits
  remain available without modifying notes.

- Knowledge commands default to the selected workspace, with `--workspace` or explicit
  `--shared` replacing `--scope` and implicit shared/all-root defaults. UUID operations
  respect the selected root; moves use `--to-workspace` or `--to-shared` for transfers.

- Background messages retain their sending workspace through chat binding changes. CLI
  sends and operational lists require `--workspace` or `ENSO_WORKSPACE`; sends can explicitly
  select another workspace, and lists offer `--all-workspaces`. Registered tables and the
  read-only viewer remain installation-wide.
  Update requests and release notifications use an explicit workspace, then
  `ENSO_WORKSPACE`, then `default`; completion notifications retain that owner through restarts.

- Heartbeat gates and helpers now live under their saved workspace's `heartbeat/<REF>/`.
  Creation requires `--workspace` or `ENSO_WORKSPACE`; JSON `workspace` fields and transfers
  of existing beats are rejected. Scheduling, run history, action receipts, and script
  cleanup retain the recorded owner through restarts and context changes.

- Projects now live in workspace `projects/<KEY>/PROJECT.md` files; duplicate keys and the
  old `projects` config block are rejected. Setup, checks, command stages, and lifecycle
  scripts run beside the definition, with task code in `ENSO_TASK_DIR`. Task commands select
  a workspace, persisted task ownership prevents silent reassignment, and stage jobs must
  share their project's workspace. Workflow replacement preserves tasks without the old
  automatic stage-name conversion.

- Jobs now live under `workspaces/<workspace>/jobs/` and use `workspace:job` references
  across commands, runs, alerts, task claims, and the viewer. Setup and managed bundle
  refresh use the same paths, preserving customization. Concurrency groups remain shared
  across workspaces. The database starts a new schema line; old databases and home-level
  jobs are refused without conversion.

- Conversation bindings are the sole chat access rule. Telegram's `allowed_users` setting
  is rejected; pairing writes only the user binding and notification target. Unbound
  conversations receive one fixed notice, and missing workspaces cannot admit messages,
  attachments, or chat commands.
- Workspace agent and provider-argument overrides now live in optional `WORKSPACE.md`
  files, reloaded alongside installation settings; the old `workspaces` config block is
  rejected. Workspace scaffolding adds memory, job, and project directories while retaining
  provider discovery, and queued turns keep their selected workspace through rebinding.

- Configuration now requires schema version 2; version-1 files are refused with a link to
  the migration guide. Enso's workspace restriction mode, provider prerequisite gates,
  policy audit findings, and mode-dependent config-write guards are removed. Provider
  arguments, native permissions, transport authentication, and pairing remain unchanged.
- Agent task handoffs are submitted for Enso acceptance after execution finishes. Required
  stage checks, when configured, run outside the model and retain candidate-bound evidence,
  bounded repair/return history, and diagnostics. Simple unchecked workflows remain valid.
- Task worktrees default to `<repo>/.worktrees`, support custom roots, and retain their
  recorded target and ownership across configuration changes. Project concurrency allows
  different tasks in different stages while execution and landing remain serialized where needed.
- CLI text inputs use one bounded reader: messages, task notes, task bodies, heartbeat input
  (including checkpoints), and Slack rich-message envelopes accept 256 KiB, `config apply`
  1 MiB, and `connect` 16 KiB. Limits apply equally to text arguments, files, and stdin,
  counting UTF-8 bytes. Previously unbounded inputs are refused with consistent errors,
  including invalid UTF-8 in rich-message files.
- The managed updater stops and restarts the agent and viewer through the same
  service-manager code as `enso service` and `enso web`, so an unsupported platform or
  a failing launchd/systemd command reports the same way in every command.

### Added

- SQLite capture storage with permanent transport message identities, separate reply and
  delivery outcomes, bounded workspace queries, recoverable processing receipts, and
  workspace-checked memory source references. Slack and Telegram capture admitted human
  messages before preparation, including unaddressed Slack discussion, and retain final
  replies with rich-text fallback and per-part delivery outcomes. Retries keep their first
  workspace, stopped/dropped turns retain their outcome, and capture failures leave normal
  handling available without resending work.

- Workspace Markdown memory with explicit event dates, UTC date folders, undated imports,
  stable IDs, relative links, and conflict-checked corrections. `enso memory` lists, searches,
  reads, creates, updates, and audits manual notes without a database. Bounded harvesting
  validates workspace sources, records explicit no-memory results, and reconciles durable
  publication receipts before advancing progress; source captures remain inspectable.
  The bundled `enso-memory` skill guides recall and corrections; each workspace gets an
  enabled 15-minute `enso-memory` job with a fixed input budget and no provider call when quiet.
  `enso memory remove` previews one note and requires `--yes` to delete it, preserving
  source captures and processing receipts so ordinary sweeps do not recreate it.

- Shared `knowledge/` and automatically discovered workspace knowledge, with a read-only
  folder and search viewer, stable note URLs, Markdown and wiki links, and backlinks.
  `enso knowledge` maintains minimal metadata and repairs links on moves; the bundled
  `enso-knowledge` skill supplies customizable formatting rules and a style checker.
  A scripted importer copies existing Markdown collections without changing the originals.
- `enso workflow` commands and the bundled `enso-workflow` skill for a simple unchecked flow,
  a checked development preset, existing-job migration, audit history, and explicit recovery.
- Command and integration stages without a model, optional lifecycle scripts with durable
  retry history, and task/run web views showing handoff acceptance, checks, repairs, and cleanup.
- `enso web install` and `uninstall` manage an optional viewer user service on macOS
  and Linux. It starts at login, restarts after crashes, reports its health in `doctor`,
  and cooperates with viewer start/stop and managed release updates.

### Fixed

- Knowledge writes refuse duplicate note identities even when selected by path. Adoption
  writes known timestamps in UTC without inventing dates, and edits cannot publish an
  update time earlier than document creation.
- Every paginated viewer page derives its shown range from the listed rows and reports
  count failures without listing rows; the Heartbeats list no longer claims a row range it
  did not render when its listing fails.
- Reject conflicting provider session IDs consistently in chat and background turns,
  preventing resumed chats from silently switching conversations. Unrecognized provider
  output now reports an error instead of establishing a chat session.
- `enso workspace audit` reads jobs with the configuration it was given, so jobs serving a
  stage Enso runs itself — a `command` stage or `integrate: true` — appear in a workspace's
  job list instead of vanishing. A workspace whose only jobs are of that kind is no longer
  reported as an orphan, and `enso serve` no longer skips its startup warning.

### Security

- Every lock file under the home, including the per-job locks under `jobs/` and the
  viewer pidfile, is opened without following symbolic links and refused unless it is a
  regular file. This also applies when checking viewer status or stopping the viewer.

## [0.1.2] - 2026-09-10

### Fixed

- Start browser profiles only when a browser tool needs Chrome or the user opens one,
  so MCP startup and tool discovery no longer open unused browsers; fresh installs and
  new profiles use the same behaviour while existing registrations and sessions remain usable.

## [0.1.1] - 2026-09-10

### Changed

- Refresh Enso's default voice and add conversational onboarding for learning about the
  people and space around an install, with brief cues for when to load each core skill.
  Existing customized instructions are preserved.

### Fixed

- Correct bundled skill guidance for live changes and restart exceptions, custom home
  database paths, workspace retirement, safe job testing, and task handoffs.

## [0.1.0] - 2026-09-10

Initial public beta release of Enso: a personal AI assistant that runs on your
machine, connects to your chat, and keeps work moving between conversations.

### Added

- Chat with Enso in Slack or Telegram, powered by Claude Code, Codex, Grok,
  Antigravity, or OpenCode.
- Workspaces for your preferences, project instructions, files, and skills, with
  persistent browser profiles and an optional skill catalog.
- Scheduled jobs for recurring work and Heartbeat for reminders and follow-ups.
- Project task boards with stages and handoffs, plus a read-only web viewer for
  schedules, activity, and work that needs your attention.
- One-line installation on macOS and Linux, verified release bundles, and managed
  updates with recovery when an upgrade fails.
