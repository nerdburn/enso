# Phone

An installation can take voice calls. A voice provider runs the conversation and reaches
Enso through a **phone broker**; Enso answers a small set of tools. The feature is optional
and off unless `phone.enabled` is `true`.

Enso does not carry audio, buy numbers, or talk to the voice provider. It dials out to the
broker, as it does for Slack, so the installation needs no public address. The broker and
the voice agent are set up outside Enso: [`phone-broker/`](../phone-broker/README.md) in
this repository is a broker for Cloudflare Workers, with scripts that create an ElevenLabs
voice agent and attach a Twilio number.

## How a call reaches Enso

1. A caller dials the number. The voice provider asks the broker how to open the call, and
   the broker answers from the briefing Enso last sent it.
2. During the call the voice agent calls tools. The broker forwards each one to Enso over
   the link and returns Enso's result.
3. A spoken request runs as a turn admitted by the caller's chat identity. Its answer is
   spoken on the call, not posted to the chat.

## Callers

A caller is a phone number paired to a person's direct-message binding:

```json
"phone": {
  "enabled": true,
  "broker": "https://phone.example.com/a/ali",
  "token": "…",
  "callers": {
    "+16045550123": { "name": "Shawn", "as": "slack:dm:U02ABCDEF" },
    "+16045550199": { "name": "Gavin", "as": "telegram:123456" }
  }
}
```

