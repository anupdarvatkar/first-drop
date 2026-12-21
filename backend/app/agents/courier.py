"""CourierAgent (SPEC 8.2): brisk dispatcher for the courier at the door."""

from collections.abc import AsyncIterator

from app.agents.base import COURIER_GREETING, Agent, load_prompt
from app.agents.tools import CourierCase, courier_tools
from app.llm.gemini import LLMClient
from app.orchestrator.case_manager import CaseManager, case_state_json
from app.orchestrator.events import CourierEvent


def build_courier_agent(llm: LLMClient, manager: CaseManager) -> tuple[Agent, CourierCase]:
    cc = CourierCase(manager)
    agent = Agent(
        llm,
        load_prompt("courier"),
        greeting=COURIER_GREETING,
        tools=courier_tools(cc),
        context=lambda: case_state_json(manager, cc.case_id, "courier"),
    )
    return agent, cc


async def speak_event(agent: Agent, event: CourierEvent) -> AsyncIterator[str]:
    """Tell the courier about an orchestrator event (SPEC 6).

    Progress and "picked up" lines are templates, spoken as-is with no LLM call (latency).
    An outcome is added to the history as an [EVENT] line and the model phrases it; the
    template text is included so the model has the exact instruction to pass on.
    """
    if event.type in ("progress", "recipient_connected"):
        yield event.text
        return
    async for piece in agent.respond(f"{event.as_agent_note()} instruction={event.text!r}"):
        yield piece
