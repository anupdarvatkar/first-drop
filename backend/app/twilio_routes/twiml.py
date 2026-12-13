"""TwiML webhooks (SPEC 5.1, 5.3)."""

from fastapi import APIRouter, Request, Response
from twilio.twiml.voice_response import Connect, VoiceResponse

from app.config import Settings
from app.observability import log_event
from app.twilio_routes.security import verify_twilio_webhook

router = APIRouter()

COURIER_GREETING = "FirstDrop. Which driver and stop?"
COURIER_HINTS = "stop,driver,neighbour,pickup point,safe place,nobody home,signature"


def _xml(response: VoiceResponse) -> Response:
    return Response(content=str(response), media_type="application/xml")


def courier_twiml(settings: Settings) -> VoiceResponse:
    response = VoiceResponse()
    connect = Connect(action=settings.public_url("/twiml/relay-ended"))
    relay = connect.conversation_relay(
        url=settings.ws_relay_url,
        welcome_greeting=COURIER_GREETING,
        welcome_greeting_interruptible="any",
        interruptible="any",
        dtmf_detection=True,
        tts_provider=settings.courier_tts_provider,
        voice=settings.courier_voice or None,
        hints=COURIER_HINTS,
    )
    relay.parameter(name="role", value="courier")
    response.append(connect)
    return response


@router.post("/twiml/courier")
async def twiml_courier(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    params = await verify_twilio_webhook(request, settings)
    log_event("courier_call_in", call_sid=params.get("CallSid"), direction=params.get("Direction"))
    return _xml(courier_twiml(settings))


@router.post("/twiml/relay-ended")
async def twiml_relay_ended(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    params = await verify_twilio_webhook(request, settings)
    # Field names (SessionStatus, HandoffData, ErrorCode, ...) aren't documented; log them all
    # once so we can confirm. Caller/callee numbers are left out of the log.
    safe = {k: v for k, v in params.items() if k not in {"From", "To", "Caller", "Called"}}
    log_event("relay_ended", call_sid=params.get("CallSid"), params=safe)
    response = VoiceResponse()
    response.hangup()
    return _xml(response)
