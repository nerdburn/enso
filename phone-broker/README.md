# Enso phone broker

The public address a voice provider calls for an Enso agent's phone line. Fleet VMs are
private, so each installation dials out to this broker and the broker relays. One
deployment serves every agent. Enso's `docs/phone.md` owns the protocol and the tools.

```
caller → Twilio number → ElevenLabs agent ──webhooks──▶ broker ◀──WebSocket── Enso on the VM
```

| Route | Caller | Auth |
| --- | --- | --- |
| `PUT /admin/a/<agent>` `{link, webhook}` | operator | `Authorization: Bearer <ADMIN_TOKEN>` |
| `GET /a/<agent>/link` (WebSocket) | Enso | `Authorization: Bearer <link key>` |
| `POST /a/<agent>/start` | ElevenLabs, when a call starts | `x-phone-secret: <webhook key>` |
| `POST /a/<agent>/tool/<status\|ticket\|ask\|result>` | ElevenLabs, during a call | `x-phone-secret: <webhook key>` |

Each agent has its own Durable Object holding SHA-256 hashes of its two keys, the latest
briefing Enso sent, and the link socket. The broker stores no audio or transcripts. A
tool waits up to 20 seconds for Enso; with no installation linked it answers that the
assistant is offline.

`start` answers from the stored briefing, so a call opens without waiting on the VM. An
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

## Add an agent (by hand, until bootstrap does it)

1. **Keys.** Generate two random strings and register them:
   ```bash
   curl -X PUT "$BROKER/admin/a/<agent>" -H "Authorization: Bearer $ADMIN_TOKEN" \
     -d '{"link": "<link key>", "webhook": "<webhook key>"}'
   ```
   `<agent>` is lowercase letters, digits and hyphens. Running it again rotates both keys.
2. **Enso.** On the installation, set `phone` in `config.json` and restart the service:
   ```json
   "phone": {
     "enabled": true,
     "broker": "$BROKER/a/<agent>",
     "token": "<link key>",
     "callers": { "+16045550123": { "name": "Shawn", "as": "slack:dm:U…" } }
   }
   ```
   `enso phone status` shows each caller and what a call would open with.
3. **ElevenLabs agent.** Create an agent whose system prompt is
   [`voice-prompt.md`](voice-prompt.md). It uses three dynamic variables:
   `caller_name`, `caller_known`, `briefing`.
   - In the workspace's secrets, store the webhook key. In the agent's settings, set the
     conversation-initiation webhook to `$BROKER/a/<agent>/start` with header
     `x-phone-secret` set to that secret, and turn on fetching initiation data for Twilio calls.
   - In the agent's Security tab, allow overriding the **first message**.
   - Add four webhook (server) tools, each `POST $BROKER/a/<agent>/tool/<name>` with the
     same `x-phone-secret` header. Every tool's body includes `caller_id` bound to the
     system variable `system__caller_id` and `conversation_id` bound to
     `system__conversation_id`, so the model cannot choose them. The model fills in:

     | Tool | Body field the model fills |
     | --- | --- |
     | `status` | none |
     | `ticket` | `ref`: the task reference |
     | `ask` | `text`: the caller's question or request |
     | `result` | `receipt`: optional, from an earlier `ask` |

     Give `ask` a response timeout of at least 20 seconds.
4. **Twilio number.** Buy a number, import it in ElevenLabs' Phone Numbers tab with the
   Twilio SID and auth token, and assign it to the agent.

Turn a line off with `enso config set phone.enabled false` and a service restart. The
number and the ElevenLabs agent are untouched.

## Not built yet

- A spoken PIN. Caller ID can be forged; pair only numbers you would trust with that
  person's chat access.
- `PHONE=on|off` in an agent's conf, with number purchase and ElevenLabs setup from `bootstrap.sh`.
- Call transcripts in Enso, and outbound calls.
