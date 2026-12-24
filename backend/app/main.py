"""FastAPI application entry point.

Run from the backend/ folder:  uvicorn app.main:app --port 8080

The lifespan opens the SQLite database (seeding it if empty) and creates the one
CaseManager shared by every call. Outbound recipient calls are enabled when Twilio is
configured (account, token, phone number, PUBLIC_BASE_URL).
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date

from fastapi import FastAPI, WebSocket

from app.agents.base import load_prompt, speak_event
from app.agents.courier import build_courier_agent
from app.agents.recipient import build_recipient_agent
from app.config import Settings, get_settings
from app.db import connect
from app.llm.gemini import GeminiClient, LLMClient, make_llm
from app.observability import configure_logging, log_event
from app.orchestrator.case_manager import CaseError, CaseManager
from app.orchestrator.events import CaseState, LegEvent
from app.relay.protocol import SetupMessage
from app.relay.session import Leg, RelaySession
from app.seed import build_database
from app.telephony.calls import (
    Telephony,
    TwilioRecipientChannel,
    TwilioTelephony,
    twilio_configured,
)
from app.telephony.sms import OutcomeSms
from app.twilio_routes.status import router as status_router
from app.twilio_routes.twiml import router as twiml_router


def create_app(
    settings: Settings | None = None,
    llm: LLMClient | None = None,
    telephony: Telephony | None = None,
) -> FastAPI:
    """`llm` and `telephony` are injected by tests; by default Gemini and the Twilio SDK."""
    settings = settings or get_settings()
    errors = settings.voice_config_errors()
    if errors:
        raise RuntimeError("Invalid voice configuration: " + "; ".join(errors))
    configure_logging()

    if llm is None:
        llm = make_llm(settings)
    for name in ("courier", "recipient"):
        load_prompt(name)  # read once now, never from inside a call

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Warm Gemini in the background (D-012): startup isn't delayed, failures only log.
        warmup = asyncio.create_task(llm.warm_up()) if isinstance(llm, GeminiClient) else None
        await build_database(settings.database_file, date.today())  # no-op if seeded
        async with connect(settings.database_file) as conn:
            channel, sms = None, None
            if telephony is not None or twilio_configured(settings):
                phone = telephony or TwilioTelephony(settings)
                channel = TwilioRecipientChannel(settings, phone)
                sms = OutcomeSms(settings, phone)
            else:
                log_event("recipient_calls_disabled", reason="Twilio not fully configured")
            manager = CaseManager(conn, settings, channel, sms=sms)
            app.state.manager = manager
            app.state.recipient_channel = channel
            try:
                yield
            finally:
                await manager.close()
                if warmup and not warmup.done():
                    warmup.cancel()

    app = FastAPI(title="FirstDrop", lifespan=lifespan)
    app.state.settings = settings
    app.include_router(twiml_router)
    app.include_router(status_router)

    def make_leg(setup: SetupMessage) -> Leg | None:
        manager: CaseManager = app.state.manager
        if setup.customParameters.get("role") == "recipient":
            return recipient_leg(manager, setup.customParameters.get("case_id", ""))
        return courier_leg(manager)

    def recipient_leg(manager: CaseManager, case_id: str) -> Leg | None:
        try:
            manager.live(case_id)
        except CaseError:
            return None
        ended: list[str] = []
        agent = build_recipient_agent(llm, manager, case_id, on_end=ended.append)

        def end_reason() -> str | None:
            """The agent called end_call, or the case is over (the courier left: D-025)."""
            if ended:
                return ended[0]
            return "case closed" if manager.state(case_id) == CaseState.CLOSED else None

        return Leg(
            agent,
            case_id=lambda: case_id,
            events=lambda: manager.recipient_events(case_id),
            speak_event=lambda event: speak_event(agent, event),
            end_reason=end_reason,
        )

    def courier_leg(manager: CaseManager) -> Leg:
        agent, cc = build_courier_agent(llm, manager)

        def events() -> asyncio.Queue[LegEvent] | None:
            return manager.courier_events(cc.case_id) if cc.case_id else None

        async def closed() -> None:
            """The courier hung up. After the outcome was delivered the case is done
            (SPEC 6: courier informed -> CLOSED); before that it is COURIER_GONE."""
            if cc.case_id is None:
                return
            state = manager.state(cc.case_id)
            if state == CaseState.OUTCOME_DECIDED and manager.courier_events(cc.case_id).empty():
                await manager.confirm_courier_done(cc.case_id)
            elif state != CaseState.CLOSED:
                await manager.courier_gone(cc.case_id)

        return Leg(
            agent,
            case_id=lambda: cc.case_id,
            events=events,
            speak_event=lambda event: speak_event(agent, event),
            on_close=closed,
        )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.websocket("/ws/relay")
    async def ws_relay(websocket: WebSocket) -> None:
        manager: CaseManager | None = getattr(app.state, "manager", None)
        recorder = manager.record_turn if manager else None
        await RelaySession(websocket, settings, make_leg, recorder).run()

    return app


app = create_app()
