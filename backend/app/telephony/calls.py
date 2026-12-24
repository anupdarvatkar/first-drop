"""Outbound recipient call over Twilio (SPEC 5.2) behind the RecipientChannel interface (D-016).

`TwilioRecipientChannel.contact()` places the call and waits until the leg is over. The
webhooks report what happens: `/twiml/recipient` (answered, after machine detection) calls
`on_answer()`, `/twilio/call-status` calls `on_status()`. If the leg is cancelled (timeout,
courier gone, shutdown) the Twilio call is hung up.

The number dialled always comes from the database (or DEMO_RECIPIENT_PHONE when the
database has none) and must be in ALLOWED_OUTBOUND_NUMBERS. Model output never picks it.
"""

import asyncio
import contextlib
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from twilio.rest import Client

from app.config import Settings
from app.observability import log_event

if TYPE_CHECKING:
    from app.orchestrator.case_manager import CaseManager

# Seconds Twilio spends on machine detection before answering with AnsweredBy=unknown.
# Twilio's default is 30; the recipient hears silence while it runs.
AMD_TIMEOUT_S = 5
MACHINE_ANSWERS = {
    "machine_start",
    "machine_end_beep",
    "machine_end_silence",
    "machine_end_other",
    "fax",
}
UNREACHABLE_STATUSES = {"busy", "no-answer", "failed", "canceled"}


class Telephony(Protocol):
    """The Twilio REST calls we make (faked in tests)."""

    async def create_call(self, to: str, url: str, status_callback: str) -> str:
        """Place the call; returns the CallSid."""
        ...

    async def end_call(self, call_sid: str, status: str) -> None:
        """Update the call to `completed` (in progress) or `canceled` (queued/ringing)."""
        ...

    async def send_sms(self, to: str, body: str) -> str:
        """Send a text message; returns Twilio's initial status (e.g. `queued`)."""
        ...


class TwilioTelephony:
    """The sync `twilio` SDK, run in a worker thread so the event loop never blocks."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client = Client(settings.twilio_account_sid, settings.twilio_auth_token)

    async def create_call(self, to: str, url: str, status_callback: str) -> str:
        call = await asyncio.to_thread(
            self._client.calls.create,
            to=to,
            from_=self.settings.twilio_phone_number,
            url=url,
            status_callback=status_callback,
            status_callback_event=["initiated", "ringing", "answered", "completed"],
            timeout=round(self.settings.ring_timeout_s),
            machine_detection="Enable",
            machine_detection_timeout=AMD_TIMEOUT_S,
        )
        return str(call.sid)

    async def end_call(self, call_sid: str, status: str) -> None:
        await asyncio.to_thread(self._client.calls(call_sid).update, status=status)

    async def send_sms(self, to: str, body: str) -> str:
        message = await asyncio.to_thread(
            self._client.messages.create,
            to=to,
            from_=self.settings.twilio_phone_number,
            body=body,
        )
        return str(message.status)


def twilio_configured(settings: Settings) -> bool:
    return all(
        (
            settings.twilio_account_sid,
            settings.twilio_auth_token,
            settings.twilio_phone_number,
            settings.public_base_url,
        )
    )


def recipient_number(db_phone: str | None, settings: Settings) -> str | None:
    """The number to dial: the database's, else DEMO_RECIPIENT_PHONE; None unless allowed."""
    number = (db_phone or settings.demo_recipient_phone).strip()
    if number and number in settings.allowed_outbound_list:
        return number
    return None


class Answer(StrEnum):
    CONNECT = "connect"  # a person: connect Conversation Relay
    VOICEMAIL = "voicemail"  # a machine: leave a short message and hang up
    HANGUP = "hangup"  # no leg waiting for this call (stale or unknown case)


@dataclass
class RecipientLeg:
    case_id: str
    call_sid: str | None = None
    answered: bool = False  # Twilio reported the call in progress
    ended: asyncio.Event = field(default_factory=asyncio.Event)


class TwilioRecipientChannel:
    def __init__(self, settings: Settings, telephony: Telephony) -> None:
        self.settings = settings
        self.telephony = telephony
        self.legs: dict[str, RecipientLeg] = {}

    async def contact(self, case_id: str, manager: "CaseManager") -> None:
        number = recipient_number(manager.live(case_id).stop.recipient.phone, self.settings)
        if number is None:
            log_event("recipient_call_refused", case_id=case_id, reason="no allowed number")
            await manager.recipient_unreachable(case_id, "no allowed recipient number")
            return
        leg = self.legs[case_id] = RecipientLeg(case_id)
        query = f"case_id={case_id}"
        create = asyncio.ensure_future(
            self.telephony.create_call(
                to=number,
                url=self.settings.public_url("/twiml/recipient", query),
                status_callback=self.settings.public_url("/twilio/call-status", query),
            )
        )
        try:
            # Shielded: if we're cancelled while Twilio is creating the call, we still get
            # its sid and can hang it up.
            leg.call_sid = await asyncio.shield(create)
            log_event("recipient_call_placed", case_id=case_id, call_sid=leg.call_sid)
            await leg.ended.wait()
        except asyncio.CancelledError:
            if leg.call_sid is None:
                with contextlib.suppress(Exception):
                    leg.call_sid = await create
            await self._hang_up(leg)
            raise
        finally:
            self.legs.pop(case_id, None)

    async def on_answer(
        self, case_id: str, call_sid: str, answered_by: str, manager: "CaseManager"
    ) -> Answer:
        """The call was answered and machine detection finished (`/twiml/recipient`).
        `unknown` (detection timed out) is treated as a person: silence is not a machine."""
        leg = self._leg(case_id, call_sid)
        if leg is None:
            return Answer.HANGUP
        leg.answered = True
        log_event("recipient_answered", case_id=case_id, answered_by=answered_by or None)
        if answered_by in MACHINE_ANSWERS:
            await manager.recipient_unreachable(case_id, "answering machine")
            return Answer.VOICEMAIL
        await manager.recipient_answered(case_id)
        return Answer.CONNECT

    async def on_status(
        self, case_id: str, call_sid: str, status: str, manager: "CaseManager"
    ) -> None:
        """A status callback (`/twilio/call-status`)."""
        leg = self._leg(case_id, call_sid)
        log_event("recipient_call_status", case_id=case_id, status=status, known=leg is not None)
        if leg is None:
            return
        if status == "in-progress":
            leg.answered = True
            await manager.recipient_picked_up(case_id)
        elif status in UNREACHABLE_STATUSES:
            await manager.recipient_unreachable(case_id, status)
            leg.ended.set()
        elif status == "completed":
            leg.ended.set()

    def _leg(self, case_id: str, call_sid: str) -> RecipientLeg | None:
        leg = self.legs.get(case_id)
        if leg is None or leg.ended.is_set():
            return None
        if leg.call_sid and call_sid and leg.call_sid != call_sid:
            return None  # an older call for the same case
        return leg

    async def _hang_up(self, leg: RecipientLeg) -> None:
        if leg.call_sid is None or leg.ended.is_set():
            return
        # Twilio: `canceled` for a queued or ringing call, `completed` once in progress. If
        # our view is out of date the first update fails, so try the other one.
        first, second = ("completed", "canceled") if leg.answered else ("canceled", "completed")
        for status in (first, second):
            try:
                await self.telephony.end_call(leg.call_sid, status)
            except Exception as exc:
                log_event("recipient_hangup_failed", status=status, error=str(exc))
                continue
            log_event("recipient_call_ended", case_id=leg.case_id, status=status)
            return
