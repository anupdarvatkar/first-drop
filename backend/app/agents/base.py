"""Agent: system prompt + conversation history + streamed turns with a tool loop (SPEC 8.1).

`respond()` yields only text to speak. Tool calls from the model are run here, between
model turns, and never reach the caller. Automatic function calling stays off (D-001).
"""

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from google.genai import types

from app.llm.gemini import LLMClient, LLMError
from app.observability import log_event
from app.orchestrator.events import LegEvent

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

# Spoken by Twilio as the Conversation Relay welcomeGreeting, and seeded into the agent's
# history so the model knows what it already said (D-013).
COURIER_GREETING = "FirstDrop. Which driver and stop?"
# Stand-in caller turn before the greeting: Gemini expects a conversation to open with a
# user turn. Never spoken.
CALL_CONNECTED = "(call connected)"

# SPEC 6: if the model hasn't started phrasing an event by then, speak the template.
EVENT_FIRST_TOKEN_S = 1.5

MAX_TOOL_ROUNDS = 4  # after this many rounds of tool calls the model must answer in text

ToolHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON schema for the arguments
    handler: ToolHandler
    filler: str | None = None  # spoken before running it if the model said nothing (SPEC 11)

    def declaration(self) -> types.FunctionDeclaration:
        return types.FunctionDeclaration(
            name=self.name, description=self.description, parameters_json_schema=self.parameters
        )


@dataclass
class TurnMetrics:
    tool_ms: int = 0
    tool_calls: list[str] = field(default_factory=list)


@lru_cache
def load_prompt(name: str) -> str:
    """Read a prompt file once per process (SPEC 8.4: loaded at startup)."""
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")


def _content(role: str, text: str) -> types.Content:
    return types.Content(role=role, parts=[types.Part(text=text)])


def _is_caller_turn(content: types.Content) -> bool:
    """A user turn with text (not a function response): a safe start for trimmed history."""
    return content.role == "user" and any(p.text for p in content.parts or [])


