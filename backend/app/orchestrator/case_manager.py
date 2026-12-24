"""CaseManager: the SPEC 6 state machine, timeouts and per-case courier event queues.

The recipient side sits behind `RecipientChannel` (D-016): Phase 2 uses a simulator
channel (app/sim.py); Phase 3 adds an outbound Twilio call behind the same interface.
Every state change goes to `case_events`; every policy evaluation and selection goes to
`decisions` with its trace. When a case closes, the recipient gets an SMS with the final
outcome (SPEC 5.4).
"""

import asyncio
import contextlib
import json
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

import aiosqlite
from pydantic import ValidationError

from app import db
from app.config import Settings
from app.observability import log_event
from app.orchestrator.events import (
    TRANSITIONS,
    CaseRecord,
    CaseState,
    InvalidTransition,
    LegEvent,
)
from app.orchestrator.wording import NEEDS_COURIER, courier_gone_line, sms_body
from app.policy.engine import evaluate, validate_selection
from app.policy.models import (
    OptionCode,
    PolicyContext,
    PolicyDecision,
    PolicyInput,
    Selection,
)

WAITING = {CaseState.RECIPIENT_DIALING, CaseState.RECIPIENT_CONNECTED}
PROGRESS_LINES = {
    CaseState.RECIPIENT_DIALING: "Still ringing them.",
    CaseState.RECIPIENT_CONNECTED: "They're on the line, one moment.",
}


@dataclass(frozen=True)
class Timeouts:
    ring_s: float = 25
    recipient_leg_max_s: float = 90
    courier_wait_update_s: float = 8
    max_courier_wait_s: float = 120

    @classmethod
    def from_settings(cls, s: Settings) -> "Timeouts":
        return cls(
            s.ring_timeout_s, s.recipient_leg_max_s, s.courier_wait_update_s, s.max_courier_wait_s
        )


class RecipientChannel(Protocol):
    async def contact(self, case_id: str, manager: "CaseManager") -> None:
        """Run the recipient leg to its end. Report progress through the manager:
        `recipient_answered()` when a human picks up, `recipient_unreachable()` if not;
        selections go through the recipient tools. Returning ends the leg."""
        ...


class OutcomeSender(Protocol):
    async def send(self, db_phone: str | None, body: str) -> Any:
        """Text the recipient; returns an object with `to` and `status`, or None if there
        is no allowed number (see app/telephony/sms.py)."""
        ...


# After the courier leaves, a recipient still on the line gets this long to hear the news
# before the call is hung up.
COURIER_GONE_LEG_GRACE_S = 30.0


class CaseError(Exception):
    """A request that can't be done in the case's current state (returned to the LLM)."""


@dataclass
class _Live:
    record: CaseRecord
    stop: db.StopContext
    policy: PolicyInput
    decision: PolicyDecision
    courier_queue: asyncio.Queue[LegEvent] = field(default_factory=asyncio.Queue)
    recipient_queue: asyncio.Queue[LegEvent] = field(default_factory=asyncio.Queue)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    timers: list[asyncio.Task[Any]] = field(default_factory=list)
    channel_task: asyncio.Task[None] | None = None
    instruction: str | None = None
    picked_up: bool = False  # the recipient's phone was answered (person or machine)
    background: set[asyncio.Task[None]] = field(default_factory=set)  # e.g. the SMS


