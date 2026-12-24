"""Outcome SMS to the recipient (SPEC 5.4), sent when a case closes.

Same number rule as calls: from the database (or DEMO_RECIPIENT_PHONE) and only if it is in
ALLOWED_OUTBOUND_NUMBERS. A failure is reported, never raised: the call flow carries on.
"""

from dataclasses import dataclass

from app.config import Settings
from app.observability import log_event
from app.telephony.calls import Telephony, recipient_number


@dataclass(frozen=True)
class SmsResult:
    to: str
    status: str  # Twilio's status, or "failed"


class OutcomeSms:
    def __init__(self, settings: Settings, telephony: Telephony) -> None:
        self.settings = settings
        self.telephony = telephony

    async def send(self, db_phone: str | None, body: str) -> SmsResult | None:
        """None if there is no allowed number to text."""
        to = recipient_number(db_phone, self.settings)
        if to is None:
            log_event("sms_skipped", reason="no allowed number")
            return None
        try:
            status = await self.telephony.send_sms(to, body)
        except Exception as exc:
            log_event("sms_failed", error=type(exc).__name__, detail=str(exc))
            return SmsResult(to, "failed")
        log_event("sms_sent", status=status)
        return SmsResult(to, status)
