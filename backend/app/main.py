"""FastAPI application entry point.

Run from the backend/ folder:  uvicorn app.main:app --port 8080
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket

from app.agents.base import COURIER_GREETING, Agent, load_prompt
from app.config import Settings, get_settings
from app.llm.gemini import GeminiClient, LLMClient, make_llm
from app.observability import configure_logging
from app.relay.session import RelaySession
from app.twilio_routes.twiml import router as twiml_router


def create_app(settings: Settings | None = None, llm: LLMClient | None = None) -> FastAPI:
    settings = settings or get_settings()
    errors = settings.voice_config_errors()
    if errors:
        raise RuntimeError("Invalid voice configuration: " + "; ".join(errors))
    configure_logging()

    if llm is None:
        llm = make_llm(settings)
    prompts = {"courier": load_prompt("echo")}  # Phase 1: one echo prompt for every leg

    def make_agent(role: str) -> Agent:
        # Phase 1 has only the courier route; the recipient greeting arrives in Phase 3.
        greeting = COURIER_GREETING if role == "courier" else None
        return Agent(llm, prompts.get(role, prompts["courier"]), greeting=greeting)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # Warm Gemini in the background (D-012): startup isn't delayed, failures only log.
        warmup = asyncio.create_task(llm.warm_up()) if isinstance(llm, GeminiClient) else None
        yield
        if warmup and not warmup.done():
            warmup.cancel()

    app = FastAPI(title="FirstDrop", lifespan=lifespan)
    app.state.settings = settings
    app.include_router(twiml_router)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.websocket("/ws/relay")
    async def ws_relay(websocket: WebSocket) -> None:
        await RelaySession(websocket, settings, make_agent).run()

    return app


app = create_app()
