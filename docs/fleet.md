# Fleet management

Run these commands from the operator's laptop. A fleet is a local inventory of
Enso installations. Each installation owns its workspaces, workflows, approval
rules, notification settings and service. Fleet commands are optional. SSH,
provider access and setup presets are needed only for the operations that use them.

## Create an agent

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
