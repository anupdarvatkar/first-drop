"""RelaySession: one per Conversation Relay WebSocket (SPEC 3, 5.3, 8.1, 11).

Each reply runs as its own asyncio task so an `interrupt` (or a newer prompt) can cancel it.
Per-turn latency is logged as a `turn_latency` event. Once the leg has a case, every turn is
written to the transcript in the background, so the database never delays a reply.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import WebSocket, WebSocketDisconnect

from app.agents.base import Agent
from app.config import Settings
from app.llm.gemini import FALLBACK_LINE, LLMError
from app.observability import bind_context, log_event
from app.relay.chunker import TextChunker
from app.relay.protocol import (
    DtmfMessage,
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

# (case_id, leg, speaker, text, interrupted)
TurnRecorder = Callable[[str, str, str, str, bool], Awaitable[None]]


def _no_case() -> str | None:
    return None


@dataclass
class Leg:
    """What a session talks with: the leg's agent, and the case it is working on (the
    courier's case is only known once identify_stop has found the stop)."""

    agent: Agent
    case_id: Callable[[], str | None] = _no_case


# Builds the leg for a session from its setup message; None rejects the session.
LegFactory = Callable[[SetupMessage], Leg | None]


def _ms(start: float, end: float | None) -> int | None:
    return None if end is None else round((end - start) * 1000)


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
            await self._cancel_turn()
            if self._records:
                # wait(), not gather(): if this session is cancelled, the writes still finish.
                await asyncio.wait(set(self._records))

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
            log_event("relay_dtmf", digit=message.digit)  # DTMF stop entry: Phase 2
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
        return True

    async def _on_prompt(self, prompt: PromptMessage) -> None:
        if not prompt.last:
            return
        prompt_end = time.perf_counter()
        await self._cancel_turn()
        if self.leg is not None and self.leg.case_id():
            bind_context(case_id=self.leg.case_id())  # copied into the turn task
        log_event("caller_said", text=prompt.voicePrompt, lang=prompt.lang)
        self._turn = asyncio.create_task(self._run_turn(prompt.voicePrompt, prompt_end))

    async def _on_interrupt(self, interrupt: InterruptMessage) -> None:
        await self._cancel_turn()
        assert self.agent is not None
        self.agent.apply_interrupt(interrupt.utteranceUntilInterrupt)
        log_event(
            "caller_interrupted",
            heard=interrupt.utteranceUntilInterrupt,
            after_ms=interrupt.durationUntilInterruptMs,
        )

    async def _cancel_turn(self) -> None:
        turn, self._turn = self._turn, None
        if turn is not None and not turn.done():
            turn.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await turn

    async def _send_text(self, token: str, last: bool) -> None:
        async with self._send_lock:
            await self.ws.send_text(TextMessage(token=token, last=last).to_json())

    async def _run_turn(self, user_text: str, prompt_end: float) -> None:
        assert self.agent is not None
        chunker = TextChunker()
        first_llm: float | None = None
        first_sent: float | None = None
        outcome = "ok"
        reply: list[str] = []
        try:
            async with contextlib.aclosing(self.agent.respond(user_text)) as stream:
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
                "turn_latency",
                outcome=outcome,
                prompt_to_first_text_ms=_ms(prompt_end, first_sent),
                llm_first_token_ms=_ms(prompt_end, first_llm),
                total_ms=_ms(prompt_end, end),
                tool_ms=self.agent.last_turn.tool_ms,
                tools=self.agent.last_turn.tool_calls or None,
            )
            if reply:
                log_event("agent_said", text="".join(reply), outcome=outcome)
            self._record(user_text, "".join(reply), interrupted=outcome == "interrupted")

    def _record(self, caller: str, agent: str, interrupted: bool) -> None:
        """Write one exchange to the transcript in the background (not cancelled with the
        turn). Turns before the courier's stop is identified have no case and aren't kept."""
        case_id = self.leg.case_id() if self.leg else None
        if self.recorder is None or case_id is None:
            return
        recorder, leg = self.recorder, self.role or "courier"

        async def write() -> None:
            try:
                await recorder(case_id, leg, "caller", caller, False)
                if agent:
                    await recorder(case_id, leg, "agent", agent, interrupted)
            except Exception as exc:  # the transcript must never break a call
                log_event("transcript_write_failed", logging.ERROR, error=str(exc))

        task = asyncio.create_task(write())
        self._records.add(task)
        task.add_done_callback(self._records.discard)