class CaseManager:
    def __init__(
        self,
        conn: aiosqlite.Connection,
        settings: Settings,
        channel: RecipientChannel | None = None,
        timeouts: Timeouts | None = None,
        today: date | None = None,
        sms: OutcomeSender | None = None,
    ) -> None:
        self.conn = conn
        self.settings = settings
        self.channel = channel
        self.sms = sms
        self.timeouts = timeouts or Timeouts.from_settings(settings)
        self._today = today  # pinned in tests; otherwise the current date
        self._cases: dict[str, _Live] = {}

    # ------------------------------------------------------------ queries

    @property
    def today(self) -> date:
        return self._today or date.today()

    def live(self, case_id: str) -> _Live:
        try:
            return self._cases[case_id]
        except KeyError:
            raise CaseError(f"unknown case {case_id}") from None

    def state(self, case_id: str) -> CaseState:
        return self.live(case_id).record.state

    def decision(self, case_id: str) -> PolicyDecision:
        return self.live(case_id).decision

    def courier_events(self, case_id: str) -> asyncio.Queue[LegEvent]:
        return self.live(case_id).courier_queue

    def recipient_events(self, case_id: str) -> asyncio.Queue[LegEvent]:
        return self.live(case_id).recipient_queue

    def instruction(self, case_id: str) -> str | None:
        return self.live(case_id).instruction

    # ------------------------------------------------------------ courier side

    async def open_case(self, driver_id: str, stop_number: int) -> str:
        """IDENTIFYING -> CONTEXT_LOADED (-> OUTCOME_DECIDED if policy auto-decides)."""
        stop = await db.find_stop(self.conn, driver_id, stop_number)
        if stop is None:
            raise CaseError(f"no stop {stop_number} for driver {driver_id}")
        context = PolicyContext(
            high_value_eur=self.settings.high_value_eur,
            pickup_points=await db.list_pickup_points(self.conn),
            redelivery_slots=await db.list_redelivery_slots(self.conn, self.today.isoformat()),
        )
        policy = PolicyInput(
            parcel=stop.parcel, recipient=stop.recipient, stop=stop, context=context
        )
        decision = evaluate(policy)
        now = db.now_iso()
        record = CaseRecord(
            id=f"C-{uuid.uuid4().hex[:8]}",
            driver_id=driver_id,
            stop_id=stop.id,
            state=CaseState.IDENTIFYING,
            created_at=now,
            updated_at=now,
        )
        live = _Live(record=record, stop=stop, policy=policy, decision=decision)
        self._cases[record.id] = live
        await db.insert_case(self.conn, record)
        await db.insert_case_event(
            self.conn, record.id, "opened", {"driver_id": driver_id, "stop_number": stop_number}
        )
        async with live.lock:
            await self._transition(live, CaseState.CONTEXT_LOADED)
            await db.insert_decision(
                self.conn, record.id, "evaluate", decision.model_dump(mode="json"), decision.trace
            )
            if decision.auto_decision is not None:
                await self._decide(live, decision.auto_decision, "policy")
        log_event("case_opened", case_id=record.id, state=live.record.state.value)
        return record.id

    async def contact_recipient(self, case_id: str) -> None:
        """CONTEXT_LOADED -> RECIPIENT_DIALING, and start the recipient leg in the background."""
        live = self.live(case_id)
        async with live.lock:
            if live.record.state != CaseState.CONTEXT_LOADED:
                raise CaseError(f"cannot contact the recipient in state {live.record.state}")
            if self.channel is None:
                raise CaseError("no recipient channel configured")
            await self._transition(live, CaseState.RECIPIENT_DIALING)
        live.channel_task = asyncio.create_task(self._run_channel(live))
        self._spawn(live, self._ring_timeout(live))
        self._spawn(live, self._max_wait_timeout(live))
        self._spawn(live, self._progress(live))

    async def confirm_courier_done(self, case_id: str) -> None:
        live = self.live(case_id)
        async with live.lock:
            if live.record.state != CaseState.OUTCOME_DECIDED:
                raise CaseError(f"no outcome to confirm yet (state {live.record.state})")
            await self._transition(live, CaseState.CLOSED)
        self._stop_timers(live)
        self._after_close(live)

    async def courier_gone(self, case_id: str) -> None:
        """Courier hung up before hearing an outcome: any open state -> COURIER_GONE ->
        CLOSED (SPEC 6). The outcome becomes the policy default unless it can happen without
        the courier (D-025). A recipient on the line is told, then the leg ends; a call
        still ringing is hung up."""
        live = self.live(case_id)
        async with live.lock:
            state = live.record.state
            if state in (CaseState.CLOSED, CaseState.COURIER_GONE):
                return
            on_line = state == CaseState.RECIPIENT_CONNECTED
            await self._transition(live, CaseState.COURIER_GONE)
            outcome = live.record.outcome
            if outcome is None or outcome.code in NEEDS_COURIER:
                outcome = live.decision.default_on_no_answer
                live.record.outcome = outcome
                live.record.decided_by = "courier_gone"
                live.instruction = self.courier_instruction(live, outcome)
                await db.insert_case_event(
                    self.conn,
                    case_id,
                    "outcome",
                    {"decided_by": "courier_gone", **outcome.model_dump(mode="json")},
                )
            await self._transition(live, CaseState.CLOSED)
            if on_line:
                live.recipient_queue.put_nowait(
                    LegEvent(
                        type="courier_gone",
                        text=courier_gone_line(live.policy, outcome),
                        data={"outcome": outcome.code.value},
                    )
                )
        self._stop_timers(live)
        if on_line:
            self._spawn(live, self._stop_channel_after(live, COURIER_GONE_LEG_GRACE_S))
        else:
            await self._stop_channel(live)
        self._after_close(live)

    # ------------------------------------------------------------ recipient side

    async def recipient_picked_up(self, case_id: str) -> None:
        """The phone was answered but it isn't known yet whether by a person (machine
        detection runs first). Stops the ring timeout; the courier wait cap still applies."""
        self.live(case_id).picked_up = True

    async def recipient_answered(self, case_id: str) -> None:
        live = self.live(case_id)
        async with live.lock:
            if live.record.state != CaseState.RECIPIENT_DIALING:
                return
            await self._transition(live, CaseState.RECIPIENT_CONNECTED)
            self._push(live, LegEvent(type="recipient_connected", text="They've picked up."))
        self._spawn(live, self._leg_timeout(live))

    async def recipient_unreachable(self, case_id: str, reason: str) -> None:
        """No answer / busy / failed / machine / timeout -> NO_ANSWER -> policy default."""
        live = self.live(case_id)
        async with live.lock:
            await self._no_answer(live, reason)

    async def recipient_finished(self, case_id: str, reason: str = "call ended") -> None:
        """The recipient leg ended. Without a choice this is NO_ANSWER (SPEC 6)."""
        live = self.live(case_id)
        async with live.lock:
            await self._no_answer(live, f"ended without a choice: {reason}")

    async def select_option(
        self, case_id: str, option_code: str, params: dict[str, Any]
    ) -> tuple[bool, str]:
        """Validate the recipient's choice server-side and decide the case if allowed."""
        live = self.live(case_id)
        async with live.lock:
            if live.record.state != CaseState.RECIPIENT_CONNECTED:
                return False, f"no choice can be made in state {live.record.state}"
            try:
                selection = Selection(code=option_code, params=params)  # type: ignore[arg-type]
            except ValidationError:
                await db.insert_decision(
                    self.conn,
                    case_id,
                    "validate",
                    {"ok": False, "reason": "unknown option code"},
                    [],
                    {"code": option_code, "params": params},
                    accepted=False,
                )
                return False, f"{option_code} is not an option"
            result = validate_selection(live.policy, selection)
            await db.insert_decision(
                self.conn,
                case_id,
                "validate",
                result.model_dump(mode="json", exclude={"trace"}),
                result.trace,
                selection.model_dump(mode="json"),
                accepted=result.ok,
            )
            log_event("selection_validated", case_id=case_id, ok=result.ok, reason=result.reason)
            if not result.ok or result.selection is None:
                return False, result.reason
            await self._decide(live, result.selection, "recipient")
            self._stop_timers(live)
            return True, live.instruction or ""

    # ------------------------------------------------------------ transcript

    async def record_turn(
        self, case_id: str, leg: str, speaker: str, text: str, interrupted: bool = False
    ) -> None:
        await db.insert_transcript_turn(self.conn, case_id, leg, speaker, text, interrupted)

    # ------------------------------------------------------------ internals

    async def _transition(self, live: _Live, to: CaseState, **data: Any) -> None:
        frm = live.record.state
        if to not in TRANSITIONS[frm]:
            raise InvalidTransition(f"{frm} -> {to}")
        live.record.state = to
        live.record.updated_at = db.now_iso()
        await db.update_case(self.conn, live.record)
        await db.insert_case_event(
            self.conn, live.record.id, "state", {"from": frm.value, "to": to.value, **data}
        )
        log_event("case_state", case_id=live.record.id, frm=frm.value, to=to.value, **data)

    async def _decide(self, live: _Live, selection: Selection, decided_by: str) -> None:
        live.record.outcome = selection
        live.record.decided_by = decided_by
        await self._transition(live, CaseState.OUTCOME_DECIDED, decided_by=decided_by)
        live.instruction = self.courier_instruction(live, selection)
        if decided_by == "policy":
            return  # decided while opening the case: identify_stop returns the instruction
        prefix = "They didn't answer. " if decided_by == "default" else ""
        self._push(
            live,
            LegEvent(
                type="outcome",
                text=prefix + live.instruction,
                data={
                    "outcome": selection.code.value,
                    "decided_by": decided_by,
                    **selection.params,
                },
            ),
        )

    async def _no_answer(self, live: _Live, reason: str) -> None:
        if live.record.state not in WAITING:
            return  # already decided or closed
        await self._transition(live, CaseState.NO_ANSWER, reason=reason)
        await self._decide(live, live.decision.default_on_no_answer, "default")
        self._stop_timers(live)

    def courier_instruction(self, live: _Live, selection: Selection) -> str:
        """One clear spoken instruction for the courier (template, not LLM)."""
        p = selection.params
        option = live.decision.option(selection.code)
        conditions = option.conditions if option else {}
        if selection.code == OptionCode.NEIGHBOUR:
            signature = ", get their signature" if conditions.get("neighbour_signature") else ""
            return (
                f"Leave it with {p['neighbour_name']} at number {p['neighbour_house_number']}"
                f"{signature}, and take a photo."
            )
        if selection.code == OptionCode.SAFE_PLACE:
            return f"Leave it {p['location']} and take a photo."
        if selection.code == OptionCode.PICKUP_POINT:
            point = next(
                pp for pp in live.policy.context.pickup_points if pp.id == p["pickup_point_id"]
            )
            return f"Keep the parcel. It goes to pickup point {point.name}, {point.address}."
        if selection.code == OptionCode.REDELIVERY:
            slot = next(s for s in live.policy.context.redelivery_slots if s.id == p["slot_id"])
            return f"Keep the parcel on the van. Redelivery is {slot.label}."
        return "Keep the parcel and return it to the depot."

    def _push(self, live: _Live, event: LegEvent) -> None:
        live.courier_queue.put_nowait(event)

    def _spawn(self, live: _Live, coro: Coroutine[Any, Any, None]) -> None:
        live.timers.append(asyncio.create_task(coro))

    def _stop_timers(self, live: _Live) -> None:
        current = asyncio.current_task()
        for task in live.timers:
            if task is not current and not task.done():
                task.cancel()

    async def _stop_channel(self, live: _Live) -> None:
        task = live.channel_task
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _run_channel(self, live: _Live) -> None:
        assert self.channel is not None
        try:
            await self.channel.contact(live.record.id, self)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a failed leg is NO_ANSWER, never a crash (SPEC 11)
            log_event("recipient_leg_failed", case_id=live.record.id, error=str(exc))
            await self.recipient_unreachable(live.record.id, "recipient leg failed")
            return
        await self.recipient_finished(live.record.id)

    async def _ring_timeout(self, live: _Live) -> None:
        await asyncio.sleep(self.timeouts.ring_s)
        if live.record.state == CaseState.RECIPIENT_DIALING and not live.picked_up:
            await self._timeout(live, "ring timeout")

    async def _leg_timeout(self, live: _Live) -> None:
        await asyncio.sleep(self.timeouts.recipient_leg_max_s)
        if live.record.state == CaseState.RECIPIENT_CONNECTED:
            await self._timeout(live, "recipient leg timeout")

    async def _max_wait_timeout(self, live: _Live) -> None:
        await asyncio.sleep(self.timeouts.max_courier_wait_s)
        if live.record.state in WAITING:
            await self._timeout(live, "courier wait limit")

    async def _timeout(self, live: _Live, reason: str) -> None:
        async with live.lock:
            await self._no_answer(live, reason)
        await self._stop_channel(live)

    async def _progress(self, live: _Live) -> None:
        """A short template line for the courier every COURIER_WAIT_UPDATE_S while waiting."""
        while True:
            await asyncio.sleep(self.timeouts.courier_wait_update_s)
            if live.record.state not in WAITING:
                return
            self._push(live, LegEvent(type="progress", text=PROGRESS_LINES[live.record.state]))

    async def _stop_channel_after(self, live: _Live, delay_s: float) -> None:
        await asyncio.sleep(delay_s)
        await self._stop_channel(live)

    def _after_close(self, live: _Live) -> None:
        """Text the recipient the final outcome, in the background."""
        if self.sms is None or live.record.outcome is None:
            return
        task = asyncio.create_task(self._send_sms(live))
        live.background.add(task)
        task.add_done_callback(live.background.discard)

    async def _send_sms(self, live: _Live) -> None:
        assert self.sms is not None and live.record.outcome is not None
        body = sms_body(live.policy, live.record.outcome, live.record.decided_by)
        try:
            result = await self.sms.send(live.stop.recipient.phone, body)
            if result is not None:
                await db.insert_sms(self.conn, live.record.id, result.to, body, result.status)
        except Exception as exc:  # the SMS must never break the case
            log_event("sms_error", case_id=live.record.id, error=str(exc))

    async def close(self) -> None:
        for live in self._cases.values():
            self._stop_timers(live)
            await self._stop_channel(live)
            for task in live.timers:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if live.background:
                await asyncio.wait(set(live.background))  # let a pending SMS finish


