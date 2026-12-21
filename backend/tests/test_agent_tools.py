"""Agent tool loop (SPEC 8.1) and Gemini stream parsing."""

import asyncio
from typing import Any

import pytest
from conftest import HANG, FakeLLM, call
from google.genai import types

from app.agents.base import MAX_TOOL_ROUNDS, Agent, Tool
from app.llm import gemini


def _tool(name: str, result: dict[str, Any] | None = None, **kw: Any) -> tuple[Tool, list]:
    seen: list[dict[str, Any]] = []

    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        seen.append(args)
        return result if result is not None else {"ok": True}

    schema = {"type": "object", "properties": {}}
    return Tool(
        name=name, description=f"{name} tool", parameters=schema, handler=handler, **kw
    ), seen


async def _say(agent: Agent, text: str) -> str:
    return "".join([p async for p in agent.respond(text)])


def _roles(agent: Agent) -> list[str]:
    out = []
    for c in agent.history:
        kinds = []
        for p in c.parts or []:
            kinds.append("call" if p.function_call else "resp" if p.function_response else "text")
        out.append(f"{c.role}:{'+'.join(kinds)}")
    return out


async def test_tool_call_runs_and_result_goes_back_to_model() -> None:
    tool, seen = _tool("identify_stop", {"found": True, "address": "Zilverbloemgracht 14"})
    llm = FakeLLM([call("identify_stop", driver_id="7", stop_number=14)], ["Stop fourteen. "])
    agent = Agent(llm, "sys", tools=[tool])
    assert await _say(agent, "Driver seven stop fourteen") == "Stop fourteen. "
    assert seen == [{"driver_id": "7", "stop_number": 14}]
    assert _roles(agent) == ["user:text", "model:call", "user:resp", "model:text"]
    response = agent.history[2].parts[0].function_response  # type: ignore[index]
    assert response.response == {"found": True, "address": "Zilverbloemgracht 14"}
    assert agent.last_turn.tool_calls == ["identify_stop"]
    assert llm.tools[0] is not None  # tools declared to the model


async def test_filler_spoken_only_when_model_said_nothing() -> None:
    tool, _ = _tool("contact_recipient", filler="Calling them now. ")
    agent = Agent(FakeLLM([call("contact_recipient")], ["Ringing. "]), "sys", tools=[tool])
    assert await _say(agent, "go") == "Calling them now. Ringing. "

    tool, _ = _tool("contact_recipient", filler="Calling them now. ")
    llm = FakeLLM(["Okay, calling. ", call("contact_recipient")], ["Ringing. "])
    agent = Agent(llm, "sys", tools=[tool])
    assert await _say(agent, "go") == "Okay, calling. Ringing. "


