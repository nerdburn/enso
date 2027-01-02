# Coding workflow settings

The optional coding preset connects a Lore board to a Git checkout, stage jobs
and Slack. Goals rank eligible work. Dispatch admits tickets. Enso owns the
task, checks, approval and merge. An agent without a coding project can run
the same Enso version without these tools.

## Where to configure it

| Location | What it controls |
| --- | --- |
| Operator fleet directory | [Release, alias, project pin, drift and rollback](fleet.md#versioned-project-workflows). A release ships reviewed scripts. |
| Private agent configuration | The coding preset reads the settings below and renders the project, jobs and workflow.env. Keep this file out of Git. Use the project's own workspace and Enso home. |
| Project directory | PROJECT.md controls workflow stages and checks. workflow.env supplies the scripts. A render can replace both, so keep overrides in the private source configuration. |
| Enso configuration | Use [configuration commands](configuration.md) for native settings. The uppercase preset variables below belong to the coding integration and are not Enso config keys. |

The standard scripts ship with Enso. Use
[`enso fleet prepare-coding`](fleet.md#versioned-project-workflows) to
create an immutable, local release from the installed CLI. The same scripts
serve web and mobile projects and every repository. Project differences
belong in the private Enso home. An operator preset can still install
dependencies and render the project and jobs. Check that it preserves the
managed scripts before using it on an enrolled project.

Keep `PROJECT.md`, `workflow.env`, jobs, credentials, worker launchers and
the installed Lore CLI integration separate from the script release.
Export script settings in the project’s private `workflow.env`. Keep a
matching private source copy if a preset regenerates it. Inspect changes
before rendering an existing project. Changed definitions can invalidate
accepted evidence. Check drift after a render and run `enso config check`
and `enso doctor --attention` in the intended home.

## Project and checks

| Private setting | Values and default |
| --- | --- |
| `ENSO_HOME`, `ENSO_BIN` | Home and launcher, normally `~/.enso` and `~/.local/bin/enso`. |
| `AGENT_NAME`, `CHANNEL_WORKSPACE`, `LORE_CONTEXT` | Agent name, existing workspace and board context. Required for coding. |
| `WORKFLOW_PROJECT`, `WORKFLOW_NAME` | A 2–10 character uppercase key beginning with a letter, followed by letters or digits. An unset key skips setup. Display name defaults to the title-cased key. |
| `WORKFLOW_PROFILE_DIR` | Optional absolute directory of an adopted profile. Verify existing definitions against it instead of rendering. |
| `WORKFLOW_REPO`, `WORKFLOW_REPO_DIR`, `WORKFLOW_BASE` | Required owner/repo, checkout (default ~/apps/repo), and PR target (origin default, then main). |
| `WORKFLOW_AGENT`, `WORKFLOW_REVIEW_AGENT` | provider/model/effort. Default claude/opus/high with model and effort from `DEFAULT_MODEL` and `DEFAULT_EFFORT` when set. Review inherits the stage agent. |
| `WORKFLOW_SETUP`, `WORKFLOW_CHECKS` | Setup defaults to `npm ci`. Checks use one `name: command` per line. Defaults are lint via `npm run lint` and tests via `npm test`. Remote build checks run in the sandbox. |
| `WORKFLOW_CHECK_TIMEOUT`, `WORKFLOW_CI_WAIT` | Seconds per check (1200) and waiting for PR CI (2700). |
| `WORKFLOW_QA_PLATFORM`, `WORKFLOW_QA_LOCAL` | Platform web (default), ios or [shopify](#shopify-themes). Local QA off (default) or fallback for an unusable preview. |
| `WORKFLOW_SHARED_CI` | shadow observes common failures (default), on coordinates one repair, off skips. |

In PROJECT.md, `protect_tests` defaults to true. False allows ordinary test
changes through normal review. Required checks and explicitly protected paths
still apply. Native `jobs.mute_alerts` defaults to an empty list and
`heartbeat.thread_diagnostics` defaults to true. See [native settings](configuration.md)
before retiring local startup overrides.

## Hosted merge and project policy

Set the integration branch explicitly, usually `WORKFLOW_BASE=develop`.
Use a separate release PR for production. The ticket workflow never
applies production migrations and never filters a named CI status.
Branch protection should require current checks at GitHub too. The
final API call pins the PR head, but the base can advance after the
last branch read.

| Exported script setting | Values and default |
| --- | --- |
| `WORKFLOW_MERGE_REFRESH` | `on` (default) integrates a clean base update at Merge on the short route. `off` returns a behind branch to Build. |
| `WORKFLOW_MERGE_REFRESHES` | Maximum refreshes per run, 1–9, default 4. At the limit, the task blocks for a retry without consuming another Build return. |
| `WORKFLOW_SETTINGS_REVIEW` | `review` (default) preserves a protected-file escalation. `auto` accepts a reviewer's escalation only for verified settings-only edits listed below. |
| `WORKFLOW_CLIENT_TEAM`, `WORKFLOW_CLIENT_PREVIEWS` | Unset by default. For protected Vercel previews set a team slug and JSON mapping alias prefixes to pairs of project ID and path, for example `{"example-web":["prj_example","/member"]}`. Use only for projects authorized to create shareable links. |
| `WORKFLOW_RELEASE_STATUS` | `off` by default. `on` runs the trusted project-local `main-merge-check` during maintenance for sites that report a separate release check. The helper must already be installed. It never runs in the ticket merge step. |

Refresh requires Git 2.38 or later with `git merge-tree --write-tree`.
Enso checks the saved PR, branch, clean checkout, current GitHub head and
base tip. It creates a two-parent commit and pushes with a lease on the
previously published head. It retains the reviewed SHA as `reviewed_head`
and records the new commit as `head`. Isolated databases are prepared
before the push and their deployments verified afterwards. A fresh CI
wait applies to each new head. All reported checks and statuses must
finish without failure and at least one check run must succeed.
Conflicts return to Build. CI failures use shared incident handling
where configured. A changed remote head, failed push or unavailable
preview blocks for investigation.

The full signoff path and native iOS evidence require a new review for a
new head. They return to Build if behind. A merge hold in the brief,
an extension refusal or a human approval on an earlier head cannot be
overridden by enabling refresh.

The optional settings policy covers `package.json`, `package-lock.json`,
`pnpm-lock.yaml`, `yarn.lock`, `tsconfig.json`, `tsconfig.*.json`,
`.eslintrc`, `.prettierrc` and Vite, Vitest, Jest, ESLint or Prettier
`.config` files with JS or TS extensions. It records the reviewer's
reason. Other protected paths, mixed protected lists, files under
`.github`, unverified lists and oversized diffs receive normal review.

## Review iOS evidence

For a targeted simulator run, a QA operator can compare a GitHub Actions
artifact against the approved brief. Run this on the manager, outside the
candidate checkout, with an authenticated `gh` CLI that can read the pull
request, repository contents, Actions jobs and artifacts on GitHub.com.

```sh
enso workflow ios-evidence ~/private/qa/brief.json --run 42 --attempt 2 --json
```

This command is read-only. It never starts CI, resumes a task, changes
signoff or authorizes a merge. Use it during supervised trials before
[enabling the project gate](#require-ios-evidence).
A reviewer must inspect the actual assertions, synthetic staging data and
sanitized screenshots. Verify hardware behavior separately and require the
full regression suite on the final candidate before integration.

### Check a PR before starting QA

Use the optional preflight to see whether a candidate has evidence to
inspect. It needs the repository, PR number, top-level workflow filename
and exact job and test step names. It works before a brief is available.

```sh
enso workflow ios-preflight example/mobile 18 --workflow native.yml \
  --job Simulator --step Journeys --require-env APP_MODE --json
```

The command checks for the same workflow file on the current target branch
and the open PR head. It finds the highest numbered push or manual run of
that workflow on the exact head. A completed run must have the named job,
test step and matching unexpired artifact metadata. If a job fails but
produces evidence, inspect the failure. A rerun or push during the final
check invalidates the result.

Repeat `--require-env NAME` for each nonempty workflow or job environment
declaration to check. By default Enso skips this check. It reads the
candidate YAML without running it or printing values. A declaration can
reference an unset secret. Check the effective staging endpoint in the
built app. Step-only exports, dynamic job names, YAML aliases and files
larger than 128 KiB require manual inspection.

The JSON result has `status` and `issues`, plus `head`, `base`, `run` and
`attempt` when known. `untested` means no matching run, `pending` means
the run is unfinished, and `blocked` indicates a missing prerequisite or
an unreadable result. Only `available` exits 0. It means artifact metadata
is available for inspection. If only a `pull_request` run exists for the
specified PR, preflight returns `blocked` with a diagnostic `pr_run_url`.
GitHub can associate the head SHA with a run that checked out a synthetic
merge. Use a push or manual dispatch on the reviewed head for evidence.
Read `conclusion` for `success` or
`unsuccessful`. Preflight never downloads the archive or grants acceptance.
Use the returned run and attempt with `ios-evidence` and an independently
reviewed brief to check the actual evidence.

### Reviewed inputs

Keep the brief outside the candidate checkout. Take the repository, PR
number and full head SHA from Publish. Use the Git **blob** SHA of the
reviewed workflow file from a trusted revision. For example, run
`git rev-parse 'APPROVED_COMMIT:.github/workflows/native.yml'` in a trusted
clone after reviewing the job, dependencies and report producer. Do not
adopt a new digest from an unreviewed PR. The producer must be isolated
from candidate code and credentials. The checker cannot establish whether
a test made a truthful assertion or a screenshot shows the right screen.

The following private brief illustrates the required fields. Replace the
sample IDs, digests, fixture version and exact job and test step names.

```json
{
  "repo": "example/mobile", "pr": 18, "task": "APP-8",
  "head": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "workflow": "native.yml",
  "workflow_blob": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "job": "Simulator", "step": "Journeys",
  "mode": "bundled", "app_id": "example.test", "fixture": "seed-v1",
  "cases": {"login": ["signed-in"], "open": ["target", "back"]}
}
```

Use `bundled` for an app with JavaScript bundled from the candidate and
`native` for a native app without JavaScript. Development clients and OTA
updates are outside this pilot. Each journey has a nonempty list of unique
assertion IDs. Use letters, digits, dots, hyphens and underscores for IDs,
starting with a letter or digit, up to 128 characters. The same rules apply
to task, app and fixture IDs. Use a top-level workflow filename ending in
`.yml` or `.yaml` with letters, digits, underscores or hyphens in its stem.

### Evidence from the Mac job

Use a same-repository push or manual dispatch on the published PR head.
The reviewed job must record the actual checkout, capture a sanitized
final screenshot per journey, and publish one private ZIP artifact named
`enso-ios-RUN_ID-ATTEMPT-JOB_ID`. Use numeric GitHub IDs, including the
job ID for that attempt. For the example run and job 81, the artifact is
`enso-ios-42-2-81`. Include `login.png`, `open.png` and this `report.json`
at the archive root. Save only synthetic test results with no credentials,
personal data or direct download URLs. Start with seven-day retention.

```json
{
  "repo": "example/mobile", "pr": 18, "task": "APP-8",
  "checkout_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "js_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "run_id": 42, "attempt": 2, "job_id": 81,
  "mode": "bundled", "app_id": "example.test", "fixture": "seed-v1",
  "device": "iPhone simulator", "os": "18", "xcode": "16",
  "configuration": "Release", "runner": "hosted Mac", "cache": "cold",
  "cases": {
    "login": {"signed-in": "passed"},
    "open": {"target": "passed", "back": "passed"}
  }
}
```

The bundled app must report the loaded `js_sha`. Omit it for native apps.
Report exactly the reviewed journeys and assertions as `passed` or `failed`.
Collect evidence even if a test fails. Keep the brief and report each
within 128 KiB, each screenshot within 8 MiB and both the total uncompressed
screenshot size and the ZIP within 32 MiB.

### Interpret the result

Enso checks the open PR, latest attempt of the specified run, workflow
blob, named job and step, and the [GitHub artifact digest and expiry](https://docs.github.com/en/rest/actions/artifacts).
It reads the report and checks PNG file boundaries in memory. It rechecks
the run attempt and PR head after download. GitHub listings over 100 jobs
or artifacts are unsupported. Review the run link before taking action.

| Status | Meaning and next action |
| --- | --- |
| `review` | Evidence is ready for human inspection. Check the images and observations against the brief. |
| `failed` | The report names failed journeys. Reproduce the issue and distinguish an app defect from a fixture problem. |
| `pending` | The run has not finished. Check again later without occupying a worker. |
| `blocked` | Proof is incomplete, stale, inaccessible or inconsistent. Resolve the indicated issue before retrying. |

Only `review` exits 0. The other statuses exit 1. With `--json`, the result
includes `status` and either a safe `reason` for a block or `task`, `head`
and the GitHub attempt `url`. The `journeys` array contains all cases for
review or just the failures. Any head change needs a fresh brief and proof.

### Check native readiness

Run this read-only check from the host that will retrieve the artifacts,
using its own GitHub access. The command accepts one repository at a time.
It does not SSH to a VM or affect fleet health.

```sh
enso fleet ios-readiness example/mobile --base develop --workflow native.yml \
  --workflow-blob bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb \
  --job Simulator --step Journeys --json
```

Enso compares the workflow on the current branch tip to the approved Git
blob. It checks the newest push or dispatch on that branch and commit.
A recent passing run must expose a downloadable, unexpired archive with
a matching digest, run, attempt, job, checkout, passing assertions and PNGs.
Only `ready` exits 0. `untested` means no matching run or a baseline older
than seven days. `pending` means unfinished. `blocked` indicates a failed
check or unavailable prerequisite. This tests the infrastructure. Only
the reviewed task brief can establish which assertions the change needs.

## Require iOS evidence

Leave `ios_qa` absent for manual observation and web projects. After a
supervised baseline and a known failure, set `ios_qa: example/mobile` in
the dedicated mobile project's private `PROJECT.md`. The value is the
GitHub.com owner and repository. Every task in this project needs iOS
proof. Keep linked web work and its disposition separate. Changing
`WORKFLOW_QA_PLATFORM` alone leaves the gate off.

Use workflow 2 with a Git checkout, explicit local `base` and a `full` path
ending in `build → review → publish → qa → route → signoff → merge`.
An optional `short` path can omit signoff. Use worktrees for Build,
Review, Publish, QA and Merge. Publish and Merge must be trusted command
stages. QA returns to Build. Route must allow `full`, and the human
Signoff stage must require the accepted `qa` output. Enso forces `full`
at Route even if the signoff script selects `short` or its mode is off.
Check the rendered project and jobs after each workflow pin change.

Keep the manager's reviewed brief at
`$ENSO_HOME/ios/WORKSPACE/PROJECT/TASK.json`, for example
`$ENSO_HOME/ios/default/APP/APP-8.json`. Use a regular file owned by the
manager with mode 0600. Keep this directory outside all checkouts and
worker mounts. Agree on cases, synthetic data, hardware needs and expected
outcomes during planning. After Publish, bind the reviewed cases to the
PR and full commit before QA runs. Add these fields to the
[reviewed inputs](#reviewed-inputs).

```json
{
  "hardware_required": false,
  "merge_allowed": true,
  "regression": {
    "job": "Regression", "step": "Run suite",
    "cases": {"login": ["signed-in"], "open": ["target", "back"], "settings": ["saved"]}
  }
}
```

Set `merge_allowed` to false for previews and merge holds. Hardware-required
work pauses for manual verification. Both booleans are required. Regression
uses a distinct job in the same workflow and attempt with its own complete
case list and archive. Both reports use the same app, mode and fixture.
Keep device, OS, Xcode, configuration, runner and cache labels within 100
ASCII letters, digits, spaces or `._()+:/-`. Use a reviewed producer that
isolates tests from candidate writes and emits only sanitized screenshots
of synthetic data. Enso checks file boundaries and metadata. It cannot
detect private information in an image or independently prove its contents.

### Admission and recovery

1. The manager matches accepted Build, Review and Publish commits to the
   clean worktree, task description, reviewed brief and publisher's
   `state/TASK.json` beside `PROJECT.md`. The publisher must save `pr`
   (full GitHub URL) and `head` and include `Pull request: URL` and
   `Head: SHA` lines in its accepted output. The PR must be open on the
   configured base. Use a push or dispatch on the actual head.
2. A pending job releases the claim without starting a worker. The scheduler
   skips it for 90 seconds, including after a manager restart. The next
   eligible tick checks GitHub again. A two-hour wait on the same head,
   run and attempt needs operator review. The first GitHub access failure
   or failed job with no steps alerts the operator. Further probes defer
   during the outage. A verified result clears the shared hold.
3. A finished targeted job can reach QA while regression continues.
   `ENSO_IOS_EVIDENCE_DIR` points to a temporary private directory on the
   manager containing `results.json` and one `JOURNEY.png` per case. A
   remote launcher must copy only those files to a private worker directory
   and remap the variable. Never forward credentials or the manager home.
   Block QA if the worker cannot inspect them. The manager removes the
   directory when stage ownership ends. Retain the GitHub artifacts for
   seven days. Return app failures to Build with reproduction steps.
   Missing proof blocks work. Recheck the evidence before QA advances.
4. The approver sees the QA decision and run link. Merge admission checks
   the approved QA revision, live head, exact attempt, targeted archive
   digest and passing full regression. The pinned merge script must retain
   ordinary CI, base freshness, preview holds, the synchronous
   `before-merge` event after CI and GitHub's head-match condition.
   Use the same Enso runtime for the job and event. Preserve the manager's
   `ENSO_IOS_MERGE` run ID through that call. Enso creates the home
   extensions directory if needed so the hosted script emits the event.
   The event rechecks proof immediately before the merge request.
5. A new head requires fresh Build, Review and Publish. A changed brief,
   new attempt or expired evidence needs fresh QA and approval. Correct
   missing access or proof before resuming a blocked task at the interrupted
   stage. Existing blocks stay put until explicitly recovered. To roll back,
   pause intake and return to supervised evidence review before removing
   the project setting. Keep native verification required during rollback.

### Pilot checklist

- Use a disposable branch with synthetic fixtures. Confirm a passing journey
  and a known failing assertion. Try a missing journey, an old head and
  unavailable runner access. Only the real assertion failure should go to
  QA for diagnosis. Rerun the workflow during signoff and verify that
  the original approval cannot authorize the new attempt.
- On the manager, check the rendered stages and the private launcher.
  Confirm the worker can see its screenshots and cannot read the brief
  or publisher credentials. Exercise a preview hold and the final
  `before-merge` refusal on a disposable PR before enabling real merges.
- GitHub schedules Mac jobs independently. Enso reads existing runs and
  never dispatches or cancels them. Start with one Mac job at a time per
  client. Queue distinct PRs and cancel only superseded heads on the same
  branch. Keep existing required checks running throughout the trial.
- Keep a private record of queue time, build and test durations, retries,
  fixture failures, manual interventions and total cost per accepted head.
  Review ten candidates before changing capacity or providers. For comparisons
  use the same reviewed commit, test cases, fixtures, Xcode, OS and device.
- For hardware checks record the signed build, exact commit, device, OS
  and observed results against the brief. Keep distribution under separate
  release approval. A simulator result cannot clear a hardware hold.

## Coding preset readiness

The companion coding preset reads these operator settings for
`enso fleet status NAME`. Each setting can override a shared default.
They select evidence for readiness. They do not provision a database,
grant access, register a workflow or change which pull requests may merge.

| Setting | Values and default |
| --- | --- |
| `FLEET_GITHUB_USER` | Expected GitHub login for the publisher and full-access chat workspace. Default inputagents. |
| `FLEET_VERCEL_USER`, `FLEET_VERCEL_PROJECT` | Expected CLI account and project. Use the operator account and an existing team/project, linked (default) to verify the checkout's current link or off when unused. |
| `FLEET_NEON_ENV`, `FLEET_NEON_VARIABLE` | auto (default) checks development then preview for a readable, project-wide connection. Select development or preview and a variable name to narrow discovery. isolated checks the linked preview helper and private Neon manager's role privileges. It ignores the variable override. off means no Neon integration. |
| `FLEET_CI_WORKFLOW` | auto (default) discovers a supported GitHub Actions workflow. Select a filename or enso to check the latest accepted Enso build against the current repository, base and required checks. |
| `FLEET_MIGRATION_WORKFLOW` | auto (default) discovers migration steps in Actions. Accepts an explicit workflow filename, off for projects without migrations or a quoted `status:CONTEXT` for an enforced GitHub commit status. |

Actions discovery reads workflow files from the configured integration base.
A separate production branch can keep its own release checks.

Enso build evidence applies only to Enso-run work. The status option checks
strict branch rules and the exact status on the merged PR head for the current
base tip. Both require existing evidence. Neither starts a build, publishes
a status or checks the current production database. Configure separate
repository CI when changes outside Enso also need automated tests.

## Shopify themes

Use the [Shopify project template](creation.md#shopify-theme-projects) for a
root-level theme repository. The shared pipeline runs
`shopify theme check --fail-level error` at Build. Install Shopify CLI
(tested with 5.2.9) on the orchestrator and wherever this check runs.
Install Playwright in QA. Workers need the preview URL and theme ID only.
Keep the Theme Access token on the orchestrator, preferably in the project
directory beside `workflow.env` as `shopify.token`, an owner-only regular
file (mode 600). This overrides `SHOPIFY_CLI_THEME_TOKEN` in the process
environment. The CLI probe needs access to the same token as the service.
Do not pass it to workers or include it in the workflow package.

### Prepare the repository

Run the starter from a trusted operator machine with GitHub CLI access
and Shopify CLI available. The first command uses a temporary clone and
prints the proposed files and baseline. The second explicitly pushes
`enso/shopify-starter` and opens one PR if files are missing.

```sh
enso workflow shopify-starter example/storefront --base main --json
enso workflow shopify-starter example/storefront --base main --open-pr
```

The default base is `main`. Existing files stay intact. The starter adds
missing `.shopifyignore`, `.github/workflows/theme-check.yml` and
`.theme-check.yml`. It ignores stock errors by rule and file, which can
also hide future occurrences of that rule in the same file. Review each
exception before merging. The starter reruns Theme Check before pushing.
Require the check on the base branch in GitHub.

### Connect and verify the store

The owner connects the intended branch in the
[Shopify GitHub integration](https://shopify.dev/docs/storefronts/themes/tools/github)
and publishes that connected theme once. Merging to that branch can now
update the live storefront. Shopify synchronizes editor changes back to Git.
Enso never runs a live-theme push or publish. Keep pickup paused until the
owner confirms this connection, checks are green and a preview has been tested.

Run either check after fetching the remote base into the project checkout.

```sh
enso fleet shopify-readiness iris --project SHOP --json
# Or on the target, from the installed project directory
./lore-bridge.sh shopify-readiness
```

The probe lists themes and pulls the current live theme into temporary
storage. It compares theme files against the remote base commit, allowing
differences only in `config/settings_data.json` and direct `templates/*.json`.
It checks the presence of the CI workflow, the owner confirmation and both
[theme limits](https://help.shopify.com/en/manual/online-store/themes/adding-themes).
A nonzero exit means at least one check failed. Matching files alone cannot
prove the Shopify app is connected. Dispatch rechecks access and slots before
admission and continues servicing existing claims when full.

### Adopt on an existing coding project

Pause pickup, drain running stages and save the previous project, jobs,
settings and script pin. Upgrade just the project's
[standard script package](fleet.md#versioned-project-workflows). Preserve
the existing repository, branch, board, routing and approval policy. Use
the following exports in the private project settings, with your own store.
New installations render them from the template.

```sh
export WORKFLOW_QA_PLATFORM=shopify SHOPIFY_FLAG_STORE=example.myshopify.com
export WORKFLOW_SETUP=true WORKFLOW_CHECKS='theme-check: shopify theme check --fail-level error'
export WORKFLOW_PREVIEW_DB=off WORKFLOW_MERGE_REFRESH=off
export FLEET_CI_WORKFLOW=theme-check.yml FLEET_VERCEL_PROJECT=off
export FLEET_NEON_ENV=off FLEET_MIGRATION_WORKFLOW=off
export WORKFLOW_SHOPIFY_PREVIEW_LIMIT=5 WORKFLOW_SHOPIFY_THEME_LIMIT=20
export WORKFLOW_SHOPIFY_CLIENT_PREVIEW=off WORKFLOW_SHOPIFY_GITHUB=off
```

Verify setup and the Build check in `PROJECT.md`. Set the QA job's platform
instructions from `enso workflow asset qa-shopify.md`, removing any Vercel
discovery instructions. Require all workers to leave store operations to
the orchestrator. Set `WORKFLOW_SHOPIFY_GITHUB=on` only after confirming the
connection. Run readiness, then pilot one reviewed task. Keep maintenance
enabled independently of dispatch. To roll back, pause again, clean up
owned previews for closed PRs and restore the prior pin, settings and jobs.

### Preview lifecycle

Publish checks the PR repository, branch, base and exact commit, then
uploads tracked theme files to a new unpublished `enso/TASK-123` theme.
The PR comment and stage output include the ID and URL. Use a private
repository when preview links are confidential. QA verifies the actual
theme ID and role in a clean browser with cookies enabled. **Previews
share live products, customer data and checkout.** Never submit a form,
place an order or use a customer account. Escalate password walls and
external app or checkout behavior. Test access in a client-equivalent
browser before enabling `WORKFLOW_SHOPIFY_CLIENT_PREVIEW=on`. Otherwise
signoff links to the PR. A changed base requires fresh Build and QA.

The orchestrator records ownership under `state/shopify/STORE/`. Revisions
reuse the recorded numeric ID. Verified merges trigger cleanup. Maintenance
also checks closed or merged PRs. A matching name alone never authorizes
a write or deletion. Investigate renamed or orphaned previews manually,
including a crash before the first receipt. All `enso/` names count against
the preview cap. The per-store lock covers projects on the same host and
OS account. Assign one orchestrator per store to avoid competing writers.

## Preview databases

In the coding project, set `WORKFLOW_BASE=develop` for ticket PRs
and keep production on a separate branch such as `main`. A release PR
needs its own approval. Ticket merges never apply production migrations.

| Private setting | Values and default |
| --- | --- |
| `WORKFLOW_PREVIEW_DB` | `off` (default) skips database management. `shared` uses existing preview infrastructure. `isolated` provisions one database and login per ticket and a separate integration database. |
| `WORKFLOW_PREVIEW_PROFILE` | Required JSON object for isolated mode. Supply `repo`, `base`, Vercel `team` and `project` ID, branch `prefix` such as `agent/app`, private configuration `directory` name, dedicated Neon `host`, manager `role` and `setup` argument arrays. Optional `qa_email` and `qa_sql` create a synthetic login. Keep credentials out of the profile. |

Use a dedicated preview endpoint with a private manager URL at
`~/.config/enso-agent/<directory>/manager-url` (mode 600, directory 700).
The role ending in `_preview_manager` needs database and role creation.
Use `FLEET_NEON_ENV=isolated` for the read-only readiness probe.
Do not enable isolated mode over a shared Vercel Preview `DATABASE_URL`.
The provider currently supports a single Vercel project and variable.
Multi-service apps need coordinated branch routing and data setup first.

The shared `preview_db.py` runs on the orchestrator. The first setup command
installs dependencies without credentials. The remaining commands migrate
and seed the reviewed snapshot with only its preview database URL. Publish
waits for a ready deployment on the same branch and commit. Install the
matching worker launcher so sandbox QA receives its task's private
`~/enso-preview.json`. The database URL stays out of this handoff. Maintenance
refreshes the integration database and retries cleanup for merged tickets.
A fleet script upgrade alone does not provision access or replace launchers.

## Admission and goals

| Private setting | Values and default |
| --- | --- |
| `WORKFLOW_AUTO_PICKUP` | Preset activation. keep-dispatch (default) enables stages and retains dispatch, preserve retains activation, on enables admission after readiness checks, off disables admission while accepted work can finish. |
| `WORKFLOW_PICK` | off (default) leaves selection to the queue. shadow suggests a candidate. on fills an empty eligible queue using current goals. Enabling stages alone never enables the picker. |
| `LORE_PROJECT`, `LORE_ASSIGNEE`, `LORE_HOLDER` | Board defaults to the context without lore-, assignee to agent name and claim holder to enso: followed by the lowercased agent name. |
| `LORE_QUEUE_LABEL` | Defaults to up-next, or up-next- plus the lowercased key with a sibling note. Explicit empty selects legacy assignment where supported. The committed queue takes precedence over goal picks. |
| `WORKFLOW_SIBLING_NOTE`, `WORKFLOW_PICK_ROUTES` | Optional ownership guidance and JSON routing map. Each repository key maps to an object with assignee and about. An optional both key names the lead repository. |
| `WORKFLOW_DISPATCH_SCHEDULE`, `LORE_MAX_NEW` | Dispatch and maintenance cron (every five minutes). New admissions per tick default to one. Zero pauses new admissions. |
| `WORKFLOW_WIP_LIMIT`, `WORKFLOW_PICK_WAITING_MAX` | Active limit 6. Committed queues default to a limit of 3 waiting for signoff or human decisions. Technical failures do not count. Use a nonnegative integer or off for the waiting limit. Zero stops admission. |
| `WORKFLOW_MAX_CONCURRENCY` | Simultaneous project stage runs, default 9. Separate from the number of tickets in flight. |
| `WORKFLOW_MERGED_TICKETS` | on (fresh render default) closes eligible tickets merged outside the workflow. shadow reports candidates. off skips reconciliation. |
| `LORE_BRIDGE_REF` | Revision for the standalone bridge, default 2cdb7a8. Committed queues use the matching installed Lore CLI and queue bridge. |

Automatic closure checks the configured base for recently merged pull requests.
A closing keyword with a ticket key or a matching branch name is strong
evidence. A mention alone, a later revert or a subsequent reopening keeps
the ticket open. Review tickets and this workflow's own claims follow their
existing paths. From the project directory, preview without writing or
sending notifications with the following Bash command.

```bash
( source ./workflow.env && MERGED_DRY=1 WORKFLOW_MERGED_TICKETS=on python3 merged_tickets.py )
```

When dispatch is disabled, the setting alone cannot schedule a check.
For closure without new intake, create a [standalone command job](jobs.md#workflow)
in the same workspace. Use the dispatch concurrency group, skip if busy and
run twice an hour. Replace APP with the actual project key.

```bash
cd ../../projects/APP && source ./workflow.env && python3 merged_tickets.py
```

Disable this extra job when dispatch resumes. Verify the first run in job
history and check fleet drift after changing job definitions.

The renderer supplies `ENSO_PROJECT`, `LORE_STATUS_MAP`, `LORE_BIN` and
`LORE_QUEUE_BRIDGE`. Advanced environment overrides for the scripts include
`LORE_MAX_IN_FLIGHT` (Lore guard, 50), `WORKFLOW_PICK_SCREEN` (10 candidates),
`WORKFLOW_MERGED_DAYS` (14 days) and `WORKFLOW_MERGED_EVERY` (1800 seconds).
Use an exported environment for these overrides. Check the rendered environment
before relying on them.

## Coding queue maintenance

Keep the same positive integer `WORKFLOW_WIP_LIMIT` in the exported environment
of both `<project>-lore-dispatch` and `<project>-lore-maintenance` jobs (lowercase
project key). Enso checks the owning job's limit again in the transaction that
creates or resumes active work, including a handoff resumed by rule approval.
If another job took the last slot or recovery reserved it, the command fails
without creating a task or recording the approval. Dispatch can release the new
Lore claim and maintenance can retry on a later tick. Existing unique references
still return the original task for reconciliation.

This guard applies to those two jobs. Direct operator actions and dependency
completion can still change the active count. A full queue keeps running its
existing work. It accepts new automated admissions once capacity returns.

With the project's exported workflow environment, inspect
`enso workflow queue APP --workspace team --coding --limit "$WORKFLOW_WIP_LIMIT"`.
Add `--repair` for one maintenance action. The
[core queue policy](tasks.md#queue-recovery) applies. The optional `--coding`
flag also recognizes older untagged operator requests from build, review and QA.
An explicit home check wins over `~/.config/enso-agent/recovery/WORKSPACE/PROJECT/KIND`
and the built-in worker checks. A failing override keeps the task blocked.
`WORKER_ACCESS=hold` or an inactive project pauses repair.

For a registered job in `~/.config/enso-agent/worker-jobs`, worker access uses
`~/.local/bin/enso-worker ls --probe`. With `WORKFLOW_SANDBOX_DB=postgres`,
QA database recovery checks the saved open PR against `WORKFLOW_REPO`,
`WORKFLOW_BASE` (defaults to project base) and local HEAD before and after
a sandbox check. The worker must connect to its loopback database and find
synthetic credentials in `ENSO_TEST_ACCOUNTS`, including an admin when requested.
This verifies local prerequisites only. Hosted access, real sign-in and application
behavior still need their own checks.

With no due prerequisite and spare capacity, coding maintenance allows one
extra retry per task for a failed build check or a QA or review return to build
that exhausted its budget. It resets the budget and resumes the interrupted
stage with feedback. Later attention flags, approval gates and signoff still apply.

Use [fleet preparation](fleet.md#preparing-a-queue-adapter) for existing private
scripts. `enso workflow asset queue-adapter` prints the compatibility script for
`queue_health.py`. Its counts and status operations read Enso directly. Repair
is for the operator or the project's active maintenance command
(`app-lore-maintenance` for APP). Enso verifies the run ID, workspace, job name
and command type against run history. Set `ENSO_BIN`, `ENSO_PROJECT`, `ENSO_WORKSPACE` and
`WORKFLOW_WIP_LIMIT` in the job environment.

`enso workflow asset worker-cli` prints the Python script for the sandbox's
`enso` executable. The worker manager supplies `WORKER_TURN_DIR` and sibling
`task-show.txt`, `task-show.json` and `workflow-show.json` snapshots. It must
validate and replay the resulting `calls.jsonl` on the host. A worker may pass
`--route` only for a listed `contract.choices` entry. The current route alone
grants no choice. Both asset commands accept `--json` for name and source.
Exporting either script leaves installed workers and projects unchanged.

## Questions and approvals

| Private setting | Values and default |
| --- | --- |
| `WORKFLOW_CHANNEL`, `WORKFLOW_APPROVERS` | Required Slack project channel ID and space-separated member IDs. Default destination and mentions for project questions. |
| `WORKFLOW_QUESTION_CHANNEL`, `WORKFLOW_QUESTION_MENTIONS` | Optional internal channel for PM, build and QA decisions. Mentions require a channel. Leaving mentions empty tags nobody there. Failed internal delivery never falls back to the project. |
| `WORKFLOW_APPROVER_LABEL`, `WORKFLOW_DELEGATES` | Optional prompt labels and delegated approval instructions. Labels default to formatted approver mentions. |
| `WORKFLOW_SIGNOFF_MODE` | material (default) asks about meaningful or uncertain impact. always asks on every passing change. off skips signoff. QA, required checks and explicit merge holds still apply. |
| `WORKFLOW_SIGNOFF_CHANNEL`, `WORKFLOW_SIGNOFF_MENTIONS` | Override signoff destination and mentions. Defaults to the project channel and approvers. Mentioning someone alone grants no approval authority. |
| `WORKFLOW_SOURCE_THREAD` | off (default) or on to reply in the ticket's original Slack thread when the destination channel matches. Internal and operator messages keep their separate routes. |

Use Slack channel IDs starting with C or G and member IDs starting with U or W.
The bot needs channel access and a binding for replies. Private configuration
overrides project defaults for signoff mode, channel and mentions. An explicit
project signoff approvers list replaces normal approvers and delegates for
signoff and supplies default mentions. Operator-only blocks stay with the operator.

```sh
WORKFLOW_PICK=on
WORKFLOW_QUESTION_CHANNEL=CINTERNAL
WORKFLOW_QUESTION_MENTIONS="UONE UTWO"
WORKFLOW_SIGNOFF_MODE=material
```

## Optional sandbox workers

| Private setting | Values and default |
| --- | --- |
| `WORKER_JOBS` | Empty runs locally. List space-separated workspace:prefix-stage jobs for remote build, QA or review. The renderer derives `WORKFLOW_HEALTH_JOBS` from this list. |
| `WORKER_SCOPE`, `WORKER_PROJECT` | Required Vercel team and sandbox project when using remote jobs. Provision worker credentials separately. |
| `WORKFLOW_WORKER_HEALTH` | shadow observes access (default), on gates remote work on access, off skips. Requires matching worker support and maintenance. |
| `WORKER_MAX`, `WORKER_PARALLEL` | VM limit 5 and per-stage parallelism 1. Positive integers. `WORKER_BUILD_PARALLEL`, `WORKER_REVIEW_PARALLEL` and `WORKER_QA_PARALLEL` override the stage value. Project and VM limits still apply. |
| `WORKER_VCPUS`, `WORKER_QA_VCPUS`, `WORKER_REVIEW_VCPUS` | CPU counts. Build defaults to 4, QA inherits build, review defaults to 2. |
| `WORKER_TIMEOUT`, `WORKER_QA_TIMEOUT`, `WORKER_REVIEW_TIMEOUT` | Sandbox durations. Defaults are 4h, 90m and 1h respectively. `WORKER_JOB_TIMEOUT` is the remote build run budget in seconds (10800). Account for each sandbox's own lifetime. |
| `WORKER_PROGRESS_MINUTES` | Task progress interval, default 10 minutes. Zero disables notes. |
| `WORKER_SETUP`, `WORKER_NODE_HEAP_MB` | Worker setup defaults to `npm ci --no-audit --no-fund`. Optional positive heap size in MB for build and check processes. |
| `WORKER_SENDGRID_REPO` | Optional owner/repo allowed to use the configured mail integration during a build. Empty by default. |

Test with a disposable ticket and repository before enabling new routing or
worker permissions. For a read-only queue check, use `./lore-bridge.sh queue-preview`
from the project with its workspace and home selected. A picker preview can
invoke external ranking services. It does not claim or start work.

## Blocker review

Keep the project's `KEY-lore-maintenance` command job enabled (lowercase
key). It runs `lore-bridge.sh maintain` every five minutes independently of
ticket intake. The first coding repair tick and subsequent ticks at least
15 minutes apart review all blocked Enso tasks in that project. A full queue
still gets a review. A paused workflow or worker access hold pauses recovery.
Each project needs its own job, including secondary mobile projects.
A general chat heartbeat or a dispatch job alone does not run this review.

Inspect without changing tasks, contacting GitHub or spending retry attempts.

```sh
enso workflow queue APP --workspace team --coding --limit 6 --json
```

`items` describes the current queue. `blocker_review` is the last scan before
any moves on that tick, grouped by kind, cause and status. Each group maps
block event IDs to task references. `alerts` lists still-relevant issues eligible
for notification. The text view shows the last review for each matching event.
The private snapshot lives at
`runtime/queue-recovery/WORKSPACE/PROJECT/review.json` under the Enso home.
It contains identifiers and classifications, never diagnostic text or credentials.

The existing `--repair` operation can resume at most one task per call.
It runs with the owning project's exported workflow environment. It checks
the original task, stage, route, capacity, claims and pending lifecycle events
again under the write lock. A later attention flag or changed project prevents
a move. A saved positive review cannot authorize a future resume.

| Blocker | What maintenance does |
| --- | --- |
| Native `--after` dependency | Report the wait. Normal dependency settlement handles completion. |
| Single merged PR dependency | Match the ticket and PR to one completed task in the same project and workspace. Verify the repository, target, merge commit ancestry and PR holds with GitHub. Resume the interrupted stage only when verified. |
| Merge timed out waiting for CI | Check the published PR and exact head, including paginated check runs and commit statuses. Once CI finishes, return to the normal merge gates for a fresh verdict. A failed check still follows the repair path. |
| Missing handoff | For an engine-confirmed missing submission in PM, build, review or QA, check for a surviving worker before scheduling another run. Preserve existing work and request a handoff. |
| Failed checks or exhausted returns | Inspect recorded workflow feedback. Allow one extra repair at the original stage when eligible and the previous worker is gone. |
| Missing login, database, document, environment or evidence | Use the existing [prerequisite checks](tasks.md#queue-recovery). A missing verifier cannot establish access. |
| Operator stop, decision, signoff or approval | Keep the hold and existing human routing. |

For a single same-project dependency use a worker block message like
`Operator: [merged-pr] APP-12 #24 into develop`. Only build, review and QA
job handoffs qualify. A narrow set of older requests such as
`Operator: Waiting for APP-12 (PR #24) to merge into develop.` is also recognized.
Other prose and multiple conditions stay with a person. Prefer native
`--after` when the Enso task reference is known.

The standard scripts group unresolved reports within each project. Three
consecutive reviews with missing verification, an unknown failure or a
persistent GitHub wait trigger a grouped operator notice. Exhausted retry
budgets qualify at the next review. Successful delivery leaves a marker under
the project's `state/` directory. Failed delivery is retried. An absent,
disabled or failing maintenance job keeps the ordinary operator question
path available. Shared CI repair still requires `WORKFLOW_SHARED_CI=on`.

## Interrupted workers and external merges

The coding maintenance pass uses the queue lock, project capacity and current
claim, attention and lifecycle state before returning interrupted sandbox
work to build, review or QA. An interrupted worker can be adopted by its
launcher. An integration waiting for evidence rechecks GitHub on the next
merge run. The retry limit is three per stage and reason in six hours.
After the first and second retries, wait at least five and fifteen minutes
respectively. Check `enso workflow queue KEY --coding --workspace NAME --json`
for the reason, attempts and current state. An explicit stop remains a stop.

For a blocked merge with exhausted returns or a prior changed-head alert,
maintenance checks the recorded PR and target before resuming verification.
The new script must be present. A merged PR never goes back through publish.
On a changed head Enso accepts an explicit local operator commit receipt.
A worker attaching the commit as evidence cannot grant approval. Otherwise
the short route requires a matching source and target, passing head CI,
reproducible two-parent integration on the current base, no subsequent changes
to the integrated paths and applicable extension gates. Enso can verify clean
base updates itself. Full signoff, iOS evidence, multiple linked PRs, explicit
holds, disabled refresh and uncertain history require separate verification.

For a pilot, set `WORKFLOW_MERGE_RECOVERY=report` in the project's exported
environment. A matching automatic verification then stops before recording a
commit or closing the task. The default `on` allows a verified result to advance.
Both modes can call the verifiers. Enso records GitHub's observation in
`state/REF.observed.json` separately from approval, checks PR hold labels
and rechecks the base tip after CI. A moving target defers confirmation.

For additional edits or conflict resolutions, install trusted executables at
`$ENSO_HOME/recovery/WORKSPACE/KEY/merge-review` and `merge-qa`. Enso invokes
them in order with a five-minute timeout each. They should independently
check the integrated revision in isolation and reuse work by request identity.
Their stdin JSON contains `stage`, `task`, `workspace`, `project`, `pr`, `base`,
`reviewed`, `landed` and `merged`. Return the exact object under `request`
with `passed: true` after verification or `pending: true` while work continues.
Use owner-controlled executables outside the checkout. They receive HOME,
PATH and ENSO_HOME when present. Absence, refusal or stale evidence holds
closure. Neither script grants permission to merge or changes the code.

## Multiple clients on one agent

Use a [workspace](workspaces.md) per client, with one or more unique project
keys inside it. An incoming Slack binding selects the workspace. The project's
`WORKFLOW_CHANNEL` selects where questions and signoff go by default. Configure
both directions. An agent can serve several channels with its existing Slack
connection. Each channel must be reachable by that bot.

| Slack channel | Enso workspace | Projects | Lore board and queue labels |
| --- | --- | --- | --- |
| Client A | studio | STWEB and STAPI | studio with up-next-web and up-next-api |
| Client B | garden | GDWEB and GDAPI | garden with up-next-web and up-next-api |

Use this arrangement when everyone with access can share the
[installation trust model](concepts.md#installation-trust-model).
Workspaces separate context and job ownership. The daemon, credentials and
machine are shared. Use separate installations and scoped credentials when
clients require isolation.

1. Create the workspaces on the VM. Verify channel membership and provider
   permissions before granting access. Replace the example channel IDs.

   ```sh
   enso workspace create studio
   enso workspace create garden
   enso config set bindings.slack:C11111111 studio
   enso config set bindings.slack:C22222222 garden
   enso workspace list
   ```

2. Render each repository with its own private project configuration. Set
   `CHANNEL_WORKSPACE`, `LORE_CONTEXT`, `LORE_PROJECT`, `WORKFLOW_CHANNEL` and
   `WORKFLOW_APPROVERS` for the client. Give each repository a distinct
   `WORKFLOW_PROJECT`, checkout, `LORE_ASSIGNEE` and `LORE_QUEUE_LABEL`.
   Project keys are unique across the installation. Queue labels can repeat on
   different boards. Preserve the full list of remote jobs in `WORKER_JOBS`
   when updating a shared worker launcher.
3. On a shared board set `WORKFLOW_PICK_ROUTES` consistently for every
   autonomous picker. For example, use
   `{"web":{"assignee":"studio-web","about":"Browser UI"},"api":{"assignee":"studio-api","about":"Server API"},"both":"api"}`.
   A labeled picker can only fill its own assignee's queue. Enabling web alone
   leaves API work dependent on explicit queue entries. Each project needs
   its own dispatch and stage jobs enabled to execute automatically.
4. On the operator machine pin each project separately using the
   [fleet commands](fleet.md#names-and-project-scope). One enrollment covers
   all workspaces on the installation. Pinning never creates a project or a
   Slack binding.

   ```sh
   enso fleet pin iris coding --workspace studio --project STWEB
   enso fleet pin iris coding --workspace studio --project STAPI
   enso fleet pin iris coding --workspace garden --project GDWEB
   enso fleet pin iris coding --workspace garden --project GDAPI
   enso fleet drift iris
   enso fleet upgrade iris --project STWEB
   ```

5. Verify each binding, approval destination, checkout and queue separately.
   Run `enso config check` on the VM and preview each queue from its own
   project directory. A successful preview on one board says nothing about
   access to another. Review and apply each project upgrade independently.
