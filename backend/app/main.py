"""FastAPI application entry point.

Run from the backend/ folder:  uvicorn app.main:app --port 8080
"""

from fastapi import FastAPI, WebSocket

from app.agents.base import Agent, load_prompt
from app.config import Settings, get_settings
from app.llm.gemini import GeminiClient, LLMClient, UnavailableLLM
from app.observability import configure_logging, log_event
from app.relay.session import RelaySession
from app.twilio_routes.twiml import router as twiml_router


def create_app(settings: Settings | None = None, llm: LLMClient | None = None) -> FastAPI:
    settings = settings or get_settings()
    errors = settings.voice_config_errors()
    if errors:
        raise RuntimeError("Invalid voice configuration: " + "; ".join(errors))
    configure_logging()

    if llm is None:
        if settings.google_api_key:
            llm = GeminiClient(
                api_key=settings.google_api_key,
                model=settings.gemini_model,
                thinking_budget=settings.gemini_thinking_budget,
            )
        else:
            log_event("llm_unavailable", reason="GOOGLE_API_KEY not set")
            llm = UnavailableLLM()
    prompts = {"courier": load_prompt("echo")}  # Phase 1: one echo prompt for every leg

    def make_agent(role: str) -> Agent:
        return Agent(llm, prompts.get(role, prompts["courier"]))

    app = FastAPI(title="FirstDrop")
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
