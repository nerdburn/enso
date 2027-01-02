# Extensions

An extension is a private directory of trusted code for one installation.
Read **every file** before installing. Commands run as the Enso user, with
the same access to files and the network. The separate process and filtered
environment limit accidental failures and disclosure. They provide no sandbox.
Keep credentials in the target's Enso secret store. Keep state and caches
outside the package so they don't invalidate its digest.

## Install and verify

[Agent creation](creation.md) can include reviewed packages by name and digest.

Create a folder with an `extension.json` like this, substituting the exact
Enso versions you tested. Add an executable file named `guard` with a shebang.

```json
{
  "version": 1,
  "name": "review",
  "requires": ["0.9.0"],
  "hooks": [
    {"event": "before-merge", "command": "guard", "required": true,
     "project": "EN", "stage": "integrate", "reason": "Approval missing"}
  ],
  "timeout": 15
}
```

```sh
enso extension inspect ./review --json
# Drain work and stop the receiver before installing or removing.
enso extension install ./review
# Start the receiver, then verify.
enso extension status --json
enso doctor --json
enso extension check review
# After stopping the receiver again, undo the install with
enso extension remove review
```

Inspect validates local metadata without executing commands. Install checks
target paths and refuses collisions. Enso loads only registered packages in
`$ENSO_HOME/extensions`. Keep `runtime/extensions.json` with the home in
backups. It records digests and hook scopes so a missing required hook still
blocks its step. A missing or unreadable registry with packages present
holds all before events. Restore a damaged installation from reviewed copies.
Removal checks the digest, preserves unrelated workspace edits and refuses
to destroy edited contributions. Remove before replacing a package.

## Manifest

The version (integer 1), name and list of supported Enso versions are required.
Names start with a lowercase letter and contain up to 48 lowercase letters,
digits or hyphens. Packages can contain up to 512 regular files and directories,
16 MiB total, without symlinks. Commands are executable filenames at the
package root, run directly there without arguments. Optional fields include

- `workspace` selects an existing workspace for any bundled `skills/NAME/SKILL.md`,
  `jobs/NAME/JOB.md` directories and `instructions.md` (UTF-8, at most 64 KiB).
  The instructions append a marked block to its existing AGENTS.md.
- `environment` maps uppercase `EXT_` names to nonsecret strings. `secrets` lists
  Enso secret names. Each command receives these, HOME, PATH, ENSO_HOME,
  ENSO_EXTENSION and PYTHONDONTWRITEBYTECODE. Secret resolution happens on use.
- `services` maps up to eight names to commands. Each gets
  ENSO_EXTENSION_SERVICE, starts with the receiver and stops with it. Keep it
  in the foreground. An exited service stays down until the next receiver
  start. Status and doctor report process state and file drift without
  executing package code. `check` names an optional command for an explicit
  health test, receiving `{"event":"check"}`. A nonzero exit fails that test.
  Status, doctor and Fleet show the last explicit result and UTC time for
  the installed package and Enso version. A failure remains visible until
  a successful recheck. Only the result and metadata are saved. Without a
  command, an explicit check validates that the declared secrets resolve.
- `timeout` sets whole seconds per hook or check, default 15, range 1–120.
- `hooks` contains up to 32 entries with an event and command. Optional
  project and stage filters match exactly. Only before events allow
  `required: true`. The default is false. Use a short public `reason` for refusals.

## Events

Hooks receive ENSO_EVENT and a JSON object on stdin. For example,

```json
{"event":"before-merge","project":"EN","stage":"integrate","task":"EN-12",
 "data":{"candidate":"<checked commit>","base":"<target commit>"}}
```

| Event | Automatic source and data |
| --- | --- |
| before-stage | Workflow job before execution, empty data |
| after-stage | Workflow job settlement, `next` is the resulting stage |
| task-blocked | Workflow job settling into blocked, empty data |
| before-merge, after-merge | Local integration around the Git update, `candidate` and `base` |
| task-created, before-publish, after-publish, maintenance, incident-opened, incident-closed, release-requested | Explicit caller only, caller-defined data |

Hooks execute in package name order, then manifest order. Exit 0 continues.
Exit 3 on a before event refuses the operation with the manifest reason.
Other failures, missing files or timeouts are logged and skipped unless
required, in which case the step is held. Output is discarded. Observer
events cannot change a decision. Hooks cannot rewrite the candidate.
Treat delivery as repeatable and make external effects idempotent.

External workflows must call the CLI themselves and check its exit status.
For instance, a hosted merge script can call
`enso extension emit before-merge --project EN --stage integrate --task EN-12 --data event.json --json`
before landing the verified head. Supply a JSON object up to 64 KiB or use
`--data -`. Never put credentials in the payload. These commands don't
intercept external Git operations or replace existing project lifecycle scripts.

Managed runtime changes leave the packages in the home. Verify compatibility
before updating and check status afterwards. An incompatible package cannot
start services or run hooks. Existing workspace content remains in place.
Removal still works for unchanged packages from a prior version.