class Agent:
    def __init__(
        self,
        llm: LLMClient,
        system_prompt: str,
        max_history: int = 40,
        greeting: str | None = None,
        tools: list[Tool] | None = None,
        context: Callable[[], str | None] | None = None,
    ) -> None:
        self.llm = llm
        self.system_prompt = system_prompt
        self.max_history = max_history
        self.tools = {t.name: t for t in tools or []}
        self._declarations = (
            [types.Tool(function_declarations=[t.declaration() for t in self.tools.values()])]
            if self.tools
            else None
        )
        self.context = context
        self.history: list[types.Content] = []
        self.last_turn = TurnMetrics()
        # The opening (stand-in caller turn + greeting) survives trimming (D-013).
        self._opening_len = 0
        if greeting:
            self.history = [_content("user", CALL_CONNECTED), _content("model", greeting)]
            self._opening_len = 2

    def system(self) -> str:
        """System prompt plus the current case state, refreshed every model call (SPEC 8.4)."""
        state = self.context() if self.context else None
        if not state:
            return self.system_prompt
        return f"{self.system_prompt}\n\n## Current case state (JSON)\n{state}"

    async def respond(self, user_text: str) -> AsyncIterator[str]:
        """Stream a reply, running tool calls in between. Whatever was generated (even if
        cancelled) is kept in history, and every function call in history gets a response."""
        self.history.append(_content("user", user_text))
        self._trim()
        self.last_turn = TurnMetrics()
        for round_ in range(MAX_TOOL_ROUNDS + 1):
            tools = self._declarations if round_ < MAX_TOOL_ROUNDS else None
            texts: list[str] = []
            calls: list[types.Part] = []
            complete = False
            try:
                async for item in self.llm.stream(self.system(), list(self.history), tools=tools):
                    if isinstance(item, str):
                        texts.append(item)
                        yield item
                    else:
                        calls.append(item)
                complete = True
            finally:
                parts = [types.Part(text="".join(texts))] if texts else []
                if complete:  # calls only count once the model finished; else drop them
                    parts += calls
                if parts:
                    self.history.append(types.Content(role="model", parts=parts))
            if not calls:
                return
            filler = self._filler(calls)
            if filler and not texts:
                yield filler.rstrip() + " "  # the next sentence follows straight on
            await self._run_calls(calls)

    def _filler(self, calls: list[types.Part]) -> str | None:
        for part in calls:
            tool = self.tools.get(part.function_call.name or "") if part.function_call else None
            if tool and tool.filler:
                return tool.filler
        return None

    async def _run_calls(self, calls: list[types.Part]) -> None:
        responses: list[types.Part] = []
        try:
            for part in calls:
                call = part.function_call
                assert call is not None and call.name
                result = await self._run_tool(call.name, dict(call.args or {}))
                responses.append(types.Part.from_function_response(name=call.name, response=result))
        finally:
            for part in calls[len(responses) :]:  # cancelled before these ran
                name = part.function_call.name if part.function_call else "unknown"
                responses.append(
                    types.Part.from_function_response(
                        name=name or "unknown", response={"error": "interrupted before running"}
                    )
                )
            self.history.append(types.Content(role="user", parts=responses))

    async def _run_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        tool = self.tools.get(name)
        start = time.perf_counter()
        if tool is None:
            result: dict[str, Any] = {"error": f"unknown tool {name}"}
        else:
            try:
                result = await tool.handler(args)
            except Exception as exc:  # a broken tool must not end the call
                log_event("tool_failed", tool=name, error=type(exc).__name__, detail=str(exc))
                result = {"error": "tool failed"}
        ms = round((time.perf_counter() - start) * 1000)
        self.last_turn.tool_ms += ms
        self.last_turn.tool_calls.append(name)
        log_event("tool_call", tool=name, args=args, ms=ms, ok="error" not in result)
        return result

    def apply_interrupt(self, heard: str) -> None:
        """Replace the last reply with what the caller actually heard before barging in."""
        if not self.history or self.history[-1].role != "model":
            return
        last = self.history[-1]
        if any(p.function_call for p in last.parts or []):
            return  # not a spoken reply
        if heard.strip():
            self.history[-1] = _content("model", heard)
        else:
            self.history.pop()
            self._opening_len = min(self._opening_len, len(self.history))

    def add_spoken(self, text: str) -> None:
        """Record a line spoken to the caller without the model (template, fallback), so the
        model knows it was said. Joins the previous reply if that was also spoken text."""
        last = self.history[-1] if self.history else None
        if (
            last is not None
            and last.role == "model"
            and not any(p.function_call for p in last.parts or [])
        ):
            said = "".join(p.text or "" for p in last.parts or [])
            self.history[-1] = _content("model", f"{said.rstrip()} {text}".strip())
        else:
            self.history.append(_content("model", text))

    def add_note(self, text: str) -> None:
        """Add a non-spoken user-side note (e.g. an [EVENT] line) without running a turn."""
        self.history.append(_content("user", text))

    def _trim(self) -> None:
        if len(self.history) <= self.max_history:
            return
        opening = self.history[: self._opening_len]
        rest = self.history[self._opening_len :]
        rest = rest[-(self.max_history - len(opening)) :]
        while rest and not _is_caller_turn(rest[0]):
            rest.pop(0)
        self.history = opening + rest


async def speak_event(
    agent: Agent, event: LegEvent, first_token_s: float = EVENT_FIRST_TOKEN_S
) -> AsyncIterator[str]:
    """Tell the caller about an orchestrator event (SPEC 6).

    Template events (progress, "picked up") are spoken as-is with no LLM call (latency).
    Others (the courier's outcome, the recipient's "courier gone") are added to the history
    as an [EVENT] line and the model phrases them; the template text is included so the
    model has the exact words to pass on. If the model is slow to start or fails, the
    template is spoken instead: the caller must always get it.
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
