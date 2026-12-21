"""Agent: system prompt + conversation history + streamed turns (SPEC 8.1).

Phase 1 has no tools; the tool loop is added here in Phase 2.
"""

from collections.abc import AsyncIterator
from pathlib import Path

from google.genai import types

from app.llm.gemini import LLMClient

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

# Spoken by Twilio as the Conversation Relay welcomeGreeting, and seeded into the agent's
# history so the model knows what it already said (D-013).
COURIER_GREETING = "FirstDrop. Which driver and stop?"
# Stand-in caller turn before the greeting: Gemini expects a conversation to open with a
# user turn. Never spoken.
CALL_CONNECTED = "(call connected)"


def load_prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")


def _content(role: str, text: str) -> types.Content:
    return types.Content(role=role, parts=[types.Part(text=text)])


class Agent:
    def __init__(
        self,
        llm: LLMClient,
        system_prompt: str,
        max_history: int = 40,
        greeting: str | None = None,
    ) -> None:
        self.llm = llm
        self.system_prompt = system_prompt
        self.max_history = max_history
        self.history: list[types.Content] = []
        # The opening (stand-in caller turn + greeting) survives trimming (D-013).
        self._opening_len = 0
        if greeting:
            self.history = [_content("user", CALL_CONNECTED), _content("model", greeting)]
            self._opening_len = 2

    async def respond(self, user_text: str) -> AsyncIterator[str]:
        """Stream a reply. Whatever was generated (even if cancelled) is kept in history."""
        self.history.append(_content("user", user_text))
        self._trim()
        produced: list[str] = []
        try:
            async for piece in self.llm.stream(self.system_prompt, list(self.history)):
                produced.append(piece)
                yield piece
        finally:
            if produced:
                self.history.append(_content("model", "".join(produced)))

    def apply_interrupt(self, heard: str) -> None:
        """Replace the last reply with what the caller actually heard before barging in."""
        if not self.history or self.history[-1].role != "model":
            return
        if heard.strip():
            self.history[-1] = _content("model", heard)
        else:
            self.history.pop()
            self._opening_len = min(self._opening_len, len(self.history))

    def _trim(self) -> None:
        if len(self.history) <= self.max_history:
            return
        opening = self.history[: self._opening_len]
        rest = self.history[self._opening_len :]
        rest = rest[-(self.max_history - len(opening)) :]
        while rest and rest[0].role != "user":
            rest.pop(0)
        self.history = opening + rest
