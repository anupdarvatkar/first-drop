"""CourierAgent (SPEC 8.2): brisk dispatcher for the courier at the door."""

from app.agents.base import COURIER_GREETING, Agent, load_prompt
from app.agents.tools import CourierCase, courier_tools
from app.llm.gemini import LLMClient
from app.orchestrator.case_manager import CaseManager, case_state_json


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
