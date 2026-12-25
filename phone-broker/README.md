# Enso phone broker

The public address a voice provider calls for an Enso agent's phone line. An installation
needs no public address: it dials out to this broker and the broker relays. One deployment
serves every agent. [Phone](../docs/phone.md) owns the protocol and the tools.

This is a Cloudflare Worker with its own Node toolchain. It is not part of the Enso Python
package or its release artifacts; deploy it separately.

```
caller → Twilio number → ElevenLabs agent ──webhooks──▶ broker ◀──WebSocket── Enso
```

| Route                                                | Caller                         | Auth                                  |
| ---------------------------------------------------- | ------------------------------ | ------------------------------------- |
| `PUT /admin/a/<agent>` `{link, webhook, record}`     | operator                       | `Authorization: Bearer <ADMIN_TOKEN>` |
| `GET /a/<agent>/link` (WebSocket)                    | Enso                           | `Authorization: Bearer <link key>`    |
| `POST /a/<agent>/start`                              | ElevenLabs, when a call starts | `x-phone-secret: <webhook key>`       |
| `POST /a/<agent>/tool/<status\|ticket\|ask\|result>` | ElevenLabs, during a call      | `x-phone-secret: <webhook key>`       |
| `POST /a/<agent>/ended`                              | ElevenLabs, after a call       | `x-phone-secret: <record key>`        |

Each agent has its own Durable Object holding SHA-256 hashes of its keys, the latest
briefing Enso sent, and the link socket. The admin route sets the keys it is given and
keeps the rest. The broker stores no audio. A finished call's transcript is held only until
Enso acknowledges it, at most 20 calls per agent, so a call that ends while the
installation is offline is delivered when it links again. A
tool waits up to 20 seconds for Enso; with no installation linked it answers that the
assistant is offline.

`start` answers from the stored briefing, so a call opens without waiting on Enso. An
unlisted number gets `caller_known: "no"` and a goodbye line; Enso also refuses its tools.

## Develop

```bash
npm ci
npm test         # runs the Worker and its Durable Object in the Workers runtime
npm run check    # format, lint, types
npx cf dev       # local broker; .dev.vars supplies ADMIN_TOKEN
```

Needs `cf` 1.1 or newer; the scripts use the project's own copy.

## Deploy (once)

1. Put a long random `ADMIN_TOKEN` in a secrets file and run `npx cf deploy --secrets-file <file>`.
2. Note the Worker's URL, or attach a custom domain. Below it is `$BROKER`.

## Add an agent

1. **Keys, ElevenLabs agent and tools.** With the broker URL, its admin token and an
   ElevenLabs API key in the environment:
   ```bash
   BROKER=… BROKER_ADMIN_TOKEN=… ELEVENLABS_API_KEY=… scripts/provision.py <agent> <Name>
   ```
   `<agent>` is lowercase letters, digits and hyphens; `<Name>` is who answers the phone,
   such as Athena. The voice speaks as that agent in the first person and never mentions
   a second agent behind it. The script registers fresh broker
   keys (running it again rotates them and creates a second ElevenLabs agent), stores the
   webhook key as an ElevenLabs workspace secret, and creates the four webhook tools and an
   agent whose prompt is [`voice-prompt.md`](voice-prompt.md). The agent's own
   conversation-initiation webhook is `$BROKER/a/<agent>/start`, so other agents in the
   workspace are unaffected. Every tool's body binds `caller_id` and `conversation_id` to
   ElevenLabs system variables, so the model cannot choose them. It prints the ids and the
   link key. It also gives the agent its own post-call webhook to `$BROKER/a/<agent>/ended`,
   with a third key. For a line made before that existed:
   ```bash
   BROKER=… BROKER_ADMIN_TOKEN=… ELEVENLABS_API_KEY=… scripts/provision.py --record <agent> <elevenlabs agent id>
   ```
2. **Twilio number.** Buy a number, then import it into ElevenLabs and assign it:
   ```bash
   ELEVENLABS_API_KEY=… TWILIO_ACCOUNT_SID=… TWILIO_AUTH_TOKEN=… \
     scripts/attach-number.py <+number> <elevenlabs agent id> "<label>"
   ```
3. **Enso.** On the installation, set `phone` in `config.json` and restart the service:
   ```json
   "phone": {
     "enabled": true,
     "broker": "$BROKER/a/<agent>",
     "token": "<link key>",
     "callers": { "+16045550123": { "name": "Shawn", "as": "slack:dm:U…" } },
     "summary": ["sh", "-c", "lore status --context <context> | awk '/^## /{exit} {print}'"],
     "record": ["sh", "-c", "lore doc add \"$ENSO_CALL_FILE\" --title \"$ENSO_CALL_TITLE\" --from \"$ENSO_CALL_FROM\" --date \"$ENSO_CALL_DATE\" --context <context>"]
   }
   ```
   `summary` is optional: its output opens every call's briefing, so here the agent answers
   with Lore's latest status summary already loaded. `record` is optional too: it files
   each finished call's transcript in Lore, where it is folded like any other document.
   `enso phone status` shows each caller
   and what a call would open with; the service log says `phone link connected`.

Turn a line off with `enso config set phone.enabled false` and a service restart. The
number and the ElevenLabs agent are untouched.

## Not built yet

- A spoken PIN. Caller ID can be forged; pair only numbers you would trust with that
  person's chat access.
- Buying the number from the script.
- Outbound calls.
