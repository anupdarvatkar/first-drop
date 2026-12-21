"""Agent history: greeting seed, interrupts and trimming (D-013)."""

from conftest import FakeLLM, history_text

from app.agents.base import CALL_CONNECTED, Agent

GREETING = "FirstDrop. Which driver and stop?"


async def _turn(agent: Agent, text: str) -> None:
    async for _ in agent.respond(text):
        pass


def test_no_greeting_starts_empty() -> None:
    assert Agent(FakeLLM(), "sys").history == []


async def test_greeting_is_sent_to_the_model_before_the_first_turn() -> None:
    llm = FakeLLM(["Thanks. "])
    agent = Agent(llm, "sys", greeting=GREETING)
    await _turn(agent, "Driver seven, stop fourteen.")
    assert history_text(llm.calls[0]) == [
        ("user", CALL_CONNECTED),
        ("model", GREETING),
        ("user", "Driver seven, stop fourteen."),
    ]


def test_greeting_interrupted_before_any_audio_is_dropped() -> None:
    agent = Agent(FakeLLM(), "sys", greeting=GREETING)
    agent.apply_interrupt("")
    assert history_text(agent.history) == [("user", CALL_CONNECTED)]


async def test_trimming_keeps_the_opening() -> None:
    replies = [[f"Reply {i}. "] for i in range(10)]
    agent = Agent(FakeLLM(*replies), "sys", max_history=6, greeting=GREETING)
    for i in range(10):
        await _turn(agent, f"turn {i}")
    roles = history_text(agent.history)
    assert roles[:2] == [("user", CALL_CONNECTED), ("model", GREETING)]
    assert len(agent.history) <= 6 + 1  # trimmed before the reply is appended
    assert roles[-2:] == [("user", "turn 9"), ("model", "Reply 9. ")]
    assert roles[2][0] == "user"  # the kept tail starts with a caller turn


async def test_trimming_after_greeting_was_dropped() -> None:
    replies = [[f"Reply {i}. "] for i in range(10)]
    agent = Agent(FakeLLM(*replies), "sys", max_history=6, greeting=GREETING)
    agent.apply_interrupt("")
    for i in range(10):
        await _turn(agent, f"turn {i}")
    assert history_text(agent.history)[0] == ("user", CALL_CONNECTED)
    assert history_text(agent.history)[-1] == ("model", "Reply 9. ")


async def test_trimming_without_greeting_unchanged() -> None:
    replies = [[f"Reply {i}. "] for i in range(10)]
    agent = Agent(FakeLLM(*replies), "sys", max_history=6)
    for i in range(10):
        await _turn(agent, f"turn {i}")
    roles = history_text(agent.history)
    assert roles[0][0] == "user"
    assert roles[-1] == ("model", "Reply 9. ")
    assert len(agent.history) <= 7
