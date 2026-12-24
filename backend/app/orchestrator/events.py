"""Case state and the events the orchestrator pushes to the courier leg (SPEC 6)."""

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from app.policy.models import Selection


class CaseState(StrEnum):
    IDENTIFYING = "IDENTIFYING"
    CONTEXT_LOADED = "CONTEXT_LOADED"
    RECIPIENT_DIALING = "RECIPIENT_DIALING"
    RECIPIENT_CONNECTED = "RECIPIENT_CONNECTED"
    NO_ANSWER = "NO_ANSWER"
    OUTCOME_DECIDED = "OUTCOME_DECIDED"
    COURIER_GONE = "COURIER_GONE"
    CLOSED = "CLOSED"


# SPEC 6 transitions; anything else is a bug and raises.
TRANSITIONS: dict[CaseState, set[CaseState]] = {
    CaseState.IDENTIFYING: {CaseState.CONTEXT_LOADED},
    CaseState.CONTEXT_LOADED: {CaseState.OUTCOME_DECIDED, CaseState.RECIPIENT_DIALING},
    CaseState.RECIPIENT_DIALING: {CaseState.RECIPIENT_CONNECTED, CaseState.NO_ANSWER},
    CaseState.RECIPIENT_CONNECTED: {CaseState.OUTCOME_DECIDED, CaseState.NO_ANSWER},
    CaseState.NO_ANSWER: {CaseState.OUTCOME_DECIDED},
    CaseState.OUTCOME_DECIDED: {CaseState.CLOSED},
    CaseState.COURIER_GONE: {CaseState.CLOSED},
    CaseState.CLOSED: set(),
}
# "any ──courier hangs up──► COURIER_GONE" (except once the case is over).
for _state, _targets in TRANSITIONS.items():
    if _state not in (CaseState.CLOSED, CaseState.COURIER_GONE):
        _targets.add(CaseState.COURIER_GONE)


class InvalidTransition(Exception):
    pass


class CaseRecord(BaseModel):
    id: str
    driver_id: str
    stop_id: int
    state: CaseState
    outcome: Selection | None = None
    decided_by: str | None = None  # "policy" | "recipient" | "default" | "courier_gone"
    created_at: str
    updated_at: str


class LegEvent(BaseModel):
    """Pushed onto a leg's event queue. `text` is a ready-to-speak template line, spoken
    as-is for templates and as the fallback when the model phrases the event."""

    type: str  # courier: "progress" | "recipient_connected" | "outcome"; recipient: "courier_gone"
    text: str
    data: dict[str, Any] = Field(default_factory=dict)

    @property
    def is_template(self) -> bool:
        """Spoken as-is with no LLM call; superseded by any later event."""
        return self.type in ("progress", "recipient_connected")

    def as_agent_note(self) -> str:
        """How the event is shown to the CourierAgent (SPEC 6: [EVENT] line)."""
        fields = " ".join(f"{k}={v}" for k, v in self.data.items())
        return f"[EVENT] {self.type} {fields}".strip()
