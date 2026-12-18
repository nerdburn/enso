#!/usr/bin/env python3
"""Import a Twilio number into ElevenLabs and assign it to an agent.

    ELEVENLABS_API_KEY=… TWILIO_ACCOUNT_SID=… TWILIO_AUTH_TOKEN=… \
        scripts/attach-number.py <+number> <elevenlabs agent id> <label>
"""

import json
import os
import sys
import urllib.error
import urllib.request

ELEVEN = "https://api.elevenlabs.io/v1/convai"


def call(method: str, path: str, body: dict) -> dict:
    request = urllib.request.Request(
        f"{ELEVEN}{path}",
        json.dumps(body).encode(),
        {"content-type": "application/json", "xi-api-key": os.environ["ELEVENLABS_API_KEY"]},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        sys.exit(f"{method} {path}: {error.code} {error.read().decode()[:600]}")


def main() -> None:
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    number, agent_id, label = sys.argv[1:]
    created = call(
        "POST",
        "/phone-numbers",
        {
            "provider": "twilio",
            "phone_number": number,
            "label": label,
            "sid": os.environ["TWILIO_ACCOUNT_SID"],
            "token": os.environ["TWILIO_AUTH_TOKEN"],
            "enable_sms": False,
        },
    )
    number_id = created["phone_number_id"]
    # Assigned in a second step so a failed import and a failed assignment read differently.
    call("PATCH", f"/phone-numbers/{number_id}", {"agent_id": agent_id})
    print(json.dumps({"phone_number_id": number_id, "number": number, "agent_id": agent_id}))


if __name__ == "__main__":
    main()
