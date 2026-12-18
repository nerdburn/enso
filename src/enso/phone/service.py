"""The phone link: one outbound connection to the broker, answering a voice agent's tools.

The broker faces the voice provider on the public internet; this installation only dials
out, as it does for Slack. A caller is a phone number paired to a chat identity. Their
spoken request runs as a turn admitted by that identity, in ``phone.workspace`` or else the
identity's own workspace, with a session kept for that caller's calls. The answer goes to
the call, not the chat; it is posted to the chat only when the call never collected it.

Caller ID is not proof of who is calling. The broker passes the number the phone network
reported; treat the pairing as a convenience for trusted numbers until a spoken PIN exists.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..config import Config, PhoneCaller
from ..outbound import OutboundMessage
from ..tasks import TaskError
from ..transports import Reply, Transport, Turn
from . import briefing, record

if TYPE_CHECKING:
    from ..runtime import Runtime

log = logging.getLogger(__name__)

ASK_WAIT = 8.0  # seconds a tool holds for an answer before it reports "working" instead
UNHEARD_WAIT = 180.0  # seconds a finished answer waits for the call before going to chat
SPOKEN_LIMIT = 4000  # characters of an answer handed to the voice agent
KEPT_ASKS = 50
BRIEFING_INTERVAL = 60.0
SUMMARY_INTERVAL = 600.0
RECONNECT_MAX = 60.0
QUEUED_PREFIX = "Queued (#"

PHONE_NOTE = (
    "[Phone — written by Enso]\n"
    "{name} said this on a phone call and will hear your reply read aloud; it is not "
    "posted to this chat. Answer in a few plain spoken sentences, with no Markdown, links, "
    "lists, or code. Lead with the answer and keep only the detail worth saying aloud."
)


@dataclass
class Ask:
    """One spoken request and what became of it."""

    receipt: str
    call: str
    started: float
    timeout: int
    answer: str = ""
    notice: str = ""  # the last plain send: a queue position, an error, or "(No response)"
    heard: bool = False  # the call collected the outcome, so the chat does not need it
    done: asyncio.Event = field(default_factory=asyncio.Event)

    def result(self) -> dict[str, Any]:
        """The outcome for the call; collecting a finished one marks it heard."""
        if self.answer:
            self.heard = True
            return {"state": "done", "answer": spoken(self.answer)}
        if self.notice and not self.notice.startswith(QUEUED_PREFIX):
            self.heard = True
            return {"state": "failed", "answer": spoken(self.notice)}
        if self.timeout and time.monotonic() - self.started > self.timeout:
            return {"state": "failed", "answer": "It did not finish in time."}
        return {
            "state": "working",
            "receipt": self.receipt,
            "note": "Still working. Stay on the line with the caller and call the result "
            "tool again; it waits for the answer.",
        }


def spoken(text: str) -> str:
    """An answer bounded for speech; the chat has the rest."""
    text = text.strip()
    if len(text) <= SPOKEN_LIMIT:
        return text
    return text[:SPOKEN_LIMIT].rsplit(" ", 1)[0] + " … (The rest was too long to read out.)"


class PhoneReply(Reply):
    """Holds a phone request's outcome for the call and keeps the chat quiet.

    Progress, the answer and errors are recorded, not posted. Files cannot be read
    aloud, so they still go to the caller's chat.
    """

    def __init__(self, inner: Reply, ask: Ask):
        self._inner = inner
        self._ask = ask
        self.limit = inner.limit
        self.rich_format = inner.rich_format

    async def send(self, text: str) -> str:
        self._ask.notice = text
        if not text.startswith(QUEUED_PREFIX):
            self._ask.done.set()
        return ""

    async def send_rich(self, message: OutboundMessage) -> str:
        return await self.send(message.fallback_text)

    async def deliver(self, text: str, message: OutboundMessage | None = None) -> None:
        self._ask.answer = text.strip() or (message.fallback_text if message else "")
        self._ask.done.set()

    async def send_file(self, path: str, caption: str = "") -> str:
        return await self._inner.send_file(path, caption)

    async def status_post(self, text: str) -> str:
        return ""

    async def status_edit(self, message_id: str, text: str) -> None:
        return None

    async def status_delete(self, message_id: str) -> None:
        return None

    async def typing(self) -> None:
        return None

    def origin_env(self) -> dict[str, str]:
        return self._inner.origin_env()


class PhoneError(Exception):
    """A refusal the voice agent can say to the caller."""


class PhoneService:
    """Answers tool requests for paired callers and keeps the broker's briefing current."""

    def __init__(self, runtime: Runtime, transports: list[Transport]):
        self.runtime = runtime
        self._transports = {transport.name: transport for transport in transports}
        self._asks: OrderedDict[str, Ask] = OrderedDict()
        self._summary = ""  # the last output of phone.summary, kept through failures
        self._unheard: set[asyncio.Task[None]] = set()
        self._recording: set[str] = set()  # calls whose record command is running

    # -- Tools ----------------------------------------------------------------

    async def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        """One tool request from the broker; never raises for a caller's mistake."""
        tool = str(request.get("tool") or "")
        args = request.get("args")
        args = args if isinstance(args, dict) else {}
        config = self.runtime.config
        try:
            caller = self._caller(config, str(request.get("caller") or ""))
            workspace = briefing.workspace_of(config, caller)
            if workspace is None:
                raise PhoneError("This number's chat identity is no longer bound to a workspace.")
            if tool == "status":
                found = await asyncio.to_thread(briefing.board, config, workspace)
                status = briefing.status_text(workspace, found)
                return {"ok": True, "text": briefing.with_summary(self._summary, status)}
            if tool == "ticket":
                text = await asyncio.to_thread(
                    briefing.task_text, config, workspace, str(args.get("ref") or "")
                )
                return {"ok": True, "text": text}
            if tool == "ask":
                return await self._ask(
                    config, caller, workspace, request, str(args.get("text") or "")
                )
            if tool == "result":
                return await self._result(
                    str(request.get("call") or ""), str(args.get("receipt") or "")
                )
            raise PhoneError(f"There is no {tool or 'unnamed'} tool.")
        except (PhoneError, TaskError) as exc:
            return {"ok": False, "error": str(exc)}

    @staticmethod
    def _caller(config: Config, number: str) -> PhoneCaller:
        caller = config.phone.callers.get(number)
        if caller is None:
            raise PhoneError("This phone number is not paired with this assistant.")
        return caller

    async def _ask(
        self,
        config: Config,
        caller: PhoneCaller,
        workspace: str,
        request: dict[str, Any],
        text: str,
    ) -> dict[str, Any]:
        text = text.strip()
        if not text:
            raise PhoneError("Say what you want asked.")
        name, _, user_id = caller.identity.partition(":")
        user_id = user_id.removeprefix("dm:")
        transport = self._transports.get(name)
        if transport is None or name not in self.runtime.ready_transports:
            raise PhoneError(f"The {name} connection is not ready; try again in a moment.")
        _, inner = await transport.direct(user_id, caller.name)
        ask = Ask(
            receipt=uuid.uuid4().hex[:8],
            call=str(request.get("call") or ""),
            started=time.monotonic(),
            timeout=config.agent_timeout,
        )
        self._asks[ask.receipt] = ask
        while len(self._asks) > KEPT_ASKS:
            self._asks.popitem(last=False)
        # The caller's identity admits the turn, but calls keep a conversation of their own:
        # one session per caller across calls, apart from what they type in the chat.
        turn = Turn(
            transport=name,
            channel=f"phone-{user_id}",
            thread=None,
            message_id=f"phone-{ask.receipt}",
            user_id=user_id,
            user_name=caller.name,
            text=text,
            is_dm=True,
            context=PHONE_NOTE.format(name=caller.name),
            channel_name="phone",
            workspace=workspace,
        )
        await self.runtime.submit(turn, PhoneReply(inner, ask))
        task = asyncio.create_task(self._post_unheard(inner, ask, text), name="phone:unheard")
        self._unheard.add(task)
        task.add_done_callback(self._unheard.discard)
        return {"ok": True, **await self._wait(ask)}

    @staticmethod
    async def _wait(ask: Ask) -> dict[str, Any]:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(ask.done.wait(), ASK_WAIT)
        return ask.result()

    @staticmethod
    async def _post_unheard(inner: Reply, ask: Ask, text: str) -> None:
        """Post an outcome the call never collected, so a hang-up does not lose it."""
        await ask.done.wait()
        await asyncio.sleep(UNHEARD_WAIT)
        if not ask.heard and (outcome := ask.answer or ask.notice):
            await inner.deliver(f"From your call, you asked: {text}\n\n{outcome}")

    async def _result(self, call: str, receipt: str) -> dict[str, Any]:
        ask = self._asks.get(receipt)
        if ask is None:
            # The voice agent may not repeat a receipt exactly; fall back to this call's latest.
            ask = next((a for a in reversed(self._asks.values()) if a.call == call), None)
        if ask is None or ask.call != call:
            raise PhoneError("There is no request from this call to report on.")
        return {"ok": True, **await self._wait(ask)}

    # -- Link -----------------------------------------------------------------

    async def run(self) -> None:
        """Hold the broker connection for the life of the service, reconnecting on loss."""
        import aiohttp

        summarizer = asyncio.create_task(self._refresh_summary(), name="phone:summary")
        try:
            await self._link(aiohttp)
        finally:
            summarizer.cancel()
            await asyncio.gather(summarizer, return_exceptions=True)

    async def _refresh_summary(self) -> None:
        """Rerun the summary command on a timer so a call opens with a recent one."""
        while True:
            found = await asyncio.to_thread(briefing.run_summary, self.runtime.config)
            if found is not None:
                self._summary = found
            await asyncio.sleep(SUMMARY_INTERVAL)

    async def _link(self, aiohttp: Any) -> None:
        delay = 1.0
        while True:
            phone = self.runtime.config.phone
            try:
                async with (
                    aiohttp.ClientSession() as session,
                    session.ws_connect(
                        f"{phone.broker}/link",
                        headers={"Authorization": f"Bearer {phone.token}"},
                        heartbeat=20,
                    ) as socket,
                ):
                    log.info("phone link connected")
                    delay = 1.0
                    await self._serve(socket)
                log.info("phone link closed")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # aiohttp reports the URL and status here, never the Authorization header.
                log.warning("phone link failed: %s", exc or type(exc).__name__)
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX)

    async def _serve(self, socket: Any) -> None:
        pending: set[asyncio.Task[None]] = set()
        pusher = asyncio.create_task(self._push_briefings(socket), name="phone:briefing")
        try:
            async for message in socket:
                if message.type.name != "TEXT":
                    continue
                try:
                    request = json.loads(message.data)
                except ValueError:
                    continue
                if not isinstance(request, dict):
                    continue
                if request.get("type") == "tool":
                    task = asyncio.create_task(self._answer(socket, request), name="phone:tool")
                elif request.get("type") == "call":
                    task = asyncio.create_task(self._record(socket, request), name="phone:record")
                else:
                    continue
                pending.add(task)
                task.add_done_callback(pending.discard)
        finally:
            for task in (pusher, *pending):
                task.cancel()
            await asyncio.gather(pusher, *pending, return_exceptions=True)

    async def _answer(self, socket: Any, request: dict[str, Any]) -> None:
        try:
            result = await self.handle(request)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("phone tool %s failed", request.get("tool"))
            result = {"ok": False, "error": "Something went wrong handling that."}
        await socket.send_json({"type": "result", "id": request.get("id"), "result": result})

    async def _record(self, socket: Any, call: dict[str, Any]) -> None:
        """File a finished call, then tell the broker to stop holding it.

        A call with nothing to file is acknowledged too. One whose command failed is not,
        so the broker sends it again when the link next connects.
        """
        call_id = str(call.get("call") or "")
        if not call_id or call_id in self._recording:
            return
        config = self.runtime.config
        caller = config.phone.callers.get(str(call.get("caller") or ""))
        found = record.build(caller.name, call) if caller and config.phone.record else None
        if found is not None:
            self._recording.add(call_id)
            try:
                filed = await asyncio.to_thread(record.run, config, found)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("could not record phone call %s", call_id)
                filed = False
            finally:
                self._recording.discard(call_id)
            if not filed:
                return
            log.info("recorded phone call %s: %s", call_id, found.title)
        await socket.send_json({"type": "recorded", "call": call_id})

    async def _push_briefings(self, socket: Any) -> None:
        """Send the callers' briefings on connect and again whenever they change."""
        sent = ""
        while True:
            try:
                payload = await asyncio.to_thread(
                    briefing.callers, self.runtime.config, self._summary
                )
            except Exception:
                log.exception("could not build the phone briefing")
            else:
                digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
                if digest != sent:
                    await socket.send_json({"type": "briefing", "callers": payload})
                    sent = digest
            await asyncio.sleep(BRIEFING_INTERVAL)
