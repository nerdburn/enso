# Create one agent

Use `enso create NAME` for a new installation. Add `--fleet` to inherit private
defaults and register it with the selected fleet. No operation ID is needed.
An existing home stays intact. Use [fleet add](fleet.md) to enroll one.

## Choose the destination

```sh
enso create assistant
enso create iris --ssh ops@agent-host
enso create iris --provider exe.dev --dry-run
enso fleet init
enso create iris --fleet --dry-run
```

Choose one of `--local`, `--ssh HOST` or `--provider exe.dev`. Standalone
defaults to the current local Enso home and ignores all fleet files.
Local fleet homes must be a dot directory directly under the user's home.
Remote setup needs OpenSSH host trust and keys, a fresh account, curl and a
supported OS. It installs into the remote user's default home. The operator
needs `gh` access to a published release matching the CLI with creation support.
Enso checks for the release before allocation. The provider option creates
a **billable** VM named NAME using the provider default size and requires
SSH access to the exe.dev control plane.

For fleet use, initialize the inventory once. Save optional defaults in
`~/.config/enso/fleet/fleet.json` or the selected `ENSO_FLEET_DIR`.

```json
{
  "version": 1,
  "defaults": {
    "destination": {"provider": "exe.dev"},
    "template": "assistant@1",
    "config": {"timezone": "America/Vancouver"}
  }
}
```

Other destinations are `{"ssh":"ops@host"}` and `{"local":true}`. An explicit
destination replaces the entire fleet destination. Without one, interactive
fleet creation asks where to install. A top-level `runtime` string, if present,
must match the operator's exact Enso version. The VM provider is independent
of the AI provider. Existing fleet members ignore these defaults.

## Describe the installation

Keep inputs private and outside source control. Restrict directory access to
the operator. Use a lowercase installation name starting with a letter and up
to 48 letters, digits or hyphens. The default file is
`~/.config/enso/agents/NAME.json`. Use `--file PATH` to select another one.
Interactive creation can collect the owner, initial coding project and tokens
without a file. An assistant needs no board, extension or repository.

```json
{
  "version": 1,
  "name": "assistant",
  "chat": {"owner": "U00000001"},
  "config": {"provider": "claude"}
}
```