async def test_unknown_and_failing_tools_return_errors_not_exceptions() -> None:
    async def boom(args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("db down")

    broken = Tool(name="get_case_status", description="", parameters={}, handler=boom)
    llm = FakeLLM([call("nope"), call("get_case_status")], ["Sorry. "])
    agent = Agent(llm, "sys", tools=[broken])
    assert await _say(agent, "status?") == "Sorry. "
    responses = [p.function_response.response for p in agent.history[2].parts]  # type: ignore[union-attr]
    assert responses == [{"error": "unknown tool nope"}, {"error": "tool failed"}]


async def test_tool_rounds_are_capped_then_tools_withdrawn() -> None:
    tool, seen = _tool("get_case_status")
    replies = [[call("get_case_status")]] * MAX_TOOL_ROUNDS + [["Done. "]]
    llm = FakeLLM(*replies)
    agent = Agent(llm, "sys", tools=[tool])
    assert await _say(agent, "loop") == "Done. "
    assert len(seen) == MAX_TOOL_ROUNDS
    assert llm.tools[-1] is None and all(t is not None for t in llm.tools[:-1])


async def test_case_state_is_added_to_the_system_prompt() -> None:
    state = {"value": None}
    llm = FakeLLM(["a "], ["b "])
    agent = Agent(llm, "PROMPT", context=lambda: state["value"])
    await _say(agent, "one")
    state["value"] = '{"state": "CONTEXT_LOADED"}'
    await _say(agent, "two")
    assert llm.systems[0] == "PROMPT"
    assert llm.systems[1].startswith("PROMPT\n\n## Current case state (JSON)\n")
    assert llm.systems[1].endswith('{"state": "CONTEXT_LOADED"}')


async def test_cancel_during_tool_leaves_valid_history() -> None:
    started = asyncio.Event()

    async def slow(args: dict[str, Any]) -> dict[str, Any]:
        started.set()
        await asyncio.sleep(60)
        return {}

    slow_tool = Tool(name="contact_recipient", description="", parameters={}, handler=slow)
    fast_tool, _ = _tool("get_case_status")
    llm = FakeLLM([call("contact_recipient"), call("get_case_status")])
    agent = Agent(llm, "sys", tools=[slow_tool, fast_tool])
    task = asyncio.create_task(_say(agent, "call them"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _roles(agent) == ["user:text", "model:call+call", "user:resp+resp"]
    responses = [p.function_response.response for p in agent.history[2].parts]  # type: ignore[union-attr]
    assert responses == [{"error": "interrupted before running"}] * 2


async def test_cancel_while_model_streams_drops_unfinished_calls() -> None:
    tool, seen = _tool("get_case_status")
    llm = FakeLLM(["Let me ", call("get_case_status"), HANG])
    agent = Agent(llm, "sys", tools=[tool])
    task = asyncio.create_task(_say(agent, "status"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _roles(agent) == ["user:text", "model:text"] and seen == []


async def test_interrupt_does_not_touch_a_function_call_turn() -> None:
    agent = Agent(FakeLLM(), "sys")
    agent.history = [
        types.Content(role="user", parts=[types.Part(text="hi")]),
        types.Content(role="model", parts=[call("get_case_status")]),
    ]
    agent.apply_interrupt("")
    assert len(agent.history) == 2


async def test_trimmed_history_never_starts_with_a_function_response() -> None:
    tool, _ = _tool("get_case_status")
    replies = []
    for i in range(6):
        replies += [[call("get_case_status")], [f"R{i}. "]]
    agent = Agent(FakeLLM(*replies), "sys", max_history=5, tools=[tool])
    for i in range(6):
        await _say(agent, f"turn {i}")
    first = agent.history[0]
    assert first.role == "user" and first.parts[0].text  # type: ignore[index]


# ---------------------------------------------------------------- Gemini stream parsing


class _Models:
    def __init__(self, chunks: list[types.GenerateContentResponse]) -> None:
        self.chunks = chunks
        self.config: types.GenerateContentConfig | None = None

    async def generate_content_stream(self, **kw: Any) -> Any:
        self.config = kw["config"]

        async def gen() -> Any:
            for c in self.chunks:
                yield c

        return gen()


def _chunk(*parts: types.Part) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=list(parts)))]
    )


async def test_gemini_stream_yields_text_and_call_parts_and_skips_thoughts() -> None:
    fc = types.Part.from_function_call(name="identify_stop", args={"stop_number": 14})
    models = _Models(
        [
            _chunk(types.Part(text="thinking...", thought=True)),
            _chunk(types.Part(text="Checking. ")),
            _chunk(fc),
            types.GenerateContentResponse(candidates=[]),
        ]
    )
    client = type("C", (), {})()
    client.aio = type("A", (), {"models": models})()
    llm = gemini.GeminiClient(client, model="m")
    decl = [types.Tool(function_declarations=[])]
    items = [i async for i in llm.stream("sys", [], tools=decl)]
    assert items[0] == "Checking. "
    assert isinstance(items[1], types.Part) and items[1].function_call.name == "identify_stop"
    assert len(items) == 2
    assert models.config is not None and models.config.tools == decl
    assert models.config.automatic_function_calling.disable is True  # type: ignore[union-attr]
