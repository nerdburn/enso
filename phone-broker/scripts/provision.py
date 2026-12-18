#!/usr/bin/env python3
"""Give one Enso agent a phone line: broker keys, then an ElevenLabs agent and its tools.

    BROKER=https://… BROKER_ADMIN_TOKEN=… ELEVENLABS_API_KEY=… scripts/provision.py <agent>

Prints JSON with the ElevenLabs ids and the link key Enso needs in `phone.token`. It always
creates new ElevenLabs resources and rotates the agent's broker keys; it does not buy or
import a phone number.
"""

import json
import os
import secrets
import sys
import urllib.error
import urllib.request
from pathlib import Path

ELEVEN = "https://api.elevenlabs.io/v1/convai"
PROMPT = Path(__file__).resolve().parent.parent / "voice-prompt.md"

# name -> (description, timeout seconds, model-filled fields {name: (description, required)})
TOOLS = {
    "status": ("The caller's current task board: what is open, blocked and recently finished.", 20, {}),
    "ticket": (
        "One task by its reference, with its state and latest activity.",
        20,
        {"ref": ("The task reference exactly as spoken, such as EN-12.", True)},
    ),
    "ask": (
        "Send a question or a request to the agent. It has the project's code, tickets and "
        "memory. May answer at once or say it is still working.",
        30,
        {"text": ("The caller's question or request in their own words, with exact names.", True)},
    ),
    "result": (
        "The answer to an earlier ask that was still working.",
        20,
        {"receipt": ("The receipt an earlier ask returned, if there was one.", False)},
    ),
}


def call(method: str, url: str, headers: dict[str, str], body: dict) -> dict:
    request = urllib.request.Request(
        url,
        json.dumps(body).encode(),
        {"content-type": "application/json", "user-agent": "enso-phone-provision", **headers},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        sys.exit(f"{method} {url}: {error.code} {error.read().decode()[:600]}")


def tool_config(agent_url: str, secret_id: str, name: str) -> dict:
    description, timeout, fields = TOOLS[name]
    properties: dict[str, dict] = {
        # Bound by the platform, so the model cannot choose who is calling.
        "caller_id": {"type": "string", "dynamic_variable": "system__caller_id"},
        "conversation_id": {"type": "string", "dynamic_variable": "system__conversation_id"},
    }
    required = ["caller_id", "conversation_id"]
    for field, (hint, needed) in fields.items():
        properties[field] = {"type": "string", "description": hint}
        if needed:
            required.append(field)
    return {
        "type": "webhook",
        "name": name,
        "description": description,
        "response_timeout_secs": timeout,
        "api_schema": {
            "url": f"{agent_url}/tool/{name}",
            "method": "POST",
            "request_headers": {"x-phone-secret": {"secret_id": secret_id}},
            "request_body_schema": {"type": "object", "required": required, "properties": properties},
        },
    }


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    agent = sys.argv[1]
    broker = os.environ["BROKER"].rstrip("/")
    eleven = {"xi-api-key": os.environ["ELEVENLABS_API_KEY"]}
    agent_url = f"{broker}/a/{agent}"
    link, webhook = secrets.token_hex(32), secrets.token_hex(32)

    call(
        "PUT",
        f"{broker}/admin/a/{agent}",
        {"authorization": f"Bearer {os.environ['BROKER_ADMIN_TOKEN']}"},
        {"link": link, "webhook": webhook},
    )
    secret_id = call(
        "POST", f"{ELEVEN}/secrets", eleven, {"type": "new", "name": f"enso_phone_{agent}", "value": webhook}
    )["secret_id"]
    tool_ids = {
        name: call("POST", f"{ELEVEN}/tools", eleven, {"tool_config": tool_config(agent_url, secret_id, name)})["id"]
        for name in TOOLS
    }
    created = call(
        "POST",
        f"{ELEVEN}/agents/create",
        eleven,
        {
            "name": f"Enso phone: {agent}",
            "tags": ["enso-phone"],
            "conversation_config": {
                "agent": {
                    "first_message": "Hi. Give me a moment to check in.",
                    "language": "en",
                    "dynamic_variables": {
                        "dynamic_variable_placeholders": {
                            "caller_name": "",
                            "caller_known": "unknown",
                            "briefing": "No briefing has arrived yet. Use the status tool.",
                        }
                    },
                    "prompt": {
                        "prompt": PROMPT.read_text(),
                        "llm": os.environ.get("PHONE_LLM", "claude-haiku-5-5"),
                        "tool_ids": list(tool_ids.values()),
                        "built_in_tools": {
                            "end_call": {
                                "type": "system",
                                "name": "end_call",
                                "params": {"system_tool_type": "end_call"},
                            }
                        },
                    },
                }
            },
            "platform_settings": {
                "overrides": {
                    "conversation_config_override": {"agent": {"first_message": True}},
                    "enable_conversation_initiation_client_data_from_webhook": True,
                },
                "workspace_overrides": {
                    "conversation_initiation_client_data_webhook": {
                        "url": f"{agent_url}/start",
                        "request_headers": {"x-phone-secret": {"secret_id": secret_id}},
                    }
                },
            },
        },
    )
    print(
        json.dumps(
            {
                "agent": agent,
                "broker": agent_url,
                "link_key": link,
                "elevenlabs_agent_id": created["agent_id"],
                "elevenlabs_secret_id": secret_id,
                "elevenlabs_tool_ids": tool_ids,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