**Access is shared.** The DM owner gets the default workspace. Every human in
a bound Slack channel can use the installation's unattended provider tools
when addressing the bot. Workspaces separate context and share machine access.
Use separate installations for separate trust boundaries. Read
[connection access](connections.md#access) before granting access. Verify IDs
and invitations yourself. This path uses the supplied owner directly.

- `version` must be 1. Optional `name` must agree with the command.
- `template` defaults to `assistant@1`. `coding@1` and
  `shopify-coding@1` require projects. The latter selects the Shopify workflow
  on each project that omits `workflow`. Explicit choices win on mixed agents.
  `--template NAME@1` overrides the selection. Private templates are JSON
  data files at `templates/NAME@1.json` under `~/.config/enso` for standalone
  use or the selected fleet directory when attached. Include `version` and any
  of `config`, `workspaces` and `extensions`. Maps merge recursively in order
  from template to fleet defaults to agent file. Lists replace earlier lists.
- `config.provider` accepts `claude` (default) or `codex`. For `model` and
  `effort` see `enso providers --json`. The provider's default model and high
  effort when supported are selected automatically. `timezone` is an IANA
  zone for coding commands, default UTC. Cron uses the host clock.
- `chat.transport` defaults to `slack`. Supply a Slack member ID in `owner`
  or a positive private user ID string for `telegram`. Optional `notify` is a
  Slack conversation ID or Telegram target. Set a private Slack DM ID to
  receive operator alerts. Slack notification delivery needs a destination.
- `botTokenRef` and Slack's `appTokenRef` in `chat` are reference names.
  Default environment variables are `ENSO_CREATE_SLACK_BOT`,
  `ENSO_CREATE_SLACK_APP` or `ENSO_CREATE_TELEGRAM_BOT`. A reference such as
  `iris-bot` maps to `ENSO_CREATE_IRIS_BOT`. Use hidden prompts or supply the
  variables through a private environment. Keep credentials out of definitions,
  prompts and commands. Only the protected target config needs the values.
- `workspaces` maps names to optional `instructions` text, Slack `channels`
  and `projects`. Channel bindings and project keys must be unique.
- `extensions` maps reviewed [extension](extensions.md) names to objects such
  as `{"workspace":"product"}`. Optional `workspace` and `digest` assert the
  package's declared workspace and content. Packages live in `extensions/NAME`
  beside the templates directory. Fleet assignments are included automatically.
  All selected extensions are required. Inspect their contents before approval.

## Configure projects

```json
{
  "version": 1,
  "template": "coding@1",
  "chat": {"owner": "U00000001", "notify": "D00000001"},
  "workspaces": {
    "product": {
      "channels": ["C00000001"],
      "projects": {
        "WEB": {
          "repository": "example/web",
          "workflow": "coding@1",
          "checks": {"tests": "npm test"},
          "settings": {
            "lore": "example-web",
            "selection": "goals",
            "pickup": true,
            "signoff": "off"
          }
        },
        "APP": {
          "repository": "example/mobile",
          "workflow": "mobile@1",
          "checks": {"tests": "npm test"},
          "settings": {"iosEvidence": "required"}
        }
      }
    }
  }
}
```

Project keys use 2–10 uppercase letters and digits, starting with a letter.
Optional `name` sets the display name. A `repository` names a GitHub repo.
The target needs Git access for an HTTPS clone of `base` (default `develop`).
An optional `setup` command runs during worktree setup. Review all commands.

| Workflow | Inputs and behavior |
| --- | --- |
| `basic@1` (default) | Basic task workflow, repository optional |
| `dev@1` | Repository plus `lint` and `tests` commands in `checks` |
| `coding@1` | Repository, named build checks and a bound Slack channel. PM, build, review, publish, QA, routing, optional signoff and merge |
| `shopify-coding@1` | Shopify theme repository, store and bound Slack channel. Uses the coding stages with Theme Check, unpublished previews and base `main` by default. |
| `mobile@1` | Same project requirements with native iOS evidence required for the same repository |
| `custom@1` | Native `definition` with stages, optional paths, default_path, hooks, max_concurrency and protect_tests. Supply `prompts` keyed by stage for any missing nonhuman prompts |

For coding, Shopify and mobile, `settings` supports the following values.

| Key | Meaning and default |
| --- | --- |
| `lore` | Optional Lore context. Install the matching CLI and Enso bridge on the destination before creation. |
| `selection` | `queue` by default or `goals` for goal ranking. Requires Lore. |
| `pickup` | Defaults to false. True permits one new admission per dispatch after activation. Requires Lore. |
| `activeTickets`, `stageRuns` | Positive limits for ticket admission and project concurrency, default 6 and 9 |
| `signoff` | `material` by default, `always` or `off` |
| `channel`, `approvers` | Bound workspace channel and list of member IDs. Default to the first channel and owner. |
| `previewDatabase` | `off` by default. `isolated` requires the project's preview integration. |
| `iosEvidence` | Mobile only, `required` |

### Shopify theme projects

For a new theme agent, use `enso create iris --template shopify-coding --dry-run`
with your private agent definition. Add `--fleet` to attach the same agent to
a fleet. The template alias resolves to `shopify-coding@1`. For one store on
a mixed agent, set only that project's workflow. For example, place this
entry inside the workspace's `projects` object.

```json
{
  "SHOP": {
    "repository": "example/storefront",
    "workflow": "shopify-coding@1",
    "settings": { "shopifyStore": "example.myshopify.com" }
  }
}
```

| Shopify-only setting | Value and default |
| --- | --- |
| `shopifyStore` | Required lowercase store handle or canonical `.myshopify.com` domain. No scheme, path or credentials. |
| `previewLimit` | Maximum simultaneous Enso previews per store, default 5. Positive integer below `themeLimit`. |
| `themeLimit` | Total theme slots including the live theme, default 20. Integer up to 100. Set this to the actual plan limit. |
| `githubConnected` | Boolean, default false. Confirm the owner connected the live theme to the repository base before setting true. Required for pickup and merge. |
| `clientPreview` | Boolean, default false. Allow the signoff message to include the preview after testing client access. |

The preset sets `setup` to the shell command `true` unless overridden. It
requires `theme-check` and accepts extra checks. Leave `previewDatabase` off.
Keep Theme Access credentials out of definitions. Follow
[Shopify setup and verification](coding-workflow.md#shopify-themes) before activation.

## Review, apply and resume

Inspect the source files and the effective preview. The preview includes
destinations, bindings, package digests and a definition fingerprint. It
omits command and instruction bodies. Dry runs do not allocate a VM,
contact a target, create a home or collect credentials.

```sh
umask 077
enso create iris --fleet --dry-run --json > iris.review.json
enso create iris --fleet --reviewed iris.review.json --json
enso create iris --fleet --resume
```

Alternatively run `enso create iris --fleet` interactively and confirm the
review. Keep the same flags including `--no-service` for preview and apply.
Resume with just the name and original membership choice. An operation
uses a private receipt under `~/.local/state/enso/create/` and a matching
identity at the destination. Keep the inputs unchanged. A completed resume
returns the saved result. Use doctor or fleet status for current health.
A failed attachment retries just the attachment. An interrupted installation
can leave a billable VM. Enso never deletes that VM on failure.

- `waiting` means finish the indicated step on the target and resume. Login
  uses the provider CLI. Enso checks login status without sending a turn.
- `ready` requires provider login, a recent ready daemon heartbeat matching
  the service process and extension checks. Verify channel access separately.
- `configured` may mean the service is connected with paused projects.
  `--no-service` leaves installation and verification of the service to you.

**Every generated project and job starts disabled.** Verify the repository,
CI, worker integration, test credentials, preview environment, notification
routing, board and mobile requirements in the execution environment. Creation
does not install third-party tools, configure a sandbox account, seed databases
or change the app's CI. Follow [coding readiness](coding-workflow.md) and
[job activation](jobs.md). Use `enso workflow enable KEY --workspace NAME`
and set `enabled: true` on the reviewed job definitions. Enable the five-minute
`KEY-lore-maintenance` job (lowercase key) for recovery independently of the
Lore dispatch job. It runs [blocker review](coding-workflow.md#blocker-review)
even when pickup is off. The job name ends in `maintenance` and the script
argument is `maintain`. Activate dispatch last. Fleet coding projects receive a
separate content-pinned copy of the bundled scripts. No setup preset is run.
