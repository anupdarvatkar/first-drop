"""Text simulator (SPEC 8.5): both agents in the terminal, same orchestrator, policy and tools.

    python -m app.sim --scenario S1                  # type as courier and as recipient
    python -m app.sim --scenario S1 --auto           # scripted courier + recipient lines
    python -m app.sim --scenario S1 --auto-recipient "neighbour 12 Sam|yes"
    python -m app.sim --scenario S3 --no-answer      # recipient doesn't pick up

Uses real Gemini (needs Gemini access in .env) and the database at DATABASE_PATH, seeding it
if empty. The scenario tests drive `run_scenario` with a scripted fake LLM.
"""

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date

from app.agents.base import COURIER_GREETING, Agent
from app.agents.courier import build_courier_agent, speak_event
from app.agents.recipient import build_recipient_agent, recipient_greeting
from app.config import get_settings
from app.db import connect
from app.llm.gemini import LLMClient, UnavailableLLM, make_llm
from app.orchestrator.case_manager import CaseManager, Timeouts
from app.orchestrator.events import CaseState, CourierEvent
from app.seed import SCENARIOS, build_database

# Next line from a person, or None when they hang up.
LineSource = Callable[[str], Awaitable[str | None]]

AUTO_SCRIPTS: dict[str, tuple[list[str], list[str]]] = {
    # scenario: (courier lines, recipient lines)
    "S1": (
        ["Driver seven, stop fourteen, nobody home.", "Okay, done. Left it with Sam."],
        ["Yes, hi.", "Please leave it with my neighbour Sam at number 12.", "Yes, that's right."],
    ),
    "S2": (
        ["Driver seven, stop fifteen, nobody answers.", "Okay, keeping it. Done."],
        [
            "Hi, yes.",
            "Can you just leave it at the door?",
            "Okay, then redeliver it tomorrow morning.",
            "Yes, that works.",
        ],
    ),
    "S3": (["Driver seven, stop sixteen, no one home.", "Got it, done."], []),
    "S4": (["Driver seven, stop seventeen, nobody home.", "Done, it's behind the gate."], []),
}


@dataclass
class Transcript:
    lines: list[tuple[str, str]] = field(default_factory=list)
    echo: bool = True

    def say(self, who: str, text: str) -> None:
        text = text.strip()
        if not text:
            return
        self.lines.append((who, text))
        if self.echo:
            print(f"{who:>16}: {text}", flush=True)


def scripted(lines: list[str]) -> LineSource:
    remaining = list(lines)

    async def next_line(prompt: str) -> str | None:
        return remaining.pop(0) if remaining else None

    return next_line


def typed() -> LineSource:
    async def next_line(prompt: str) -> str | None:
        try:
            line = await asyncio.to_thread(input, f"{prompt}> ")
        except EOFError:
            return None
        return None if line.strip().lower() in ("/hangup", "/quit") else line

    return next_line


async def _speak(agent_stream: object) -> str:
    return "".join([piece async for piece in agent_stream])  # type: ignore[attr-defined]


class SimRecipientChannel:
    """Runs the RecipientAgent against typed or scripted lines (D-016)."""

    def __init__(
        self, llm: LLMClient, lines: LineSource, transcript: Transcript, no_answer: bool = False
    ) -> None:
        self.llm = llm
        self.lines = lines
        self.t = transcript
        self.no_answer = no_answer

    async def contact(self, case_id: str, manager: CaseManager) -> None:
        if self.no_answer:
            self.t.say("system", "(recipient's phone rings, no answer)")
            await manager.recipient_unreachable(case_id, "no-answer")
            return
        await manager.recipient_answered(case_id)
        ended: list[str] = []
        agent = build_recipient_agent(self.llm, manager, case_id, ended.append)
        greeting = recipient_greeting(manager, case_id)
        self.t.say("recipient-agent", greeting)
        await manager.record_turn(case_id, "recipient", "agent", greeting)
        while not ended:
            line = await self.lines("recipient")
            if line is None:
                self.t.say("system", "(recipient hangs up)")
                return
            self.t.say("recipient", line)
            await manager.record_turn(case_id, "recipient", "caller", line)
            reply = await _speak(agent.respond(line))
            self.t.say("recipient-agent", reply)
            await manager.record_turn(case_id, "recipient", "agent", reply)


