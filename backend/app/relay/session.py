"""RelaySession: one per Conversation Relay WebSocket (SPEC 3, 5.3, 6, 8.1, 11).

Each reply runs as its own asyncio task so an `interrupt` (or a newer prompt) can cancel it.
Per-turn latency is logged as a `turn_latency` event. Once the leg has a case, every turn is
written to the transcript in the background, so the database never delays a reply.

Courier leg: orchestrator events (progress lines, "picked up", the outcome) are spoken by a
background task between replies, and `*<digits>#` on the keypad gives the stop number.
Recipient leg: after the agent calls end_call, the session sends Conversation Relay `end`.
"""

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from fastapi import WebSocket, WebSocketDisconnect

from app.agents.base import Agent
from app.config import Settings
from app.llm.gemini import FALLBACK_LINE, LLMError
from app.observability import bind_context, log_event
from app.orchestrator.events import LegEvent
from app.relay.chunker import TextChunker
from app.relay.protocol import (
    DtmfMessage,
    EndMessage,
    ErrorMessage,
    InfoMessage,
    InterruptMessage,
    PromptMessage,
    SetupMessage,
    TextMessage,
    parse_incoming,
)
from app.twilio_routes.security import check_ws_signature

POLICY_VIOLATION = 1008
MAX_KEYPAD_DIGITS = 6
# Before `end`, roughly let the last reply finish playing (to be checked on real calls:
# whether Twilio finishes speaking queued text by itself after `end`).
SPEECH_CHARS_PER_S = 15
END_GRACE_MAX_S = 6.0

# Session clean-ups still running (kept referenced so they aren't garbage-collected).
_CLEANUPS: set[asyncio.Task[None]] = set()

# (case_id, leg, speaker, text, interrupted)
TurnRecorder = Callable[[str, str, str, str, bool], Awaitable[None]]


def _no_case() -> str | None:
    return None


def _no_events() -> asyncio.Queue[LegEvent] | None:
    return None


def _no_end() -> str | None:
    return None


@dataclass
class Leg:
    """What a session talks with, built from the setup message.

    - `case_id`: the case the leg works on (the courier's is known once identify_stop ran).
    - `events` / `speak_event`: courier leg only; the orchestrator's event queue and how to
      phrase an event.
    - `end_reason`: recipient leg only; set once the agent called end_call.
    - `on_close`: runs when the WebSocket closes (e.g. the courier hung up).
    """

    agent: Agent
    case_id: Callable[[], str | None] = _no_case
    events: Callable[[], asyncio.Queue[LegEvent] | None] = _no_events
    speak_event: Callable[[LegEvent], AsyncIterator[str]] | None = None
    end_reason: Callable[[], str | None] = _no_end
    on_close: Callable[[], Awaitable[None]] | None = None


# Builds the leg for a session from its setup message; None rejects the session.
LegFactory = Callable[[SetupMessage], Leg | None]


def _ms(start: float, end: float | None) -> int | None:
    return None if end is None else round((end - start) * 1000)


def end_grace_s(last_reply: str) -> float:
    return min(len(last_reply) / SPEECH_CHARS_PER_S, END_GRACE_MAX_S) + 0.5


