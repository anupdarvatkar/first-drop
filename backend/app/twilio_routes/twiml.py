"""TwiML webhooks (SPEC 5.1, 5.2, 5.3)."""

from fastapi import APIRouter, Request, Response
from twilio.twiml.voice_response import Connect, VoiceResponse

from app.agents.base import COURIER_GREETING
from app.agents.recipient import recipient_greeting
from app.config import Settings
from app.observability import log_event
from app.telephony.calls import Answer
from app.twilio_routes.security import verify_twilio_webhook

router = APIRouter()

COURIER_HINTS = "stop,driver,neighbour,pickup point,safe place,nobody home,signature"
RECIPIENT_HINTS = "neighbour,number,pickup point,redelivery,tomorrow,morning,afternoon,door"
# Left on an answering machine: no parcel details, nothing to act on (SPEC 5.2).
VOICEMAIL = (
    "Hello, this is FirstDrop about a parcel delivery. "
    "We'll send you a text message with the details. Goodbye."
)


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


def recipient_twiml(settings: Settings, case_id: str, greeting: str) -> VoiceResponse:
    response = VoiceResponse()
    connect = Connect(action=settings.public_url("/twiml/relay-ended"))
    relay = connect.conversation_relay(
        url=settings.ws_relay_url,
        welcome_greeting=greeting,
        welcome_greeting_interruptible="any",
        interruptible="any",
        tts_provider=settings.recipient_tts_provider,
        voice=settings.recipient_voice or None,
        hints=RECIPIENT_HINTS,
    )
    relay.parameter(name="role", value="recipient")
    relay.parameter(name="case_id", value=case_id)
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


@router.post("/twiml/recipient")
async def twiml_recipient(request: Request) -> Response:
    """The outbound recipient call was answered; machine detection has run (SPEC 5.2)."""
    settings: Settings = request.app.state.settings
    params = await verify_twilio_webhook(request, settings)
    case_id = request.query_params.get("case_id", "")
    channel = getattr(request.app.state, "recipient_channel", None)
    manager = getattr(request.app.state, "manager", None)
    answer = Answer.HANGUP
    if channel is not None and manager is not None:
        answer = await channel.on_answer(
            case_id, params.get("CallSid", ""), params.get("AnsweredBy", ""), manager
        )
    if answer == Answer.CONNECT:
        return _xml(recipient_twiml(settings, case_id, recipient_greeting(manager, case_id)))
    response = VoiceResponse()
    if answer == Answer.VOICEMAIL:
        response.say(VOICEMAIL)
    else:
        log_event("recipient_twiml_no_leg", case_id=case_id, call_sid=params.get("CallSid"))
    response.hangup()
    return _xml(response)
