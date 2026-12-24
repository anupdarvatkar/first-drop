"""CourierAgent (SPEC 8.2): brisk dispatcher for the courier at the door."""

import asyncio
import contextlib
from collections.abc import AsyncIterator

from app.agents.base import COURIER_GREETING, Agent, load_prompt
from app.agents.tools import CourierCase, courier_tools
from app.llm.gemini import LLMClient, LLMError
from app.observability import log_event
from app.orchestrator.case_manager import CaseManager, case_state_json
from app.orchestrator.events import CourierEvent

# SPEC 6: if the model hasn't started phrasing an outcome by then, speak the template.
EVENT_FIRST_TOKEN_S = 1.5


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


async def speak_event(
    agent: Agent, event: CourierEvent, first_token_s: float = EVENT_FIRST_TOKEN_S
) -> AsyncIterator[str]:
    """Tell the courier about an orchestrator event (SPEC 6).

    Progress and "picked up" lines are templates, spoken as-is with no LLM call (latency).
    An outcome is added to the history as an [EVENT] line and the model phrases it; the
    template text is included so the model has the exact instruction to pass on. If the
    model is slow to start or fails, the template instruction is spoken instead: the
    courier must always get it.
    """
    if event.is_template:
        agent.add_spoken(event.text)
        yield event.text
        return
    stream = agent.respond(f"{event.as_agent_note()} instruction={event.text!r}")
    try:
        try:
            first = await asyncio.wait_for(anext(stream), first_token_s)
        except (TimeoutError, LLMError, StopAsyncIteration) as exc:
            log_event("event_template_fallback", reason=type(exc).__name__)
            await stream.aclose()
            agent.add_spoken(event.text)
            yield event.text
            return
        yield first
        try:
            async for piece in stream:
                yield piece
        except LLMError:
            log_event("event_template_fallback", reason="LLMError mid-reply")
            agent.add_spoken(event.text)
            yield " " + event.text
    finally:
        with contextlib.suppress(Exception):
            await stream.aclose()
