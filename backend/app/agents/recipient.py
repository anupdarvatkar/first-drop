"""RecipientAgent (SPEC 8.3): warm, concise call with the parcel's recipient."""

from collections.abc import Callable

from app.agents.base import Agent, load_prompt
from app.agents.tools import recipient_tools
from app.llm.gemini import LLMClient
from app.orchestrator.case_manager import CaseManager, case_state_json


def recipient_greeting(manager: CaseManager, case_id: str) -> str:
    """SPEC 8.3 opening line. Spoken by Twilio as the welcome greeting in Phase 3."""
    parcel = manager.live(case_id).stop.parcel
    return (
        f"Hi, this is FirstDrop calling about your parcel from {parcel.shop}, tracking ending "
        f"{' '.join(parcel.tracking_last4)}. Your courier is at your door right now. "
        "I can sort it out with you in a few seconds."
    )


def build_recipient_agent(
    llm: LLMClient, manager: CaseManager, case_id: str, on_end: Callable[[str], None]
) -> Agent:
    return Agent(
        llm,
        load_prompt("recipient"),
        greeting=recipient_greeting(manager, case_id),
        tools=recipient_tools(manager, case_id, on_end),
        context=lambda: case_state_json(manager, case_id, "recipient"),
    )
