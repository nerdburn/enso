# CLI

The topic page linked from each section below defines that command's behaviour. CLI help
defines accepted command and option syntax: `enso --help` for the root and
`enso <command> --help` for a command. A disagreement between them is a bug.

Commands that operate on Enso's runtime data honour `ENSO_HOME` (default `~/.enso`). A
custom home does not relocate the fixed operating-system units managed by `service`
and `web install`.

The CLI has two audiences. You use it to operate Enso. The agent uses it, from inside a
turn or a job, to send messages, read Slack, work with tables, and move tasks. Commands
intended for agent automation expose `--json` where shown; not every operator command does.

For commands with `--json`, expected configuration, database initialization,
transport-loading, job validation, and lookup failures print exactly one
`{"ok": false, "error": "…"}` object on stdout and exit 1, with no text error on stderr.
Independent problems appear together in `error`, separated by semicolons. Invalid command
syntax, such as a missing required argument or an unknown option, still uses CLI usage
errors on stderr and exits 2. Commands that report health or validation findings, such as
`doctor`, `workspace audit`, and the onboarding commands below, keep their documented report objects.

Messages, notes, task bodies, and heartbeat definitions, messages, and checkpoints accept
at most 256 KiB (262,144 bytes) of UTF-8 per input, whether supplied as a text argument,
a file, or stdin (`-`). Slack `--rich` envelope files have the same limit, including JSON
syntax and whitespace. `config apply` accepts 1 MiB; `connect` accepts 16 KiB. These inputs
use one bounded reader and are refused with `input exceeds N bytes` in the command's usual
error output when they pass the limit. Limits count encoded bytes, not characters; input
that is not UTF-8 is refused too.

## Fleet

[`enso create NAME`](creation.md) creates a fresh installation. Add `--fleet` for
inventory membership, `--dry-run --json` to preview or `--resume` to continue.

