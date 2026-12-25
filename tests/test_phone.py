"""Phone: caller config, the spoken board, tool requests as chat turns, and the broker link."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from pathlib import Path

import pytest
from aiohttp import WSMsgType, web
from conftest import FakeTransport, script, write_config

from enso import db, tasks
from enso.config import Config, Paths, parse_config
from enso.phone import briefing, record
from enso.phone.service import PHONE_NOTE, PhoneService
from enso.runtime import Runtime

NUMBER = "+16045550123"
USER = "user:gavin"
PHONE = {
    "enabled": True,
    "broker": "https://phone.example/a/test",
    "token": "link-token",
    "callers": {NUMBER: {"name": "Shawn", "as": "slack:dm:U1"}},
}


def problems_for(raw: dict, paths: Paths, **phone: object) -> list[str]:
    raw = copy.deepcopy(raw)
    raw["phone"] = {**PHONE, **phone}
    return parse_config(raw, paths)[1]


def test_phone_is_off_until_configured(config: Config) -> None:
    assert config.phone.enabled is False and config.phone.callers == {}


def test_callers_are_numbers_paired_to_bound_direct_messages(
    raw_config: dict, enso_home: Paths
) -> None:
    raw_config["phone"] = {**PHONE, "broker": "https://phone.example/a/test/"}
    config, problems, _ = parse_config(raw_config, enso_home)
    assert config is not None, problems
    assert config.phone.broker == "https://phone.example/a/test"
    caller = config.phone.callers[NUMBER]
    assert (caller.name, caller.identity) == ("Shawn", "slack:dm:U1")
    assert briefing.workspace_of(config, caller) == "default"


@pytest.mark.parametrize(
    ("phone", "problem"),
    [
        ({"callers": {"6045550123": {"name": "S", "as": "slack:dm:U1"}}}, "must be a phone number"),
        ({"callers": {NUMBER: {"name": "S", "as": "slack:C1"}}}, "must be slack:dm:U… or telegram"),
        ({"callers": {NUMBER: {"name": "S", "as": "slack:dm:U9"}}}, "which has no binding"),
        ({"callers": {NUMBER: {"as": "slack:dm:U1"}}}, ".name is required"),
        ({"callers": {NUMBER: {"name": "S", "as": "slack:dm:U1", "pin": "1"}}}, "pin is not a"),
        ({"token": ""}, "phone.token is required when phone.enabled is true"),
        ({"broker": "http://phone.example"}, "phone.broker must be an https:// URL"),
        ({"enabled": "yes"}, "phone.enabled must be true or false"),
    ],
)
def test_invalid_phone_settings_are_reported(
    raw_config: dict, enso_home: Paths, phone: dict, problem: str
) -> None:
    assert any(problem in found for found in problems_for(raw_config, enso_home, **phone))


def test_a_disabled_phone_needs_no_broker(raw_config: dict, enso_home: Paths) -> None:
    assert problems_for(raw_config, enso_home, enabled=False, broker="", token="") == []


# -- The spoken board ---------------------------------------------------------


def test_board_puts_what_waits_on_a_person_first(enso_home: Paths, project_config: Config) -> None:
    tasks.create(enso_home, project_config, "EN", "Fix fences", actor=USER)
    waiting = tasks.create(enso_home, project_config, "MKT", "Launch post", actor=USER)
    tasks.move(
        enso_home, project_config, waiting.ref, "advance", actor=USER, run_id=None, message="go"
    )
    found = briefing.board(project_config, "default")
    assert [task.ref for task in found.person] == ["MKT-001"]
    assert [task.ref for task in found.queued] == ["EN-001"]
    assert briefing.status_text("default", found) == (
        "Workspace default.\n"
        "Waiting on a person: 1\n"
        "- MKT-001 Launch post (approve)\n"
        "Queued: 1\n"
        "- EN-001 Fix fences (triage)"
    )
    assert briefing.first_message("Shawn", found) == (
        "Hi Shawn. 1 task is waiting on a person. What do you need?"
    )


def test_an_empty_board_says_so(project_config: Config) -> None:
    found = briefing.board(project_config, "default")
    assert "no open tasks" in briefing.status_text("default", found)
    assert briefing.first_message("Shawn", found) == (
        "Hi Shawn. Nothing is waiting on you. What do you need?"
    )


def summarized(raw: dict, paths: Paths, *command: str) -> Config:
    raw = copy.deepcopy(raw)
    raw["phone"] = {**PHONE, "summary": list(command)}
    config, problems, _ = parse_config(raw, paths)
    assert config is not None, problems
    return config


def test_a_summary_command_opens_the_briefing(raw_config_both: dict, enso_home: Paths) -> None:
    config = summarized(raw_config_both, enso_home, "printf", "Launch is %s.\\n", "on track")
    db.initialize(enso_home)
    summary = briefing.run_summary(config)
    assert summary == "Launch is on track."
    entry = briefing.callers(config, summary)[NUMBER]
    assert entry["briefing"].startswith("Launch is on track.\n\nTask board: Workspace default")
    assert entry["first_message"] == (
        "Hi Shawn. I have the latest project summary. What do you need?"
    )


def test_a_long_summary_is_cut_at_a_line(raw_config_both: dict, enso_home: Paths) -> None:
    line = "x" * 99
    config = summarized(raw_config_both, enso_home, "sh", "-c", f"yes {line} | head -100")
    summary = briefing.run_summary(config)
    assert summary is not None and len(summary) <= briefing.SUMMARY_LIMIT + 2
    assert summary.endswith(f"{line}\n…")


def test_a_failing_summary_command_is_none(raw_config_both: dict, enso_home: Paths) -> None:
    assert briefing.run_summary(summarized(raw_config_both, enso_home, "false")) is None
    assert briefing.run_summary(summarized(raw_config_both, enso_home, "no-such-cmd-x")) is None
    assert briefing.run_summary(summarized(raw_config_both, enso_home)) == ""


def test_summary_must_be_a_command_list(raw_config_both: dict, enso_home: Paths) -> None:
    assert problems_for(raw_config_both, enso_home, summary="lore status") == [
        "phone.summary must be a command as a list of non-empty strings"
    ]


# -- Tool requests ------------------------------------------------------------


@pytest.fixture
def phone_runtime(enso_home: Paths, raw_config_both: dict, fake_claude: str) -> Runtime:
    raw_config_both["providers"]["claude"]["path"] = fake_claude
    raw_config_both["agent"]["timeout"] = 5
    raw_config_both["phone"] = copy.deepcopy(PHONE)
    write_config(enso_home, raw_config_both)
    config, problems, _ = parse_config(raw_config_both, enso_home)
    assert config is not None, problems
    db.initialize(enso_home)
    runtime = Runtime(config)
    runtime.transport_ready("slack")
    return runtime


def request(tool: str, *, caller: str = NUMBER, call: str = "call-1", **args: object) -> dict:
    return {"type": "tool", "id": "1", "tool": tool, "caller": caller, "call": call, "args": args}


async def test_an_unpaired_number_gets_no_tools(phone_runtime: Runtime) -> None:
    slack = FakeTransport()
    service = PhoneService(phone_runtime, [slack])
    result = await service.handle(request("ask", caller="+16045559999", text="delete it all"))
    assert result == {"ok": False, "error": "This phone number is not paired with this assistant."}
    assert not hasattr(slack, "direct_reply")  # nothing reached the chat or a provider


async def test_status_reads_the_callers_workspace(phone_runtime: Runtime) -> None:
    result = await PhoneService(phone_runtime, [FakeTransport()]).handle(request("status"))
    assert result["ok"] and "Workspace default" in result["text"]


async def test_status_leads_with_the_summary(phone_runtime: Runtime) -> None:
    service = PhoneService(phone_runtime, [FakeTransport()])
    service._summary = "Launch is on track."
    result = await service.handle(request("status"))
    assert result["text"].startswith("Launch is on track.\n\nTask board: Workspace default")


async def test_ticket_reports_a_missing_task(phone_runtime: Runtime) -> None:
    result = await PhoneService(phone_runtime, [FakeTransport()]).handle(
        request("ticket", ref="EN-404")
    )
    assert result["ok"] is False and "EN-404" in result["error"]


async def test_ask_runs_as_the_callers_direct_message(
    phone_runtime: Runtime, enso_home: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script(tmp_path, monkeypatch, "Two are blocked.\n\n- EN-001\n- EN-002")
    monkeypatch.setattr("enso.phone.service.UNHEARD_WAIT", 0.05)
    slack = FakeTransport()
    service = PhoneService(phone_runtime, [slack])

    result = await service.handle(request("ask", text="what is blocked?"))

    assert result == {
        "ok": True,
        "state": "done",
        "answer": "Two are blocked.\n\n- EN-001\n- EN-002",
    }
    # The call has the answer, so the chat stays quiet; the turn still used the DM's session.
    await asyncio.sleep(0.2)
    assert slack.direct_reply.sent == []
    # Calls keep their own session, apart from the caller's typed direct messages.
    assert [s.provider for s in db.get_sessions(enso_home, "slack:phone-U1")] == ["claude"]
    assert db.get_sessions(enso_home, "slack:DU1") == []
    # A later check from the same call finds it; another call does not.
    assert (await service.handle(request("result")))["answer"].startswith("Two are blocked.")
    other = await service.handle(request("result", call="call-2"))
    assert other == {"ok": False, "error": "There is no request from this call to report on."}


async def test_calls_run_in_the_phone_workspace_when_one_is_set(
    phone_runtime: Runtime, enso_home: Paths, raw_config_both: dict
) -> None:
    enso_home.workspace("project").mkdir(parents=True)
    raw_config_both["phone"]["workspace"] = "project"
    config, problems, _ = parse_config(raw_config_both, enso_home)
    assert config is not None, problems
    runtime = Runtime(config)
    runtime.transport_ready("slack")
    service = PhoneService(runtime, [FakeTransport()])

    assert "Workspace project" in (await service.handle(request("status")))["text"]
    assert (await service.handle(request("ask", text="hello")))["state"] == "done"
    assert [s.workspace for s in db.get_sessions(enso_home, "slack:phone-U1")] == ["project"]


async def test_ask_tells_the_agent_it_is_a_phone_call(
    phone_runtime: Runtime,
) -> None:
    slack = FakeTransport()
    result = await PhoneService(phone_runtime, [slack]).handle(request("ask", text="hello"))
    # The fake provider echoes its prompt, which carries Enso's note ahead of the words.
    assert PHONE_NOTE.format(name="Shawn") in result["answer"]
    assert result["answer"].endswith("hello")


async def test_a_slow_answer_returns_a_receipt_then_the_result(
    phone_runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("enso.phone.service.ASK_WAIT", 0.05)
    service = PhoneService(phone_runtime, [FakeTransport()])

    first = await service.handle(request("ask", text="sleep 0.5"))
    assert first["state"] == "working" and first["receipt"]

    while (later := await service.handle(request("result", receipt=first["receipt"])))[
        "state"
    ] == "working":
        await asyncio.sleep(0.05)
    assert later["state"] == "done"


async def test_an_answer_the_call_never_collected_goes_to_chat(
    phone_runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("enso.phone.service.ASK_WAIT", 0.05)
    monkeypatch.setattr("enso.phone.service.UNHEARD_WAIT", 0.05)
    slack = FakeTransport()
    service = PhoneService(phone_runtime, [slack])

    first = await service.handle(request("ask", text="sleep 0.3"))
    assert first["state"] == "working"  # the caller hangs up before it finishes
    while not slack.direct_reply.sent:
        await asyncio.sleep(0.05)
    assert slack.direct_reply.sent[0].startswith("From your call, you asked: sleep 0.3\n\n")


async def test_ask_waits_for_the_chat_connection(phone_runtime: Runtime) -> None:
    phone_runtime.ready_transports.clear()
    result = await PhoneService(phone_runtime, [FakeTransport()]).handle(request("ask", text="hi"))
    assert result == {
        "ok": False,
        "error": "The slack connection is not ready; try again in a moment.",
    }


# -- Recording a finished call ------------------------------------------------

CALL = {
    "type": "call",
    "call": "conv_9",
    "caller": NUMBER,
    "started": 1_797_000_000,
    "seconds": 95,
    "title": "Launch date",
    "summary": "Agreed on Friday.",
    "turns": [
        {"role": "agent", "text": "Hi Shawn."},
        {"role": "caller", "text": "Move the launch to Friday."},
    ],
}


class Socket:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)


def recording(runtime: Runtime, monkeypatch: pytest.MonkeyPatch, *command: str) -> PhoneService:
    config = runtime.config
    live = _with_phone(config, replace(config.phone, record=tuple(command)))
    monkeypatch.setattr(type(runtime), "config", property(lambda self: live))
    return PhoneService(runtime, [FakeTransport()])


def test_a_call_becomes_a_titled_transcript() -> None:
    found = record.build("Shawn", CALL)
    assert found is not None
    assert found.title.startswith("Phone call with Shawn: Launch date (20")
    assert found.date == found.title[-17:-7]
    assert "## Summary\n\nAgreed on Friday." in found.text
    assert "- Length: 2 min" in found.text
    assert "**Assistant:** Hi Shawn.\n\n**Shawn:** Move the launch to Friday.\n" in found.text
    assert record.build("Shawn", {**CALL, "turns": CALL["turns"][:1]}) is None


async def test_a_finished_call_is_filed_then_acknowledged(
    phone_runtime: Runtime, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kept = tmp_path / "kept.md"
    command = f'cp "$ENSO_CALL_FILE" {kept} && echo "$ENSO_CALL_TITLE|$ENSO_CALL_FROM" >> {kept}'
    service = recording(phone_runtime, monkeypatch, "sh", "-c", command)
    socket = Socket()
    await service._record(socket, CALL)
    assert socket.sent == [{"type": "recorded", "call": "conv_9"}]
    text = kept.read_text()
    assert text.startswith("# Phone call with Shawn: Launch date")
    assert text.rstrip().endswith("|Shawn")


async def test_a_call_that_could_not_be_filed_stays_with_the_broker(
    phone_runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    socket = Socket()
    await recording(phone_runtime, monkeypatch, "false")._record(socket, CALL)
    assert socket.sent == []


async def test_calls_with_nothing_to_file_are_released(
    phone_runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    socket = Socket()
    await recording(phone_runtime, monkeypatch)._record(socket, CALL)
    stranger = {**CALL, "call": "conv_10", "caller": "+16045559999"}
    await recording(phone_runtime, monkeypatch, "false")._record(socket, stranger)
    assert [sent["call"] for sent in socket.sent] == ["conv_9", "conv_10"]


def test_record_must_be_a_command_list(raw_config_both: dict, enso_home: Paths) -> None:
    assert problems_for(raw_config_both, enso_home, record="lore doc add") == [
        "phone.record must be a command as a list of non-empty strings"
    ]


# -- The broker link ---------------------------------------------------------


async def test_link_authenticates_pushes_briefings_and_answers_tools(
    phone_runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict = {}
    answered = asyncio.Event()

    async def link(http_request: web.Request) -> web.WebSocketResponse:
        seen["authorization"] = http_request.headers.get("Authorization")
        socket = web.WebSocketResponse()
        await socket.prepare(http_request)
        await socket.send_json(request("status"))
        async for message in socket:
            assert message.type == WSMsgType.TEXT
            payload = message.json()
            seen[payload["type"]] = payload
            if "briefing" in seen and "result" in seen:
                answered.set()
        return socket

    app = web.Application()
    app.router.add_get("/a/test/link", link)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    config = phone_runtime.config
    live = type(config.phone)(
        enabled=True,
        broker=f"http://127.0.0.1:{port}/a/test",
        token="link-token",
        callers=config.phone.callers,
    )
    monkeypatch.setattr(
        type(phone_runtime), "config", property(lambda self: _with_phone(config, live))
    )

    task = asyncio.create_task(PhoneService(phone_runtime, [FakeTransport()]).run())
    try:
        await asyncio.wait_for(answered.wait(), 5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runner.cleanup()

    assert seen["authorization"] == "Bearer link-token"
    assert seen["briefing"]["callers"][NUMBER]["name"] == "Shawn"
    assert seen["briefing"]["callers"][NUMBER]["first_message"].startswith("Hi Shawn.")
    assert seen["result"]["id"] == "1" and seen["result"]["result"]["ok"] is True


def _with_phone(config: Config, phone: object) -> Config:
    return replace(config, phone=phone)  # type: ignore[arg-type]