async def _deliver_events(
    agent: Agent,
    manager: CaseManager,
    case_id: str,
    t: Transcript,
    held: list[CourierEvent] | None = None,
) -> None:
    queue = manager.courier_events(case_id)
    events = list(held or [])
    while not queue.empty():
        events.append(queue.get_nowait())
    for event in events:
        text = await _speak(speak_event(agent, event))
        t.say("courier-agent", text)
        await manager.record_turn(case_id, "courier", "agent", text)


async def _wait_for_recipient(
    agent: Agent, manager: CaseManager, case_id: str, t: Transcript
) -> None:
    """Courier holds while the recipient leg runs. Template lines (progress, picked up) are
    spoken as they arrive; the outcome is held and phrased by the agent afterwards."""
    queue = manager.courier_events(case_id)
    held: list[CourierEvent] = []
    channel_task = manager.live(case_id).channel_task
    # Wait for the leg itself, not just the state: the state moves to NO_ANSWER a moment
    # before the outcome event is queued.
    while channel_task is not None and not channel_task.done():
        try:
            event = await asyncio.wait_for(queue.get(), 0.05)
        except TimeoutError:
            continue
        if event.type == "outcome":
            held.append(event)
        else:
            t.say("courier-agent", event.text)
    if channel_task is not None:
        await asyncio.gather(channel_task, return_exceptions=True)
    await _deliver_events(agent, manager, case_id, t, held)


async def run_scenario(
    manager: CaseManager, courier_llm: LLMClient, courier_lines: LineSource, t: Transcript
) -> str | None:
    """Drive one courier call. Returns the case id (None if no stop was identified)."""
    agent, cc = build_courier_agent(courier_llm, manager)
    t.say("courier-agent", COURIER_GREETING)
    while True:
        if cc.case_id and manager.state(cc.case_id) == CaseState.CLOSED:
            return cc.case_id
        line = await courier_lines("courier")
        if line is None:
            t.say("system", "(courier hangs up)")
            if cc.case_id:
                await manager.courier_gone(cc.case_id)
            return cc.case_id
        t.say("courier", line)
        reply = await _speak(agent.respond(line))
        t.say("courier-agent", reply)
        if cc.case_id:
            await manager.record_turn(cc.case_id, "courier", "caller", line)
            await manager.record_turn(cc.case_id, "courier", "agent", reply)
            channel_task = manager.live(cc.case_id).channel_task
            if channel_task is not None and not channel_task.done():
                await _wait_for_recipient(agent, manager, cc.case_id, t)
            else:
                await _deliver_events(agent, manager, cc.case_id, t)


async def main_async(args: argparse.Namespace) -> None:
    settings = get_settings()
    scenario = SCENARIOS[args.scenario]
    llm = make_llm(settings)
    if isinstance(llm, UnavailableLLM):
        raise SystemExit("Gemini is not configured in .env (see README, Gemini access)")
    await build_database(settings.database_file, date.today())
    courier_script, recipient_script = AUTO_SCRIPTS[scenario.id]
    if args.auto_recipient:
        recipient_lines = scripted(args.auto_recipient.split("|"))
    elif args.auto:
        recipient_lines = scripted(recipient_script)
    else:
        recipient_lines = typed()
    courier_lines = scripted(courier_script) if args.auto else typed()

    print(f"\n{scenario.id} - {scenario.title}")
    print(f"  Courier: driver {scenario.driver_id}, stop {scenario.stop_number}.")
    print(f"  Say e.g.: {scenario.courier_says}")
    print(f"  Recipient wants: {scenario.recipient_says}")
    print("  Type /hangup to hang up.\n")

    t = Transcript()
    timeouts = Timeouts.from_settings(settings)
    if not args.auto and not args.auto_recipient:  # people type slowly
        timeouts = Timeouts(
            ring_s=120, recipient_leg_max_s=600, courier_wait_update_s=30, max_courier_wait_s=900
        )
    async with connect(settings.database_file) as conn:
        channel = SimRecipientChannel(llm, recipient_lines, t, no_answer=args.no_answer)
        manager = CaseManager(conn, settings, channel, timeouts)
        case_id = await run_scenario(manager, llm, courier_lines, t)
        if case_id:
            record = manager.live(case_id).record
            outcome = record.outcome.code.value if record.outcome else None
            print(
                f"\nCase {case_id}: {record.state.value}, outcome {outcome} ({record.decided_by})"
            )
        await manager.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="FirstDrop text simulator")
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), default="S1")
    parser.add_argument("--auto", action="store_true", help="scripted courier and recipient")
    parser.add_argument("--auto-recipient", help='scripted recipient lines, "|"-separated')
    parser.add_argument("--no-answer", action="store_true", help="recipient doesn't pick up")
    asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    main()
