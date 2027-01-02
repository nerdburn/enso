<img src="assets/readme/enso-mark.jpg" alt="Enso logo" width="112" height="112">

# Enso

A little genius in your corner.

Enso is a personal AI assistant for everyday loose ends, ideas worth chasing, and
whatever you're into next. It runs on your own machine, and you talk to it in Slack
or Telegram. Choose the agent CLI that powers it, give it some context, and give it
something to work on.

One installation serves a person or a small trusted team.
Workspaces organize context and ownership; everyone using the installation trusts the
same environment. Teams needing separation run separate installations on separate machines
or VPSs, with their own credentials and chat connections. See the
[installation trust model](docs/concepts.md#installation-trust-model).

Plan a weekend away. Turn rough notes into a plan. Keep an eye on a release. Enso
can work on a schedule and follow up after the conversation ends. Work lives in
ordinary files on your machine, and a web viewer shows what's happening,
what's coming up, and what needs your attention.

![Enso's Today view with schedules and activity in light and dark themes](assets/readme/viewer-today.png)

## What it does

- **Give it context.** Give each workspace a purpose and working rules, so Enso
  has the background when you pick things up again.
- **Build your knowledge.** Maintain linked Markdown notes with Enso in one shared
  knowledge directory, and browse them in the viewer with search and backlinks.
- **Keep projects moving.** Turn conversations into tasks, carry work through
  simple stages, and follow the progress and evidence in the viewer. Development
  workflows can use separate Git worktrees and required tests or lint checks;
  a single unchecked stage works too.
- **Let it follow through.** Schedule a morning brief or weekly review. Ask Enso to
  watch for a refund, check on a release, or remind you on Friday.
- **Make it yours.** Add skills, browse with Playwright CLI, or install
  optional skills from the official catalog.

Enso is powered by Claude Code, Codex, Grok, Antigravity, or OpenCode. Each provider
CLI manages its own sessions and permissions. Agent executions use an explicit provider,
model, and effort; recurring command jobs run without an agent. See
[provider configuration](docs/configuration.md#providers).

The viewer browses work and operational state, edits home and workspace instructions, and
adds or deletes encrypted credentials for agents and jobs.

![Enso's task board showing example projects in light and dark themes](assets/readme/viewer-tasks.png)

*Both screenshots use example data.*

## Get started

For repeatable installations, [create one agent](docs/creation.md) locally or on a VM.
Add `--fleet` to use private fleet defaults.

Enso is in pre-1.0 beta and runs on macOS and Linux. You need an authenticated agent
CLI and a Slack app or Telegram bot; the release installer supplies Python and uv
when needed. Optional [browser work](docs/browser.md) uses Node.js, Playwright CLI, and
a supported browser installed separately by you.

Install Enso with one command:

```bash
curl -fsSL https://github.com/nerdburn/enso/releases/latest/download/install.sh | sh
```

The installer supplies Enso and its dependencies without a source checkout. Make
sure `~/.local/bin` is on your `PATH`, then run `enso setup`.

Setup connects your private chat to the required `default` operator workspace and offers
to run Enso as a background service. Once it is running, say `!help` in Slack or `/help`
in Telegram, then send a normal message to check that Enso can answer.

Check GitHub for a new release and upgrade when ready:

```bash
enso update check
enso update apply
```

The updater installs the release, prepares your home, restarts the services that were
running, and verifies that Enso is ready. Use `enso update status` to see the outcome.

See [installation and setup](docs/install.md) for requirements, Slack app creation,
service management, and upgrades. Working from a checkout? Start with
[local development](docs/development.md) instead; the root `install.sh` is not the
standalone release installer.

## Documentation

The [docs site](https://ensobot.ai/docs/) provides readable guides and worked examples.
The pages here own technical behavior, configuration contracts, and development guidance.

- [Concepts](docs/concepts.md) — the starting point and how Enso fits together.
- [Configuration](docs/configuration.md) and [workspaces](docs/workspaces.md) —
  providers, chat routing, permissions, and layout.
- [Knowledge](docs/knowledge.md) — Markdown notes, where they go, folders, links, formatting, and imports.
- [Jobs](docs/jobs.md), [Heartbeat](docs/heartbeat.md), and [tasks](docs/tasks.md) —
  scheduled work, follow-ups, and project boards.
- [Customization and skills](docs/customizing.md) and [browser setup](docs/browser.md) —
  instructions, the official skill catalog, and Playwright sessions and profiles.
- [Phone](docs/phone.md) — optional voice calls through a phone broker.
- [Extensions](docs/extensions.md) — install trusted local hooks, services and workspace content.
- [Shopify theme projects](docs/creation.md#shopify-theme-projects) — create a theme agent with `--template shopify-coding`, check readiness and manage unpublished previews.
- [Coding workflow settings](docs/coding-workflow.md) — build the standard scripts with `enso fleet prepare-coding` and configure goals, workers, merge checks, Slack routing and approvals.
- [Fleet management](docs/fleet.md) — create and enroll agents, inspect chat and preset readiness, and reapply setup from an operator laptop.
- [Web viewer](docs/web.md) and [CLI reference](docs/cli.md) — seeing and operating Enso.

## Contributing

Small, focused pull requests are welcome. Start with [CONTRIBUTING.md](CONTRIBUTING.md)
for the contribution flow, [development](docs/development.md) for setup and conventions,
and [AGENTS.md](AGENTS.md) when working with a CLI agent. Maintainers follow the
[manual release checklist](docs/releasing.md).

## License

[MIT](LICENSE)