def case_state_json(manager: CaseManager, case_id: str | None, view: str) -> str | None:
    """Case state for an agent's system prompt (SPEC 8.4). `view` is "courier" or
    "recipient"; the recipient view leaves out internal details."""
    if case_id is None:
        return json.dumps({"case": None, "note": "no stop identified yet"})
    live = manager.live(case_id)
    d = live.decision
    options = [
        {
            "code": o.code.value,
            "label": o.label,
            "params_required": o.params_required,
            "conditions": o.conditions,
        }
        for o in d.allowed_options
    ]
    if view == "recipient":
        state = {
            "state": live.record.state.value,
            "shop": live.stop.parcel.shop,
            "tracking_last4": live.stop.parcel.tracking_last4,
            "recipient_first_name": live.stop.recipient.first_name,
            "allowed_options": options,
            "outcome": live.record.outcome.model_dump(mode="json") if live.record.outcome else None,
        }
    else:
        state = {
            "case_id": case_id,
            "state": live.record.state.value,
            "address": live.stop.address,
            "stop_number": live.stop.stop_number,
            "parcel": {
                "shop": live.stop.parcel.shop,
                "signature_required": live.stop.parcel.signature_required,
                "age_restricted": live.stop.parcel.age_restricted,
            },
            "allowed_options": [o["code"] for o in options],
            "auto_decision": d.auto_decision.model_dump(mode="json") if d.auto_decision else None,
            "outcome": live.record.outcome.model_dump(mode="json") if live.record.outcome else None,
            "instruction": live.instruction,
        }
    return json.dumps(state)
