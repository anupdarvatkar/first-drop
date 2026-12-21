"""Gemini streaming client via google-genai (SPEC 8.1, D-001).

Automatic function calling is disabled; the tool loop (Phase 2) runs in agents/base.py.
Auth is Vertex AI with Application Default Credentials or a Gemini API key (D-011).
"""

import time
from collections.abc import AsyncIterator
from typing import Protocol

from google import genai
from google.genai import types

from app.config import Settings
from app.observability import log_event

FALLBACK_LINE = "Sorry, I'm having trouble right now. Please try again in a moment."


class LLMError(Exception):
    """The LLM failed after retrying; the caller should speak a fallback line."""


# What a stream yields: spoken text, or a Part carrying a function call. The whole Part is
# kept (not just the FunctionCall) so any thought signature goes back to Gemini unchanged.
StreamItem = str | types.Part


class LLMClient(Protocol):
    def stream(
        self,
        system: str,
        history: list[types.Content],
        tools: list[types.Tool] | None = None,
    ) -> AsyncIterator[StreamItem]: ...


def make_genai_client(settings: Settings) -> genai.Client:
    """Build the google-genai client from settings. Values are passed explicitly, so the
    SDK's own GOOGLE_* environment lookup never decides which backend we talk to."""
    error = settings.gemini_config_error()
    if error:
        raise ValueError(error)
    if settings.google_genai_use_vertexai:
        return genai.Client(
            vertexai=True,
            project=settings.google_cloud_project,
            location=settings.google_cloud_location,
        )
    return genai.Client(api_key=settings.google_api_key)


def describe_backend(settings: Settings) -> dict[str, str]:
    """Non-secret description of the Gemini backend, for logs."""
    if settings.google_genai_use_vertexai:
        return {
            "backend": "vertex",
            "project": settings.google_cloud_project,
            "location": settings.google_cloud_location,
        }
    return {"backend": "gemini-api"}


class GeminiClient:
    def __init__(
        self,
        client: genai.Client,
        model: str,
        thinking_budget: int = 0,
        temperature: float = 0.4,
        max_output_tokens: int = 200,
    ) -> None:
        self.model = model
        self._client = client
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

    async def stream(
        self,
        system: str,
        history: list[types.Content],
        tools: list[types.Tool] | None = None,
    ) -> AsyncIterator[StreamItem]:
        config = self._config.model_copy(update={"system_instruction": system, "tools": tools})
        for attempt in (1, 2):
            produced = False
            try:
                response = await self._client.aio.models.generate_content_stream(
                    model=self.model, contents=history, config=config
                )
                async for chunk in response:
                    for part in _parts(chunk):
                        if part.function_call:
                            produced = True
                            yield part
                        elif part.text and not part.thought:
                            produced = True
                            yield part.text
                return
            except Exception as exc:  # retry once on any API/transport error
                log_event("llm_error", attempt=attempt, error=type(exc).__name__, detail=str(exc))
                if produced or attempt == 2:
                    raise LLMError(str(exc)) from exc

    async def warm_up(self) -> None:
        """One tiny request, outside any call, so the first real turn doesn't pay for
        connection setup and credential fetch (D-012). Never raises."""
        start = time.perf_counter()
        history = [types.Content(role="user", parts=[types.Part(text="Hi")])]
        try:
            async for _ in self.stream("Reply with one word.", history):
                pass
        except LLMError as exc:
            log_event("llm_warmup", outcome="failed", error=str(exc)[:200])
            return
        ms = round((time.perf_counter() - start) * 1000)
        log_event("llm_warmup", outcome="ok", ms=ms)


def _parts(chunk: types.GenerateContentResponse) -> list[types.Part]:
    candidate = chunk.candidates[0] if chunk.candidates else None
    if candidate is None or candidate.content is None:
        return []
    return list(candidate.content.parts or [])


class UnavailableLLM:
    """Used when Gemini is not configured: every turn falls back."""

    async def stream(
        self,
        system: str,
        history: list[types.Content],
        tools: list[types.Tool] | None = None,
    ) -> AsyncIterator[StreamItem]:
        raise LLMError("Gemini is not configured")
        yield ""  # pragma: no cover  (makes this an async generator)


def make_llm(settings: Settings) -> "GeminiClient | UnavailableLLM":
    """Gemini if configured; otherwise (or if credentials can't be loaded, e.g. no ADC)
    a stand-in that makes every turn speak the fallback line, so the server still starts."""
    gemini_error = settings.gemini_config_error()
    if gemini_error is None:
        try:
            client = make_genai_client(settings)
        except Exception as exc:
            gemini_error = f"{type(exc).__name__}: {exc}"
        else:
            log_event("llm_configured", model=settings.gemini_model, **describe_backend(settings))
            return GeminiClient(
                client,
                model=settings.gemini_model,
                thinking_budget=settings.gemini_thinking_budget,
            )
    log_event("llm_unavailable", reason=gemini_error)
    return UnavailableLLM()