`as` must be a `slack:dm:…` or `telegram:…` key present in
[`bindings`](configuration.md#bindings); a channel cannot be a caller. The binding admits
the caller, and an answer the call never collects is posted to that direct message. A
number that is not listed gets no tools.

Calls run in `phone.workspace` when it is set, so every caller reaches the same project
workspace, with its task board, tools and policy. Without it, each caller's requests run in
the workspace their direct-message binding selects. A workspace with a more permissive
policy than the caller's direct messages gives a paired number that access too.

Turn the feature on or off with `enso config set phone.enabled true` or `false`, then
restart the service. Turning it off closes the link; callers and other settings are kept.

**Caller ID is not authentication.** The number is what the phone network reported, and it
can be forged. Pair only numbers you would trust with that person's chat access, and treat
this as a convenience, not a security boundary.

## Tools

| Tool | Arguments | Result |
| --- | --- | --- |
| `status` | none | The workspace's tasks: waiting on a person, in progress, queued, and finished in the last day |
| `ticket` | `ref` | One task's title, stage, claim, and latest notes |
| `ask` | `text` | Runs `text` as a turn; returns the answer, or a receipt when it takes longer than a few seconds |
| `result` | `receipt` (optional) | The answer for a receipt, or for this call's latest request |

`status` and `ticket` read the task board and run no model. A task counts as waiting on a
person when it is flagged for attention, blocked, or in a human stage.

`ask` runs the turn in the call workspace, in a session kept for that caller's calls and
separate from what they type in the chat. The
prompt carries a `[Phone — written by Enso]` note asking the agent for a few plain spoken
sentences. The answer goes to the call, up to 4,000 characters, and the chat stays quiet:
no question, progress, or reply is posted while the call can still collect it. A request
still running after eight seconds returns `{"state": "working", "receipt": "…"}`; `result`
then waits up to eight seconds each time it is called, so the voice agent can stay on the
line until the answer arrives. The turn continues if the caller hangs up. An outcome the
call has not collected three minutes after it finished is posted to the caller's direct
message as `From your call, you asked: …` so it is not lost. Files an agent sends always go
to the chat. Results are kept in memory for the 50 most recent requests; a service restart
drops any not yet collected.

Every result is an object with `ok`. A refusal is `{"ok": false, "error": "…"}` with a
sentence the voice agent can say.

## The opening briefing

Enso sends the broker one entry per caller with a bound workspace: the caller's `name`, a
`briefing` (the same text as `status`), and a `first_message` such as
`Hi Shawn. 2 tasks are waiting on a person, 1 is in progress. What do you need?` It sends
them when the link connects and again within a minute of any change. The broker serves the
stored entry when a call starts, so the opening never waits on Enso.

`phone.summary` adds a project summary from outside Enso, such as a project-memory tool's
status report. It is a command as a list of arguments. Enso runs it from the Enso home when
the service starts and every ten minutes after, and puts its output (up to 3,000
characters, cut at a line) ahead of the task board in every caller's `briefing` and in
`status`. When the command fails or takes over two minutes, Enso logs a warning and keeps
the last output. With a summary and nothing waiting, the opening line says the latest
project summary is loaded. The summary is the same for every caller on the installation.

```json
"summary": ["sh", "-c", "lore status --context acme | awk '/^## /{exit} {print}'"]
```

## Recording a finished call

`phone.record` files each finished call's transcript outside Enso, such as in a
project-memory tool, so later chats and other agents can find what was said. It is a
command as a list of arguments. Without it, Enso keeps nothing of a call beyond the
requests it ran.

When a call ends, the broker sends its transcript. Enso writes a Markdown document with a
title, the time and length, the voice provider's summary, and every turn labelled with the
caller's name or `Assistant`. It runs the command from the Enso home with these variables,
then deletes the file:

| Variable | Value |
| --- | --- |
| `ENSO_CALL_FILE` | Path to the document |
| `ENSO_CALL_TITLE` | Such as `Phone call with Shawn: Launch date (2026-12-18 15:10)` |
| `ENSO_CALL_DATE` | The call's local date, `YYYY-MM-DD` |
| `ENSO_CALL_FROM` | The caller's name |
| `ENSO_CALL_ID` | The voice provider's id for the call |

```json
"record": ["sh", "-c", "lore doc add \"$ENSO_CALL_FILE\" --title \"$ENSO_CALL_TITLE\" --from \"$ENSO_CALL_FROM\" --date \"$ENSO_CALL_DATE\" --context acme"]
```

A call from an unpaired number, or one where the caller said nothing, is not filed. When
the command fails or takes over two minutes, Enso logs a warning and the broker keeps the
call; it is sent again the next time the link connects.

## The link

Enso opens a WebSocket to `<broker>/link` with `Authorization: Bearer <token>` and
reconnects with a growing delay, up to a minute. Messages are JSON text frames:

| Direction | Message |
| --- | --- |
| Enso → broker | `{"type": "briefing", "callers": {"+1…": {"name", "briefing", "first_message"}}}` |
| Broker → Enso | `{"type": "tool", "id", "tool", "caller", "call", "args"}` |
| Enso → broker | `{"type": "result", "id", "result"}` |
| Broker → Enso | `{"type": "call", "call", "caller", "started", "seconds", "title", "summary", "turns"}` |
| Enso → broker | `{"type": "recorded", "call"}` |

`caller` is the calling number in E.164 form and `call` identifies one call. A `call`
message is a finished call: `started` is Unix seconds, and each of `turns` is
`{"role": "caller" | "agent", "text"}`. Enso answers `recorded` once the call is filed or
has nothing to file, and the broker then drops it. The link starts
with the service and reads `phone.enabled`, `phone.broker`, and `phone.token` then; restart
the service after changing them. Caller changes apply to the next request.

## Checking the setup

```bash
enso phone status [--json]
```

This prints the switch, each caller with their workspace, and what a call would open with
now. It runs the summary command and reads local state: it places no call and does not
contact the broker. `--json` returns `{ok, enabled, broker, installed, summary, record, callers}`,
where `installed` reports the `phone` extra, `summary` is `{configured, ok}`, `record` is
`{configured}`, and each
caller has `{number, name, as, workspace, first_message, briefing}`.

The link needs `aiohttp`, which the `slack`, `web` and `phone` extras each install. When it
is missing, the service logs an error and runs without the phone.
