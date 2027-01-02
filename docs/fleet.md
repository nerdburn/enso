# Fleet management

Run these commands from the operator's laptop. A fleet is a local inventory of
Enso installations. Each installation owns its workspaces, workflows, approval
rules, notification settings and service. Fleet commands are optional. SSH,
provider access and setup presets are needed only for the operations that use them.

## Create an agent

Use [`enso create NAME --fleet`](creation.md) for a new, configured installation.
For a [Shopify theme](coding-workflow.md#shopify-themes), add `--template shopify-coding`.
Check the pinned project with `enso fleet shopify-readiness NAME --project SHOP --json`.
The lower-level commands below retain the existing inventory and setup preset flow.

Initialize the inventory once. Choose one destination for each new agent.

```sh
enso fleet init
enso fleet create iris --ssh ops@agent-host
```

For a new exe.dev VM, the alternative is `enso fleet create iris --provider exe.dev`.
This provisions a provider-billed VM named `iris` using the provider's default size.
The operator must already have SSH access to the exe.dev control plane. For a
plain SSH host, supply a fresh user account with curl and a supported OS. Configure
SSH host trust, keys, and any custom port in OpenSSH before use.

Both forms install the latest published Enso release in the target user's default
home. When prompted, run the displayed setup command on the target to configure
its provider and transport. Rerun the original create command to resume, start
the service if needed, and check health. Retry also works after an interrupted
allocation or preset. If creation reports an unrelated installation, run
`enso fleet remove NAME` to clear the pending entry, then enroll that existing
installation with `enso fleet add NAME --ssh HOST`.

## Enroll and inspect

```sh
enso fleet add laptop --local
enso fleet add accord --ssh accord-agent.exe.xyz
enso fleet list
enso fleet status accord
enso fleet status --json
enso fleet remove accord
```

`add` reads an existing installation and registers it in the inventory. Use
`--home .enso-other` for another home directly under the target user's home
directory. `list` works offline. `status` shows setup progress or reads the
agent's Enso doctor report and daemon state. JSON includes its version,
workspaces and active run count when available. An unreachable agent has its
own status row. `remove` forgets the local entry. The VM keeps running and any
provider charges continue.

The default inventory is `~/.config/enso/fleet/inventory.json`. Set
`ENSO_FLEET_DIR` to select another directory. Keep a private backup of this
directory to preserve in-progress setup identities. Commands that modify the
same inventory run one at a time.

## Operator presets

Pass `--preset NAME` to run a trusted local executable at
`$ENSO_FLEET_DIR/presets/NAME` after installation. The default directory above
applies when the variable is unset. For example, an operator who registers a
`coding` preset can run:

```sh
enso fleet create iris --provider exe.dev --preset coding
```

The executable receives the inventory name and SSH destination as its two
arguments. It can provision a repo, configure checks and approval routing,
and verify the integrations it installs. Keep credentials in the operator's
normal secret store. Fleet itself requires no Lore account or provider SDK.

Make the preset safe to rerun after partial setup. Return success only when its
own checks pass. To request a manual step, write a short, nonsecret instruction
to the file named by `ENSO_FLEET_NEXT` and exit nonzero. The instruction appears
in `fleet status NAME`. Finish that step and rerun the same create command.

### Live checks and setup progress

Both `create` and `status` show chat transport readiness separately from
preset checks. JSON exposes the same labeled rows in `checks`. A configured
preset can report an intentionally disabled capability as `off`. An `error`
or `pending` check prevents an overall ready result. Use `list` for the
recorded setup phase and `status NAME` for live health.

A preset may ship a sibling executable named after its resolved filename with
the suffix replaced by `.status` (for example, `coding.status`). Fleet invokes
it with the same name and destination. It performs read-only checks and prints
one JSON object keyed by operator-facing labels. Each row has a `state` of
`ready`, `off`, `pending`, or `error` and a nonsecret `detail` string. The
label `Chat` is reserved for Enso. A failed probe appears as a check error.
Installations without a preset probe report native chat readiness.

A preset can write a short, nonsecret current step to `ENSO_FLEET_PROGRESS`.
On retry, fleet clears the previous manual instruction before launching the
preset. While it runs, status displays the current step. To apply edited
preset settings after setup, repeat the original command with `--reconfigure`:

```sh
enso fleet create iris --provider exe.dev --preset coding --reconfigure
```

This runs the preset on the enrolled installation and can change its services
or jobs. Ordinary `status` only inspects them.

## Assign extensions

Under `~/.config/enso/fleet` (or `ENSO_FLEET_DIR`), keep a reviewed [extension](extensions.md)
in `extensions/review/` and assign it in `agents/iris.json` with

```json
{"version": 1, "extensions": ["review"]}
```

The list defaults to empty. Use distinct folder names matching each manifest.
An absent settings file selects nothing. The only accepted keys are `version`
(required, integer 1) and `extensions`. Keep credential values and unrelated
files out of the folder. Fleet transfers the entire tree, including hidden
files. Provision declared secrets on the target separately. Back up the
private fleet directory along with your other operator settings.

Fleet validates the selection before allocating a VM. Both operator and
target must support the package. On a configured fleet-created target, create
and explicit `--reconfigure` install missing assigned packages over SSH before
starting the receiver. Presets that provision workspaces should leave the
receiver stopped for installation. A running receiver must be drained and
stopped by its operator before adding packages. Rerun the same command after
an interruption. For an already ready installation use the original create
command with `--reconfigure`. This can also rerun the selected preset.

Status compares the installed digest to the local folder and reports doctor
findings, including service failures and the most recent explicit health
test for the installed version. It never runs package check commands.
Run `enso extension check NAME` on the target for an explicit health test.
Unassigned installed packages show as off for fleet management. Changing a
selection never removes packages or overwrites drift. Review and remove the
old copy explicitly on the stopped target before installing a replacement.
Enrolling with `fleet add` gives no installation authority.

## Versioned project workflows

A fleet operator can pin a reviewed release for each project. See the
[coding workflow settings](coding-workflow.md) for queue selection, checks,
workers, internal questions and signoff.
Enrollment alone manages no workflow files. The operator keeps private releases
in `$ENSO_FLEET_DIR/workflows/releases/NAME/` (default
`~/.config/enso/fleet/workflows/releases/NAME/`). Use a new name for every
revision. For the standard coding workflow, run the following after
`enso fleet init`.

```sh
enso fleet prepare-coding coding-1 --json
```

This reads a fixed list of scripts and the native queue adapter from Enso
itself. No external checkout, live VM or previously installed workflow
is needed. The default target is the CLI version. For an existing installation,
`--enso 0.10.1` and `--enso 0.11.0` select the same scripts with an exact
runtime pin. Use different release names for different runtime versions.
The receiver checks compatibility again at installation.

Before replacing local scripts, move any per-project rules, preview
identifiers and release-status integration into the
[private settings](coding-workflow.md#hosted-merge-and-project-policy).
Keep script pins separate from preset setup, review drift, and retain
the previous configuration for rollback. This command never deploys or
changes an alias.

For a custom release from a local directory, explicitly list each reviewed
script. The directory can be outside Git. For example, after `enso fleet init`,
run the following with your own filenames.

```sh
enso fleet package custom-1 --from ./workflow --script build.sh --script review.py
```

`--from` selects the source directory. Each required `--script` value names
one top-level file. Repeat the option for additional files. Only the listed
scripts are included. Files must be owned by the current user, regular and
unlinked. Check them for private content before packaging. `--enso X.Y.Z`
sets the exact required runtime version and defaults to the operator CLI
version. Override it when preparing for a different target.

The command checks syntax, records checksums and writes a new release under
`workflows/releases/`. It refuses existing names, including aliases.
`--json` reports the release name, required Enso version and manifest digest.
No host, assignment or alias changes. Review the package before pinning it.

Each folder contains top-level UTF-8 shell or Python scripts and a
`manifest.json` with this shape. Substitute the reviewed script's actual
lowercase SHA-256 hex digest.

```json
{"format": 1, "version": "coding-1", "enso": "0.9.0", "files": {"build.sh": "<sha256>"}}
```

The manifest lists 1–64 files totaling up to 2 MiB. Use basenames starting with
a letter, digit or underscore, then letters, digits, underscores or hyphens
and a `.sh` or `.py` suffix. Ship reviewed code only. Keep credentials, client
data, local settings, task state and job definitions outside the package.
A release cannot silently drop previously managed paths. The target needs
Python 3.10 or newer, Bash and a healthy Enso installation at the exact
declared version. The operator CLI supplies its own receiver over SSH.

```sh
enso fleet pin iris coding-1 --workspace team --project APP
enso fleet drift iris --json
enso fleet upgrade iris
enso fleet upgrade iris --apply --adopt REVIEW_DIGEST
enso fleet status iris
enso fleet rollback iris
enso fleet rollback iris --apply
```

### Preparing a queue adapter

Run `enso fleet prepare-queue coding-2 --from coding-1 --json` to build a
new local workflow from a reviewed release that includes `queue_health.py`.
Provide an exact source directory name and a fresh destination name. Enso
checks the manifest and script hashes, substitutes its bundled queue adapter,
and writes a new manifest targeting the installed Enso version. Compare the
returned digest and script changes before pinning. Keep the source for rollback.

This works without a bootstrap checkout or Git. It contacts no VM and changes
no aliases, assignments, jobs, worker manager or runtime. Use the intended
released CLI to prepare deployment files. A development build may still report
an earlier version. The target must supply the same adapter bytes through
`enso workflow asset queue-adapter` as well as the required version.
See [coding queue maintenance](coding-workflow.md#coding-queue-maintenance)
for worker setup and required environment.

### Names and project scope

A release name such as `coding-1` identifies an immutable set of scripts.
For a stable shortcut, put the exact release name on one line in
`workflows/aliases/coding` under the operator fleet directory. Pass `coding`
to `fleet pin` in place of `coding-1`. An alias cannot also be a release or
point to another alias. Pin resolves it once. Moving the alias has no effect
on existing pins until you explicitly pin again. Inspect the resolved name and
digest before applying.

Repeat `pin` with a different project key to add another project on the same
agent. Project keys must be unique per installation. Each key stays bound
to its original workspace. Drift returns a row per project. Status reports
all projects in `workflows` and keeps `workflow` for a single project.
For multiple projects specify `--project` on every upgrade or rollback.
Each project has its own backup and each command changes only one project.

```sh
enso fleet pin iris coding --workspace team --project API
enso fleet drift iris --json
enso fleet upgrade iris --project API
enso fleet upgrade iris --project API --apply --adopt REVIEW_DIGEST
enso fleet rollback iris --project API
```

Pinning records the destination, workspace, project and manifest digest locally
in `workflows/iris.json`. It never runs the scripts. `drift` without a name
checks the whole inventory. Unassigned installations stay unmanaged. For
assigned agents, `status` includes a Workflow check and `drift` lists the
installed and selected versions, file differences, local policy differences
and a review digest. The operator must compare existing files before adoption.
First installation and later unrecognized edits require the exact `review`
value in `--adopt`. It binds the target, observed files and proposed release.
For a normal subsequent upgrade, pin the next release, preview, then run
`enso fleet upgrade iris --apply`. There is no implicit fleet-wide write.

Workflow upgrades leave the Enso runtime, service, project definition, job
definitions, environment, external integrations and worker launcher in place.
Use the [runtime updater](install.md) separately when versions differ.
The receiver watches PROJECT.md, workflow.env, lore_bridge.py and project-prefixed
job definitions by hash. It writes only declared scripts under the project.
Shell entry points receive mode 0700 and Python files and common.sh use 0600.
Existing agent turns may finish. A running workspace command, active lifecycle
hook or maintenance gate defers the change. Deploy between runs. The receiver
uses a project lock and atomic per-file replacement, not a single filesystem
transaction across the directory.

Configuration and doctor checks run before and after changes. Failed installs
restore the prior scripts. One private backup under
`runtime/fleet-workflows/WORKSPACE/PROJECT/` supports rollback without the local
release. A lost connection can leave a pending operation. Inspect drift, then
use rollback to restore it. Newer edits prevent automatic replacement. Rollback
does not undo tasks, deployments or settings, or change the operator's pin.
An identical upgrade does no work and retains the previous backup.
After an intentional settings change, check that only the expected paths
appear under `policy_changes`, review the actual settings and use
`upgrade --apply --adopt REVIEW_DIGEST` for the agent. Re-adopting settings
on an unchanged script release also preserves the last script backup.
