"""Agent: system prompt + conversation history + streamed turns (SPEC 8.1).

Phase 1 has no tools; the tool loop is added here in Phase 2.
"""

from collections.abc import AsyncIterator
from pathlib import Path

from google.genai import types

from app.llm.gemini import LLMClient

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"


def load_prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")


def _content(role: str, text: str) -> types.Content:
    return types.Content(role=role, parts=[types.Part(text=text)])


class Agent:
    def __init__(self, llm: LLMClient, system_prompt: str, max_history: int = 40) -> None:
        self.llm = llm
        self.system_prompt = system_prompt
        self.max_history = max_history
        self.history: list[types.Content] = []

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

    def _trim(self) -> None:
        if len(self.history) > self.max_history:
            self.history = self.history[-self.max_history :]
            while self.history and self.history[0].role != "user":
                self.history.pop(0)