`enso fleet init|add|create|list|status|remove` operates on the laptop inventory. See
[Fleet management](fleet.md) for destinations, setup presets, and retries.
Use [`enso fleet ios-readiness`](coding-workflow.md#check-native-readiness) for a
read-only native baseline check from the current host.
For [Shopify themes](coding-workflow.md#shopify-themes), preview repository
setup with `enso workflow shopify-starter OWNER/REPO` and inspect the installed
project with `enso fleet shopify-readiness NAME --project SHOP`.

## Operating

```text
enso setup                          first-run wizard for a fresh home
enso init [--json]                   prepare a home offline; preserve existing content
enso serve [--debug]                run every configured transport and the scheduler
enso service install|uninstall|start|stop|restart|status
enso logs [-f] [-n N] [--turn ID] [--job NAME] [--grep TEXT]
enso config show
enso config check [--json]
enso config apply --file FILE|- [--expected-hash HASH] [--json]
enso config set PATH VALUE [--expected-hash HASH] [--json]
enso config unset PATH [--expected-hash HASH] [--json]
enso providers [--json]             bundled provider, model, and effort choices
enso slack manifest                 packaged app manifest, JSON on stdout
enso connect start|status|cancel|finish  private owner pairing; see Connections for arguments
enso phone status [--json]          the phone switch, callers, and opening briefing; see Phone
enso models [--all] [--json]       look up OpenRouter models OpenCode can run
enso doctor [--json] [--attention] [--notify] [--quiet] [--workspace NAME]
enso update check|apply|status|recover  managed release checks and recovery; see Updates
```

`doctor` checks configuration, home/workspace layout, provider executables, transport extras,
services, jobs, Heartbeat, and knowledge. Sections needing valid configuration are `skipped`
until it is available. An uninstalled viewer service is healthy; an installed service for
this home must be serving it. A service belonging to another home is reported separately.
Knowledge checks metadata and links, not factual accuracy; use `enso knowledge audit --shared`
or `--workspace NAME` for the complete findings.

| Mode | Exit 0 | Exit 1 |
| --- | --- | --- |
| Default | No health errors | Health error or inspection failure |
| `--attention` | No health errors or reportable hygiene warnings | Health error, hygiene finding, or inspection failure |
| `--notify` | Nothing selected, or selected findings delivered | Inspection or delivery failure |

`--attention` includes [installation hygiene](workspaces.md#auditing), such as unexpected
entries, irregular links, and unsafe permissions. Benign warnings such as an unedited
instruction template do not require attention. Diagnostic failures do not necessarily block
all operations: `serve` can continue with a workspace layout error if its directory exists.

`--notify` sends to the configured notification target, ignoring the calling chat's target.
It selects errors by default, or errors and hygiene warnings with `--attention`. Notices
contain at most eight findings of 350 characters, errors first, plus an omitted count. No
agent or repair runs. Outbox ownership uses `--workspace`, then `ENSO_WORKSPACE`, then
`default`. Healthy checks send nothing and need no notification target. Unresolved findings
are reported on every invocation. `--quiet` hides normal text; errors and JSON remain visible.
The [nightly audit](jobs.md#nightly-health-audit) uses `--attention --notify --quiet`.

`--json` returns `{ok, attention, home, sections}`. Sections appear in this order:
`config`, `home`, `workspaces`, `providers`, `transports`, `service`, `viewer_service`,
`jobs`, `heartbeat`, `knowledge`. Each has
`{name, status, note, problems, warnings, attention, details}`; `status` is
`ok`, `warning`, `error`, or `skipped`. Report `ok` remains the health result even when
notification delivery makes the command exit 0. With `--notify`, `notified` records delivery.

`details` holds section-specific facts. Home `layout` maps entries to
[layout categories](workspaces.md#what-belongs-where); knowledge contains `notes` and
`findings` counts and scope-to-path `roots`. Knowledge reports at most ten findings of
500 characters each and runs even with invalid configuration. These are read-only audits;
Heartbeat gates do not run and notes are not rewritten.

`serve` logs to `~/.enso/enso.log` (rotating) and, when stderr is a terminal, to the
terminal. `--debug` adds the full prompt and every raw provider event. Each chat turn is
tagged `[t:<id>]` and each job run `[j:<workspace>:<job>]`, which `enso logs --turn` and `--job`
filter on; `-f` follows across rotations.
Logs, debug prompts, run output, and errors may contain private installation data;
workspace filters organize context and do not restrict database or log access.

Commands that use runtime records can initialize a missing database. Unsupported schemas
are refused before modification or execution; filesystem-only operations do not initialize
it. `init` and `setup` also check home compatibility before seeding files; see
[Setup](install.md#setup).

`service install` writes and starts the OS user unit for the `enso` on `PATH`, capturing
provider and tool paths from the installing shell. See [The service](install.md#the-service)
for unit locations and when to reinstall it.

## Updates

The [installation and update lifecycle](install.md#upgrading) owns the behavior; the
[release format](releasing.md) owns artifact validation and authenticated downloads.

```text
enso update install [--manifest SOURCE] [--bin-dir DIR] [--extras slack,telegram,web]
                     [--token-file FILE] [--feed URL] [--viewer-service NAME] [--adopt] [--json]
enso update check [--manifest SOURCE] [--notify] [--workspace W] [--quiet] [--json]
enso update apply [--manifest SOURCE] [--workspace W] [--drain-timeout SECONDS] [--startup-timeout SECONDS] [--json]
enso update status [--json]
enso update recover [--json]
```

`SOURCE` is a trusted local `release.json` or HTTPS manifest URL. `install` selects the first
managed runtime under `ENSO_HOME`; the shell installer bootstraps uv and Python before
calling it. It writes a stable launcher into `--bin-dir` (default `~/.local/bin`) and saves
the feed and chosen extras for future upgrades. `--token-file` supplies a private bearer
token, `--feed` saves a different future manifest source, and `--viewer-service` names the
user service owning a hosted viewer. `--adopt` preserves and replaces a previous launcher;
the old daemon and viewer must be stopped. It does not configure chat or install services.
An already managed home uses `apply` instead.

Without `--manifest`, commands use the recorded feed, or the official GitHub release feed
when no receipt exists. An explicit manifest overrides the source for that command only;
`--feed` on installation records a different future feed. Local-bundle installs also default
to the official feed. Both install routes keep uv at `runtime/tools/uv` for future upgrades.

`check` is read-only unless `--notify` is given. That flag announces an available release
once to the default notify target and records delivery only after a successful send. It
does not inherit a calling job or chat's destination. `--quiet` suppresses ordinary text
and expected check/delivery failures; a later check retries. `--json` always emits a report,
including an error when quiet checking fails. An unmanaged check still reads the feed and
reports `managed: false`, `adoption_required: true`, and the actual available version.
Its notice explains adoption. A nonstable development version reports `development: true`
and `update_available: false`, since its version is not compared with stable releases.
Notifications are recorded separately for managed and unmanaged states.
`--notify` uses `--workspace`, then `ENSO_WORKSPACE`, then `default` for the outbox owner;
invalid context fails before checking the feed. A read-only check needs no workspace.

`apply` queues an independent updater and returns before the upgrade finishes. An equal
release is a no-op; downgrades, reused release versions with different code, and a second
pending operation are refused. Managed releases use stable `major.minor.patch` versions.
`--drain-timeout` defaults to 300 seconds (1–3600); `--startup-timeout` defaults to 60
seconds (1–600). The updater defers when accepted work or another ordinary CLI command is
still using the home at the drain deadline. Commands retain that access while waiting for
stdin, so an update cannot migrate underneath a pending `--file -` operation.
`apply` records the
resolved workspace for the eventual completion notification, preserving that owner
through service restarts or chat binding changes. An explicit flag overrides the
environment; without either it uses `default`. Recovery uses the saved owner.

`status` reports the installed receipt, recent running-daemon version when available, and
the latest operation. `recover` retries an interrupted operation's recovery using its
original snapshot; it never starts a competing worker or downgrades a completed update.
Keep using `status` after queueing either command. All five commands support the standard
single-object JSON error contract.

| Command | Successful JSON fields |
| --- | --- |
| `install` | `ok`, `managed`, `installed_version`, `binary` |
| `check` | `ok`, `managed`, `current`, `available`, `update_available`, `adoption_required`, `development`, optional `release_notes_url`; `notified` when requested |
| `apply` | `ok`, `operation`; a no-op also includes `current`, `update_available: false` and has `operation: null` |
| `status` | `ok`, `managed`, `installed_version`, `installed_commit`, `running_version`, `operation` |
| `recover` | `ok`, `operation` |

An operation includes `id`, `status`, `from_version`, `to_version`, `started_at`,
`updated_at`, and `error`, `notification_error`, or `cleanup_error` when applicable. Terminal statuses are
`succeeded`, `failed`, `rolled_back`, `recovery_failed`, and `deferred`. A `recovery_failed`
operation keeps new work paused until recovery succeeds. Internal worker commands are
implementation details; operators and agents use the commands above.

## Onboarding contracts

The offline commands in this section work without an active config or transport extras;
`connect` is the networked pairing workflow and requires the selected transport's extra.
`init`, `config apply`, `config set`, `config unset`, and `config check` print exactly one JSON report with `--json`;
`ok: false` exits 1 and `ok: true` exits 0. Errors never print submitted credentials. Their contract `version` is
`1`, independent of the package version and the `config.json` schema version, `2`.
Version-1 configuration files receive the [migration notice](configuration.md#configuration-ownership-in-020).
`ENSO_WORKSPACE` does not restrict config edits; validation and write-conflict checks still apply.
These commands edit only `config.json`. Workspace overrides are edited directly in
[`workspace.json`](configuration.md#workspacejson) and checked by `enso config check`.

| Command | Report fields |
| --- | --- |
| `init --json` | `version`, `ok`, `home` (path), `changes` (strings), `problems` (strings) |
| `config check --json` | `version`, `ok`, `config_hash`, `problems`, `warnings` |
| `config apply --file FILE\|- --json` | `version`, `ok`, `applied`, `config_hash`, `jobs_complete`, `restart_required`, `changes`, `problems`, `warnings` |
| `config set PATH VALUE --json`, `config unset PATH --json` | the `config apply` fields |

`config_hash` is the SHA256 of exact bytes, `"missing"` for an absent file, or `null` if
the file could not be read. Check's hash describes the same byte snapshot it validated.
Apply's hash describes the current document when it can read it, including after a
successful write with incomplete job installation. Errors reading submitted input do not
inspect the current file and use `null`. Set and unset describe the current document once
they hold the lock, and report a missing or unreadable one as a problem rather than
creating it; a refusal for a busy lock or an active pairing reports `null`, as apply does.
`restart_required` is true when the `transports`, `web`, or `logging` sections of the
replaced document differ from the applied one, which `enso serve` (for `transports` and
`logging`) and the viewer (for `web`) read only at start; it is false on a fresh home and
whenever nothing was applied. See
[Applying configuration](configuration.md#applying-configuration) for replacement,
locking, revision checks, retry behavior, and what a running service picks up on its own.

`enso providers --json` prints an offline catalog:

```json
{
  "version": 1,
  "enso_version": "0.3.0",
  "providers": [{
    "id": "claude", "label": "Claude Code", "installed": true,
    "default_model": "opus", "default_effort": "high",
    "models": [{"id": "opus", "label": "opus", "efforts": ["low", "medium", "high", "xhigh", "max"], "known": true}]
  }]
}
```

The example is abbreviated: every supported adapter and its bundled models are included.
`installed` means its executable resolves on `PATH`, not that its account is authenticated.
Efforts come from each adapter and exclude combinations it would clamp. `known` means
Enso has bundled effort information, not verified account access. OpenCode has a dynamic
model/variant catalog, so its offline `efforts` is empty, `known` is false and
`default_effort` is null; use [Models](#models) for that catalog. These choices do not read
or override operator-specific provider settings in `config.json`.

`enso slack manifest` prints the packaged manifest JSON without a wrapper, network request,
or `--json` flag. It works from an installed wheel; no home copy is needed.
The [connection commands](connections.md#hosted-command-contract) add token verification,
expiring owner pairing, configuration apply, and evidence of a delivered first reply.

## Models

```text
enso models [--all] [--json]
```

`models` lists OpenRouter models from <https://models.dev/api.json> for use in
`providers.opencode.models`. IDs include the `openrouter/` prefix. By default it selects
models with tool calling; `--all` includes models without it.

Text output is sorted by `MODEL`:

```text
MODEL  TOOLS  CONTEXT  INPUT $/M  OUTPUT $/M  EFFORTS
```

Costs are USD per million tokens; unavailable context or costs display `-`. `EFFORTS` lists
exact OpenCode variants, not a range; copy a listed value. See
[Configuration](configuration.md#opencode).

`--json` prints a top-level array with one object per displayed model. For example (catalog
values can change):

```json
[
  {
    "id": "openrouter/deepseek/deepseek-v4-flash",
    "tool_call": true,
    "context": 1048576,
    "cost": { "input": 0.08092, "output": 0.16184 },
    "efforts": ["high", "xhigh"]
  }
]
```

Objects are sorted by `id`. Missing context or costs are `null`; `efforts` is empty when
no variant exists. Costs use the same units as text output.

Enso uses the newest valid cache up to one hour old from `$ENSO_HOME/cache/models.json` or
OpenCode's `$XDG_CACHE_HOME/opencode/models.json` (default `~/.cache/opencode/models.json`).
It only reads OpenCode's cache. Otherwise it fetches models.dev with a 15-second total
deadline and writes Enso's cache. A failed fetch falls back to a valid stale cache with a
warning; without one it fails. Cache-write failures warn but still display fetched results.
Warnings go to stderr, including with `--json`; a failed lookup returns the standard JSON
error object and exits 1. The command never changes configuration.

## Workspaces

```text
enso workspace list                 names, bindings, jobs, and audit state
enso workspace create NAME          scaffold the full layout
enso workspace audit [NAME] [--fix] [--json]
```

`audit` checks the home and the workspaces: the layout, the `CLAUDE.md` link, the skill
wiring, and whether each workspace is bound or used by a job. `--fix` creates and repairs;
it never deletes. The command exits 1 while any error remains; warnings alone exit 0. See
[Workspaces](workspaces.md).

<a id="workspace-context-in-020"></a>

### Workspace context

Workspace-scoped commands select `--workspace` first, then `ENSO_WORKSPACE` inherited from
the calling agent, job, or beat. They do not infer context from the current directory.
Missing or invalid context errors. The flag selects an operation's context; it does not
change the caller's environment or transfer existing records. See
[context selection](workspaces.md#context-selection-in-020).

```bash
# From an agent running with ENSO_WORKSPACE=team:
enso task list                         # team
enso task list --workspace personal    # deliberate lookup in personal
enso heartbeat create --file beat.json # save team as the follow-up's owner
enso job list --all-workspaces         # installation-wide lookup
enso message send "Report ready" --workspace personal --to slack:C0123456789
```

Job, run, message, Heartbeat, task, and project lists accept `--all-workspaces`; it cannot
be combined with `--workspace`. Filtering precedes result limits. Workspace inventory,
health, the viewer, and registered tables retain installation-wide scope. Knowledge defaults
to shared notes. Updates and doctor notifications default to owner `default` when neither
workspace selector is supplied.

## Knowledge

Knowledge defaults to `$ENSO_HOME/shared/knowledge/`, ignoring `ENSO_WORKSPACE`.
`--workspace NAME` selects an existing workspace knowledge root; `--shared` explicitly
selects the default. The two flags are mutually exclusive. An invalid explicit workspace
is an error; shared notes need no workspace context. These selectors apply to reads and
writes, including UUID lookup. Existing scripts that relied on `ENSO_WORKSPACE` must now
pass `--workspace NAME` to keep using workspace notes.

```text
enso knowledge roots [--json]
enso knowledge list [--workspace NAME | --shared] [--folder PATH] [--limit N] [--offset N] [--json]
enso knowledge search QUERY [--workspace NAME | --shared] [--folder PATH] [--limit N] [--offset N] [--json]
enso knowledge show REF [--workspace NAME | --shared] [--json]
enso knowledge audit [--workspace NAME | --shared] [--json]
enso knowledge create PATH --file FILE|- [--workspace NAME | --shared] [--json]
enso knowledge adopt PATH [--workspace NAME | --shared] [--expected-hash SHA] [--json]
enso knowledge update REF --file FILE|- --expected-hash SHA [--workspace NAME | --shared] [--json]
enso knowledge move REF DEST [--workspace NAME | --shared] [--to-workspace NAME | --to-shared] [--expected-hash SHA] [--json]
```

`REF` is a UUID or an exact path inside the selected root. IDs remain globally unique;
a UUID belonging to another root errors and requires an explicit selection. New/destination
paths must end in `.md`. Moves stay in the source root unless `--to-workspace` or
`--to-shared` selects another destination; those destination flags are mutually exclusive.

`--folder` includes descendants. Listing/search returns up to 50 notes by default, with
`--limit` from 1 to 500 and a nonnegative `--offset`. Search matches every whitespace-separated
term against paths and bodies, case insensitively. Search is scoped to the selected root.
`roots` inventories all roots without requiring context. Root scopes are `shared` and
`workspace:<name>` in JSON results and cross-root links.
No command loads transport configuration or initializes the database.
[Knowledge](knowledge.md) owns the filesystem, metadata, link-resolution, adoption, and
write-safety contracts.

With `--json`, `roots` returns `[{scope, label, path}]`. Listing/search returns
`{total, offset, limit, notes, problems}`. Each note contains
`{scope, path, title, id, metadata, sha256, problems}`; `show` adds `body` and `backlinks`.
`metadata` exposes only core properties; raw unknown import fields remain in the original
file. `audit` returns `{ok, notes, problems}`, where `notes` is the count and each problem has
`{scope, path, problem}`; findings exit 1, a clean audit exits 0. Read failures are findings,
while command failures use the standard error object at the top of this page.

`create` and `update` read Markdown body text from `--file` (or stdin `-`) and manage
frontmatter themselves. `update` requires the `sha256` from the last read. `adopt` preserves
unfamiliar original metadata in the note body and leaves unknown dates absent. Successful
create/adopt/update return `{ok: true, ...note}`. `move` returns
`{ok: true, id, scope, path, links_updated}`, where `links_updated` counts other notes rewritten.
Moves preserve note identity and rewrite only the resolved links the move would change or
break, in the moved note and in others; they refuse ambiguous inbound targets, stale
contents, and existing destinations.

## Skills

```text
enso skill list [--available] [--json]
enso skill show NAME [--json]
enso skill install NAME [--json]
```

`list` reads only installed home skills and works offline. `--available` reads the
official `geekforbrains/enso-skills` catalog; `show` fetches one catalog entry. `install`
adds one named skill to `$ENSO_HOME/skills/`, refusing any existing destination. There
are no repository, URL, branch, force, update, or remove options. Commands do not load
transport configuration or initialize the database. See
[Customizing § Official optional skills](customizing.md#official-optional-skills) for
source restrictions, requirements, receipts, and preservation rules.

With `--json`, local `list` returns an array of
`{name, scope, path, description, problems, collision, collides_with, origin, source, commit}`.
`scope` is `enso`; `origin` is `bundled`, `official`, or `manual`. Only an official receipt
supplies `source` and `commit`; otherwise they are `null`. Invalid skill directories are
listed with `problems`, not silently omitted; use the audit for a failing health check.

Remote `list` returns `{source, commit, skills: [...]}` with each entry containing
`{name, description, files, requires, installed}`. `installed` means the home destination
is occupied, including an invalid copy or link; it does not certify that copy. `show` returns
`{source, commit, name, description, files, requires}`. `files` are paths relative to the
skill directory, and `requires` names bundled skills that must already be valid in the
home. `install` returns `{ok: true, name, path, source, commit, files, requires}`. Expected
network, catalog, validation, or filesystem failures follow the single JSON error/exit 1
contract at the top of this page; they never run code from the catalog.

## Heartbeat

```bash
enso heartbeat status [--json]
enso heartbeat create --file FILE [--workspace W] [--json]
enso heartbeat update REF --file FILE [--if-revision N] [--json]
enso heartbeat list [--all] [--state STATE] [--workspace W] [--all-workspaces] [--limit N] [--offset N] [--json]
enso heartbeat show REF [--json]
enso heartbeat history REF [--limit N] [--before ID] [--after ID] [--unhandled] [--kind KIND] [--json]
enso heartbeat pause|resume REF [--message TEXT] [--json]
enso heartbeat cancel|expire REF --message TEXT [--json]
enso heartbeat complete REF --message TEXT [--checkpoint JSON] [--json]
enso heartbeat wait REF --message TEXT [--followup-at TIME] [--checkpoint JSON] [--json]
enso heartbeat note REF TEXT [--occurred-at TIME] [--json]
enso heartbeat action REF KEY --message TEXT [--json]
enso heartbeat action-result REF KEY --status STATUS --message TEXT [--receipt TEXT] [--json]
```

Heartbeat handles finite deferred work. [Heartbeat](heartbeat.md) owns its definition fields,
lifecycle, gate convention, history, and retention. JSON definition files can be read from
stdin with `--file -`. Creation resolves `--workspace` or `ENSO_WORKSPACE` and saves that
owner; `workspace` is rejected in JSON definitions and updates. Creation is paused; the
agent writes and validates any gate in the returned workspace directory before `resume`.
No creation or validation command performs the future action.

Current instructions live in the beat record. `history` is paginated; a normal page is newest
first, while `--after` and `--unhandled` read forward. `show` includes a history pointer and
counts so an agent can fetch context on demand. `wait` records progress without fulfilling the
beat. A running agent can acknowledge only the events supplied to its run, preserving newer
events for later.

`action` records an attempt under a stable key. `action-result` records `succeeded`, `failed`,
or `uncertain`, with a receipt when available. Reusing a succeeded or unresolved key is
refused; reconcile uncertain outcomes before retrying. Actor and run identity come from
Enso's environment, never from the JSON definition or CLI flags.

## Secrets

```bash
enso secret list                         # names only
enso secret add GITHUB_TOKEN              # hidden interactive prompt
enso secret add GITHUB_TOKEN --stdin      # exact UTF-8 stdin, including trailing newlines
enso secret delete GITHUB_TOKEN
enso secret get GITHUB_TOKEN              # exact value, no added newline
enso secret reset [--yes]                # delete every secret and the key binding
enso secret run --secret GITHUB_TOKEN -- gh issue list --repo owner/repo
enso secret run --secret FIRST_TOKEN --secret SECOND_TOKEN -- ./command.sh
```

Management works without the chat service. Add rejects duplicate names; delete/create
replaces a value. `get` deliberately exposes one value on stdout. Prefer `run` when the
agent only needs to give a command credentials: it resolves all requested names before
launching, overlays their values in the child environment, and preserves the command's
exit status and signals. It does not modify the parent shell or print values itself.
Missing names, key problems and decryption failures exit nonzero without starting a command.
Use `--` before the command so its options are passed through unchanged.

`reset` is the explicit recovery from a lost master key, which otherwise blocks `list`, `add`,
and `delete`. It warns, asks for confirmation on a terminal, and requires `--yes` elsewhere.
It permanently deletes every saved secret and never touches the key file; see
[lost keys](configuration.md#backup-and-restore).

`ENSO_*`, `LD_*`, `DYLD_*`, and these process-control names are reserved: `PATH`, `HOME`,
`SHELL`, `ENV`, `BASH_ENV`, `IFS`, `CDPATH`, `SHELLOPTS`, `BASHOPTS`, `PYTHONPATH`,
`PYTHONHOME`, `PYTHONSTARTUP`, `PYTHONINSPECT`, `VIRTUAL_ENV`, `NODE_OPTIONS`, and
`NODE_PATH`. The same validation applies
to creation, CLI injection, and job declarations.

[Configuration](configuration.md#secrets) owns key setup, encryption, backup/restore,
and key recovery.
[Jobs](jobs.md#secrets) owns automatic injection through `JOB.md`.

## Jobs and runs

Jobs use `<workspace>:<job>` references, such as `team:digest`, throughout commands, runs,
and `ENSO_JOB`; [Workspaces](workspaces.md#ownership-in-020) owns their locations and identity.
Show, run, and `runs list --job` require a qualified reference; bare names are errors.
Job and run lists use the [selected workspace](#workspace-context-in-020), with
`--all-workspaces` for installation-wide history. `--job` further narrows that selection.

```text
enso job list [--workspace W] [--all-workspaces] [--json]
enso job create --name N [--provider P --model M --effort E | --command COMMAND] [--workspace W] [--schedule S] [--project KEY --stage NAME] [--concurrency-group GROUP --on-busy wait|skip [--max-wait SECONDS]] [--json]
enso job show WORKSPACE:JOB [--json]
enso job run WORKSPACE:JOB [--json]
enso runs list [--job WORKSPACE:JOB] [--workspace W] [--all-workspaces] [-n N] [--json]
enso runs show ID [--json]
```

`job create` needs `--name`, either an agent (`--provider --model --effort`) or a
`--command`, a workspace selected by `--workspace` or `ENSO_WORKSPACE`, and either `--schedule`
(five-field cron) or `--project KEY --stage NAME`, which make a [stage job](jobs.md#stage-jobs)
and leave `--schedule` optional. Command/integration stage bindings omit agent flags and
`--command`: their project owns execution. `--concurrency-group` requires `--on-busy wait`
or `--on-busy skip`; `--max-wait` is optional positive seconds for `wait` only. The file uses
the nested blocks documented in [Jobs](jobs.md#the-frontmatter).
It creates no job files when one of them is invalid. Like
the other job commands, it initializes the database before validating the job.
`job run --json` prints `{"ok", "status", "run_id", "output", "error", "exit_code",
"postrun_error", "session_id", "task"}` for an executed or skipped trigger (`task` is the
reference a [stage job](jobs.md#stage-jobs) claimed, else `null`) and exits 1 unless the final status is
`ok` or `no_work`. A failed postrun fills `postrun_error` and changes an otherwise `ok`,
`no_work`, or `skipped` result to `error`; primary executor/gate failures keep their status.
The executor/gate `exit_code` stays distinct from the hook's exit code. Plain output prints
the hook diagnostic on stderr. A per-job lock collision has `status: "skipped"` and
`run_id: null`; a skipped group admission has a run ID and runs its reaction hook. A `wait`
policy can keep the manual command open until admission or its configured deadline. Configuration,
database initialization, job validation, and lookup failures use the error object described
above. `JOB.md` can override the default two postrun follow-ups with `agent.max_followups`;
see [Jobs](jobs.md#postrun-scripts).

`job create`, `job show`, and parsed entries in `job list --json` include `ref`
(the qualified reference), `workspace`, and `dir_name` (the local name). Unparsed entries
carry `ref` and `problems`.

`runs list --json` returns the retained run rows, with qualified `job`, including final `session_id` and
`postrun_error` (null when absent), and `kind` (`agent`, `command`, or `integration`).
Non-agent rows have null provider, model and effort fields. `runs show --json` adds an ordered `attempts` array,
whose entries carry `number`, `status`, `exit_code`, `output`, `error`, `session_id`,
`duration_ms`, `postrun_exit_code`, `postrun_output`, and `postrun_error`. Execution attempts
start at 1; a reaction hook when no executor ran uses attempt 0. Plain `runs show` displays
these attempts too. Rows without recorded attempts have an empty array.

## Usage

Enso records what every agent turn consumed: scheduled and stage jobs, chat turns, and
heartbeat assessments. Each turn adds one row per model to a ledger in `enso.db`, with its
input, output, cache-read and cache-write tokens and the cost the provider's CLI reports.
The ledger is kept when old runs are pruned.

```text
enso usage [--by GROUP] [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--workspace W] [--json]
```

`--by` takes `workspace` (the default), `project`, `task`, `source` (`job`, `chat` or
`heartbeat`), `ref` (the job, conversation or heartbeat), `model` or `day`. `--since` and
`--until` are whole UTC days and both are included; without them every recorded turn counts.
`--json` prints `{"by", "since", "until", "totals"}`, where each total has `name`, `turns`,
the four token counts, `cost_usd` and `unpriced`.

The cost is the provider's estimate at its list prices. An agent on a subscription is not
billed by the token, so read the figure as a measure of work that compares workspaces and
projects, not as an invoice. Only Claude reports usage today. A Claude CLI too old to
report a turn's usage by model still has its tokens counted; those rows have no model or
price, `unpriced` counts them, and the text output marks the total with `*`. Turns that
ran before this version are not in the ledger.

## Tasks and projects

`enso workflow queue APP --workspace team --coding --json` shows the current
queue and the [last blocker review](coding-workflow.md#blocker-review).
Omit `--repair` for a read-only inspection.

`task add --route NAME` selects a declared path at intake; `--unique-ref KIND:VALUE` refuses
a second unfinished task for the same external item. `task stop REF --message TEXT` ends
the one run working on a task and leaves the task blocked. `task advance --output-file PATH`
submits a deliverable and can include a permitted `--route` decision. Human stages require
`--approve DIGEST` from `task show`; JSON exposes path, inputs, output revisions and pending
actions under `contract`. `workflow enable`, `adopt`, `reroute` and `resolve-event` are explicit
operator controls. See [Tasks](tasks.md#the-cli) for the complete command contract.

The `task`, `project`, and `workflow` command families, including their syntax, workspace
selection, JSON results, move guards, and recovery rules, are owned by [Tasks](tasks.md#the-cli).
Use runtime `--help` for the accepted options. [Configuration](configuration.md#projects)
owns the `PROJECT.md` format.

## Web

```text
enso web start [--port N] [--host H] [--foreground]
enso web stop|status
enso web install|uninstall
```

The viewer browses Enso and edits instructions and secrets. It has no authentication, so keep
it on localhost or a private network such as Tailscale; see [Web viewer](web.md#access). It is a
separate process from `serve`.
Without its user service, `start` runs the viewer in the background
(its output goes to `~/.enso/web.log`, its lock to `~/.enso/web.pid`), prints the URL
once it answers, and exits 0 saying `already running` when the same viewer is live;
`--foreground` runs it directly in the terminal. `stop` signals the live viewer and waits
for it; it says `not running` when there is nothing to stop. `status` prints one line and
exits 0 only while the viewer runs. For standalone and foreground starts, flags win over
`web.host` and `web.port`; a missing or invalid `config.json` falls back to
`127.0.0.1:8787` so the Health page can report it.
`install` writes and starts the optional viewer user service; `uninstall` stops it and
removes its unit while preserving the home and logs. With the service installed for
this home, `start` and `stop` control supervision, and bind flags require `--foreground`;
edit config and stop/start to change a supervised bind. Start/install need the `web`
extra; status/stop/uninstall work without it. Viewer lifecycle changes are refused while
a managed update is pending; retry afterward. See
[Web viewer](web.md) and [service installation](install.md#the-viewer).

## Messages

```text
enso message send TEXT|--file F|- [--to T] [--workspace W] [--action-key KEY] [--json]
enso message attach FILE [CAPTION] [--to T] [--workspace W] [--action-key KEY] [--json]
enso message list [--workspace W] [--all-workspaces] [-n N] [--json]
```

`message send` and `message attach` use explicit `--to` first, then the current beat's saved
notification destination/thread, then the conversation that started the current turn (from
`ENSO_ORIGIN_*`), then the first transport with a `notify`
target (Slack before Telegram). `--to` is `slack:C…`, `telegram:123`, or a bare id when one
transport is configured. An explicit target does not inherit the current Slack thread;
use `enso slack send -c C… -t TS` to target a particular thread.

Every CLI send or upload requires an existing workspace: `--workspace` overrides
`ENSO_WORKSPACE`, and neither being set is an error before connecting or sending. This
selects the new outbox record's owner; it does not select a channel, change a binding,
or move the calling job, beat, or chat. To send context for another workspace to a different
chat, supply both `--workspace` and `--to` (or Slack's `--channel`). Runner-generated job
and Heartbeat alerts use their recorded owner's workspace.

Native sends and uploads do not use bindings to authorize or select a destination. A binding
that names a missing workspace remains a `config check` problem but does not block a send
owned by another existing workspace; all other configuration validation still applies.

Native sends and uploads require a stable `--action-key` inside a heartbeat run, and reject
that flag outside one. They reserve the action before connecting and record the result and
receipt automatically; do not also reserve it with `heartbeat action`. Repeated succeeded,
pending, or uncertain keys are refused with a history lookup. A heartbeat gate cannot send
messages. An unusable saved beat destination fails clearly instead of falling back elsewhere.
See [Heartbeat](heartbeat.md) for handling uncertainty and other external actions.

Text comes from exactly one of the argument, `--file`, or stdin (`-`); files and stdin
avoid having to shell-quote the message body.

Every out-of-band send is recorded with its workspace, including failed sends. Within
that workspace, a DM or Telegram chat hears sends to that chat. A channel thread hears
sends to the channel itself and to that thread. Rows the turn's own agent sent in its
workspace are retired when the turn ends. Explicit sends owned by another workspace
remain unread for that workspace.

Each chat turn includes the newest successful unread sends that fit in 32 KiB of
`[Background messages]` (at most 64 sends), displayed oldest first. Earlier rows wait
for later turns. If the newest send alone exceeds the budget, the prompt shows a marked
excerpt. The complete text stays in `enso message list --json`. These limits apply only
to background messages. Enso marks the included rows consumed on the first valid
non-error provider event. A failed launch leaves them available for another turn.

Changing a binding never reassigns outbox records. For example, after a chat changes from
`work` to `personal`, unread `work` messages wait until that chat uses `work` again. A queued
turn still uses its workspace from arrival. Session reset does not delete or consume the
outbox. `message list --json` includes `workspace` alongside the source, destination, send
status, and consumption timestamp.

## Slack

```text
enso slack send   -c C [-t TS] (TEXT | --file F | - | --rich F) [--workspace W] [--action-key KEY] [--json]
enso slack upload -c C [-t TS] FILE [--caption TEXT] [--workspace W] [--action-key KEY] [--json]
enso slack edit   -c C --ts TS (TEXT | --file F | -) [--json]
enso slack delete -c C --ts TS [--json]
enso slack react  -c C --ts TS EMOJI [--json]
enso slack unreact -c C --ts TS EMOJI [--json]
enso slack thread C TS [-n N] [--all] [--json]
enso slack history C [--since 24h] [-n N] [--all] [--json]
enso slack lookup-user Q | lookup-channel Q | whois U | open-dm U|Q | refresh [--users|--channels] [--json]
enso telegram send TEXT|--file F|- [--to CHAT] [--workspace W] [--action-key KEY] [--json]
enso telegram attach FILE [CAPTION] [--to CHAT] [--workspace W] [--action-key KEY] [--json]
```

`--rich F` posts a `enso-message` envelope file (fenced or bare JSON) as native blocks.
Plain Slack replies, sends, edits, and rich-message fallbacks translate ordinary Markdown: web,
email, and Slack deep links stay clickable, while other link targets become inline code. A reply
or send whose fenced code block names a language Slack highlights is posted as a native Markdown
block instead, so the code is highlighted; edits and unlabelled fences keep the plain
translation.
Reads print `time  name (id)  ts=…` headers with names from the directory cache; `--all`
keeps joins, pins, and other lifecycle noise. It does not remove the result limit:
`thread` defaults to the root plus the latest 99 replies, and `-n 0` includes the whole
thread; `history` requests at most 20 recent top-level messages by default, with no time
cutoff unless `--since` is given. Both display oldest first. There is no search: Slack's
`search.messages` accepts only user tokens, and Enso holds a bot token.

### The message write contract

On success, a `message`, `slack`, or `telegram` write run with `--json` prints one object
and exits 0:

```json
{"ok": true, "transport": "slack", "channel": "C…", "ts": "1725…", "thread_ts": null,
 "permalink": "https://…"}
```

Telegram writes carry `chat_id` and `message_id` instead. An upload has no message `ts`: it
returns `"ts": null` and `"file": "F…"`. `edit`, `delete`, and `react` return `ok`,
`transport`, `channel`, `ts` (and `reaction`); `open-dm` returns `user` and `channel`;
`refresh` returns the `users` and `channels` counts. A failed write prints
`{"ok": false, "error": "…"}` and exits 1; Slack API failures use Slack's own error code
when available. This also covers configuration, database initialization, and
transport-loading failures before a write starts. Without `--json`, successful writes print
non-empty result fields other than `ok` as `key=value` pairs on one line.

```bash
TS=$(enso slack send -c C… "Starting" --json | jq -r .ts)
enso slack send -c C… -t "$TS" "Done"
```

## Tables

```text
enso table list [--json]
enso table register NAME --description D [--name N] [--json]
enso table schema NAME [--json]
```

Registers an existing ordinary table in `enso.db` so agents can find it with `table list`.
Re-registering it updates its description and display name; it does not change the schema.
`schema` prints columns, constraints, indexes, and the CREATE statement. Names beginning
`_enso_` or `sqlite_`, and Enso's own tables, are reserved.

## Environment for agents

Lifecycle scripts below include setup, teardown, and after-transition hooks.

| Variable | Set for | Value |
| --- | --- | --- |
| `ENSO_HOME` | everything | The home directory |
| `ENSO_WORKSPACE` | Enso-launched chat agents, jobs, and beats | The workspace name; the provider's cwd is its directory |
| `ENSO_ORIGIN_TRANSPORT` | chat turns | `slack` or `telegram` |
| `ENSO_ORIGIN_USER_ID` / `_USER_NAME` | chat turns | Who sent the message |
| `ENSO_ORIGIN_CHANNEL` / `_CHANNEL_NAME` | chat turns | Where it came from (`dm` for direct messages) |
| `ENSO_ORIGIN_THREAD_TS` | chat turns | The Slack thread, when there is one |
| `ENSO_JOB` | jobs | Qualified job reference, such as `team:digest` |
| `ENSO_RUN_ID` | jobs, workflow checks, lifecycle scripts | Job/check run ID; lifecycle scripts use the associated run or an empty value for operator actions |
| `ENSO_TASK` | stage execution, checks, lifecycle scripts | The reference of the task claimed for this run, such as `EN-041` |
| `ENSO_TASK_DIR` | worktree stages, checks, lifecycle scripts | Recorded worktree; empty in checks/scripts without one. Providers still start in the workspace. |
| `ENSO_PROJECT_REPO` | repo stage execution, checks, lifecycle scripts | Regular repository path; empty in checks/scripts without a repo |
| `ENSO_REPO` / `ENSO_WORKTREE` | setup and teardown | Aliases of `ENSO_PROJECT_REPO` / `ENSO_TASK_DIR` |
| `ENSO_EVENT` | setup and teardown | `setup` or `teardown` |
| `ENSO_TRANSACTION_ID` / `ENSO_CANDIDATE` | workflow checks | Transaction and stable candidate being evaluated |
| `ENSO_EVENT_ID` | lifecycle scripts | Stable event identity; use for idempotency/deduplication |
| `ENSO_PROJECT` / `ENSO_FROM_STAGE` / `ENSO_TO_STAGE` | lifecycle scripts | Project and transition; setup/teardown use the current stage for both stage fields |
| `ENSO_MESSAGE` / `ENSO_BLOCK_KIND` | lifecycle scripts | The move's handoff or block reason, and for a block its kind: `decision`, `approval`, `failure`, or `stopped` |
| `ENSO_TASK_TITLE` | lifecycle scripts | The task's title (untrusted text) |
| `ENSO_BRANCH` / `ENSO_BASE` | lifecycle scripts | Recorded task branch and target |
| `ENSO_ATTEMPT` | workflow checks and lifecycle scripts | Current verification or delivery attempt |
| `ENSO_LIFECYCLE` | lifecycle scripts | Marks lifecycle execution; recursive task moves are refused |
| `ENSO_BEAT` | beat gates and runs | The beat reference, such as `HB-001` |
| `ENSO_BEAT_RUN_ID` | beat agent runs | This assessment's run ID |
| `ENSO_BEAT_CHECKPOINT` | beat gates and runs | The saved source checkpoint as a JSON object |
| `ENSO_RUN_STATUS` / `_EXIT_CODE` / `_DURATION_MS` | postrun only | Current outcome and cumulative elapsed time before this hook; the row is still running |
| `ENSO_RUN_ATTEMPT` / `_FOLLOWUPS_REMAINING` | postrun only | Current execution attempt (0 when none ran) and remaining agent follow-ups |

Chat-origin variables are empty when unknown. The job runner does not populate or clear
origin variables: normal scheduled runs have none, while a manual `job run` launched
inside a chat turn inherits the caller's origin and can use it for untargeted sends.
A chat turn also opens its prompt with the origin block stating the same platform, sender,
location, and thread in words; see [Concepts § Chat origin](concepts.md#chat-origin).
The block is what the model reads, and these variables are what a command it runs reads.
A stage job does the same with the [Task block](tasks.md#the-task-block) and `ENSO_TASK`;
`ENSO_JOB` and `ENSO_RUN_ID` are also how `enso task` knows it is acting for a run.

Heartbeat runs, project lifecycle scripts, and the updater's own notifications clear
inherited job, task, run, beat, and chat-origin variables before starting a child, so the
child reports as its own source rather than the caller's. Heartbeat's background context comes from the saved beat; a
prior conversation is not presented as a new incoming message.