class RelaySession:
    def __init__(
        self,
        websocket: WebSocket,
        settings: Settings,
        leg_factory: LegFactory,
        recorder: TurnRecorder | None = None,
    ) -> None:
        self.ws = websocket
        self.settings = settings
        self.leg_factory = leg_factory
        self.recorder = recorder
        self.leg: Leg | None = None
        self.agent: Agent | None = None
        self.role: str | None = None
        self._turn: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._records: set[asyncio.Task[None]] = set()
        self._pump: asyncio.Task[None] | None = None
        self._pump_queue: asyncio.Queue[LegEvent] | None = None
        self._ending: asyncio.Task[None] | None = None
        self._keypad: str | None = None  # digits typed since "*", or None

    async def run(self) -> None:
        if not check_ws_signature(self.ws, self.settings):
            await self.ws.close(code=POLICY_VIOLATION)
            return
        await self.ws.accept()
        try:
            while True:
                raw = await self.ws.receive_text()
                message = parse_incoming(raw)
                if message is None:
                    log_event("relay_message_unparsed", logging.WARNING, raw=raw[:500])
                    continue
                if not await self._dispatch(message):
                    return
        except WebSocketDisconnect as exc:
            log_event("relay_disconnected", code=exc.code)
        finally:
            # In its own task and shielded: if this handler is cancelled (server shutdown,
            # or the framework tearing the socket down), the case still gets closed.
            cleanup = asyncio.create_task(self._close())
            _CLEANUPS.add(cleanup)
            cleanup.add_done_callback(_CLEANUPS.discard)
            await asyncio.shield(cleanup)

    async def _close(self) -> None:
        for task in (self._pump, self._ending):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self._cancel_turn()
        if self._records:
            await asyncio.wait(set(self._records))
        if self.leg is not None and self.leg.on_close is not None:
            try:
                await self.leg.on_close()
            except Exception as exc:
                log_event("leg_close_failed", logging.ERROR, error=str(exc))

    async def _dispatch(self, message: object) -> bool:
        """Handle one message; False means the session was closed."""
        if isinstance(message, SetupMessage):
            return await self._on_setup(message)
        if self.agent is None:
            log_event("relay_message_before_setup", logging.WARNING, type=type(message).__name__)
            return True
        if isinstance(message, PromptMessage):
            await self._on_prompt(message)
        elif isinstance(message, InterruptMessage):
            await self._on_interrupt(message)
        elif isinstance(message, DtmfMessage):
            await self._on_dtmf(message.digit)
        elif isinstance(message, ErrorMessage):
            log_event("relay_error", logging.ERROR, description=message.description)
        elif isinstance(message, InfoMessage):
            log_event("relay_info", info=message.model_dump())
        return True

    async def _on_setup(self, setup: SetupMessage) -> bool:
        expected = self.settings.twilio_account_sid
        if not expected or setup.accountSid != expected:
            log_event("relay_rejected", logging.WARNING, reason="accountSid mismatch")
            await self.ws.close(code=POLICY_VIOLATION)
            return False
        self.role = setup.customParameters.get("role", "courier")
        bind_context(
            session_id=setup.sessionId,
            call_sid=setup.callSid,
            leg=self.role,
            case_id=setup.customParameters.get("case_id"),
        )
        self.leg = self.leg_factory(setup)
        if self.leg is None:
            log_event("relay_rejected", logging.WARNING, reason="no leg for this session")
            await self.ws.close(code=POLICY_VIOLATION)
            return False
        self.agent = self.leg.agent
        log_event("relay_setup", direction=setup.direction)
        self._start_pump()  # the recipient leg has its case (and events) from the start
        return True

    async def _on_prompt(self, prompt: PromptMessage) -> None:
        if not prompt.last:
            return
        if self._ending is not None:
            log_event("caller_said_after_end", text=prompt.voicePrompt)
            return
        prompt_end = time.perf_counter()
        await self._cancel_turn()
        if self.leg is not None and self.leg.case_id():
            bind_context(case_id=self.leg.case_id())  # copied into the turn task
        log_event("caller_said", text=prompt.voicePrompt, lang=prompt.lang)
        assert self.agent is not None
        stream = self.agent.respond(prompt.voicePrompt)
        self._turn = asyncio.create_task(self._run_turn(stream, prompt_end, prompt.voicePrompt))

    async def _on_interrupt(self, interrupt: InterruptMessage) -> None:
        await self._cancel_turn()
        assert self.agent is not None
        self.agent.apply_interrupt(interrupt.utteranceUntilInterrupt)
        log_event(
            "caller_interrupted",
            heard=interrupt.utteranceUntilInterrupt,
            after_ms=interrupt.durationUntilInterruptMs,
        )

    async def _on_dtmf(self, digit: str) -> None:
        """`*` starts a stop number, digits follow, `#` sends it (SPEC 8.2)."""
        log_event("relay_dtmf", digit=digit)
        if digit == "*":
            self._keypad = ""
        elif digit.isdigit() and self._keypad is not None:
            self._keypad = (self._keypad + digit)[:MAX_KEYPAD_DIGITS]
        elif digit == "#" and self._keypad:
            text = f"(typed on keypad) stop {self._keypad}"
            self._keypad = None
            await self._on_prompt(PromptMessage(type="prompt", voicePrompt=text, last=True))

    async def _cancel_turn(self) -> None:
        turn, self._turn = self._turn, None
        if turn is not None and not turn.done():
            turn.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await turn

    async def _send_text(self, token: str, last: bool) -> None:
        async with self._send_lock:
            await self.ws.send_text(TextMessage(token=token, last=last).to_json())

    async def _run_turn(
        self, stream: AsyncIterator[str], start: float, caller_text: str | None
    ) -> None:
        """Speak one reply from `stream`: a reply to the caller (`caller_text`) or an
        orchestrator event (no caller text)."""
        assert self.agent is not None
        chunker = TextChunker()
        first_llm: float | None = None
        first_sent: float | None = None
        outcome = "ok"
        reply: list[str] = []
        try:
            async with contextlib.aclosing(stream):  # type: ignore[type-var]
                async for piece in stream:
                    first_llm = first_llm or time.perf_counter()
                    reply.append(piece)
                    ready = chunker.feed(piece)
                    if ready:
                        await self._send_text(ready, last=False)
                        first_sent = first_sent or time.perf_counter()
            await self._send_text(chunker.flush(), last=True)
            first_sent = first_sent or time.perf_counter()
        except LLMError:
            outcome = "fallback"
            reply.append(FALLBACK_LINE)
            await self._send_text(FALLBACK_LINE, last=True)
            first_sent = first_sent or time.perf_counter()
        except asyncio.CancelledError:
            outcome = "interrupted"
            raise
        finally:
            end = time.perf_counter()
            log_event(
                "turn_latency" if caller_text is not None else "event_latency",
                outcome=outcome,
                prompt_to_first_text_ms=_ms(start, first_sent),
                llm_first_token_ms=_ms(start, first_llm),
                total_ms=_ms(start, end),
                tool_ms=self.agent.last_turn.tool_ms if caller_text is not None else None,
                tools=(self.agent.last_turn.tool_calls or None) if caller_text else None,
            )
            said = "".join(reply)
            if said:
                log_event("agent_said", text=said, outcome=outcome)
            self._record(caller_text, said, interrupted=outcome == "interrupted")
            self._start_pump()
            if outcome != "interrupted":
                self._maybe_end(said)

    def _start_pump(self) -> None:
        """Courier leg: start speaking orchestrator events once there is a case (a new case
        after a closed one gets a new queue, and a new pump)."""
        assert self.leg is not None
        queue = self.leg.events()
        if queue is None or queue is self._pump_queue or self.leg.speak_event is None:
            return
        if self._pump is not None and not self._pump.done():
            self._pump.cancel()
        self._pump_queue = queue
        self._pump = asyncio.create_task(self._pump_events(queue))

    def _maybe_end(self, said: str) -> None:
        """Recipient leg: once the agent has called end_call, close the session."""
        assert self.leg is not None
        reason = self.leg.end_reason()
        if reason is not None and self._ending is None:
            self._ending = asyncio.create_task(self._end_session(reason, said))

    async def _pump_events(self, queue: asyncio.Queue[LegEvent]) -> None:
        """Speak orchestrator events between replies (SPEC 6). A reply in progress is
        finished first; a template line already superseded by a later event is skipped."""
        assert self.leg is not None and self.leg.speak_event is not None
        while True:
            event = await queue.get()
            while self._turn is not None and not self._turn.done():
                await asyncio.wait({self._turn})
            if event.is_template and not queue.empty():
                continue
            log_event("courier_event", type=event.type, **event.data)
            stream = self.leg.speak_event(event)
            turn = self._turn = asyncio.create_task(
                self._run_turn(stream, time.perf_counter(), None)
            )
            await asyncio.wait({turn})

    async def _end_session(self, reason: str, last_reply: str) -> None:
        """Send Conversation Relay `end` once the closing line has had time to play."""
        await asyncio.sleep(end_grace_s(last_reply))
        case_id = self.leg.case_id() if self.leg else None
        handoff = json.dumps({"case_id": case_id, "reason": reason})
        async with self._send_lock:
            await self.ws.send_text(EndMessage(handoffData=handoff).to_json())
        log_event("relay_end_sent", reason=reason)

    def _record(self, caller: str | None, agent: str, interrupted: bool) -> None:
        """Write one exchange to the transcript in the background (not cancelled with the
        turn). Turns before the courier's stop is identified have no case and aren't kept."""
        case_id = self.leg.case_id() if self.leg else None
        if self.recorder is None or case_id is None:
            return
        recorder, leg = self.recorder, self.role or "courier"

        async def write() -> None:
            try:
                if caller:
                    await recorder(case_id, leg, "caller", caller, False)
                if agent:
                    await recorder(case_id, leg, "agent", agent, interrupted)
            except Exception as exc:  # the transcript must never break a call
                log_event("transcript_write_failed", logging.ERROR, error=str(exc))

        task = asyncio.create_task(write())
        self._records.add(task)
        task.add_done_callback(self._records.discard)
