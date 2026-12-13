"""Gemini streaming client via google-genai (SPEC 8.1, D-001).

Automatic function calling is disabled; the tool loop (Phase 2) runs in agents/base.py.
"""

from collections.abc import AsyncIterator
from typing import Protocol

from google import genai
from google.genai import types

from app.observability import log_event

FALLBACK_LINE = "Sorry, I'm having trouble right now. Please try again in a moment."


class LLMError(Exception):
    """The LLM failed after retrying; the caller should speak a fallback line."""


class LLMClient(Protocol):
    def stream(self, system: str, history: list[types.Content]) -> AsyncIterator[str]: ...


class GeminiClient:
    def __init__(
        self,
        api_key: str,
        model: str,
        thinking_budget: int = 0,
        temperature: float = 0.4,
        max_output_tokens: int = 200,
    ) -> None:
        self.model = model
        self._client = genai.Client(api_key=api_key)
        self._config = types.GenerateContentConfig(
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=(
                types.ThinkingConfig(thinking_budget=thinking_budget)
                if thinking_budget >= 0
                else None
            ),
        )

    async def stream(self, system: str, history: list[types.Content]) -> AsyncIterator[str]:
        config = self._config.model_copy(update={"system_instruction": system})
        for attempt in (1, 2):
            produced = False
            try:
                response = await self._client.aio.models.generate_content_stream(
                    model=self.model, contents=history, config=config
                )
                async for chunk in response:
                    if chunk.text:
                        produced = True
                        yield chunk.text
                return
            except Exception as exc:  # retry once on any API/transport error
                log_event("llm_error", attempt=attempt, error=type(exc).__name__, detail=str(exc))
                if produced or attempt == 2:
                    raise LLMError(str(exc)) from exc


class UnavailableLLM:
    """Used when GOOGLE_API_KEY is not set: every turn falls back."""

    async def stream(self, system: str, history: list[types.Content]) -> AsyncIterator[str]:
        raise LLMError("GOOGLE_API_KEY not set")
        yield ""  # pragma: no cover  (makes this an async generator)
