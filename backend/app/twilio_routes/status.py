"""Outbound call status callbacks (SPEC 5.2): `/twilio/call-status?case_id=...`."""

from fastapi import APIRouter, Request, Response

from app.config import Settings
from app.observability import log_event
from app.twilio_routes.security import verify_twilio_webhook

router = APIRouter()


@router.post("/twilio/call-status")
async def call_status(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    params = await verify_twilio_webhook(request, settings)
    case_id = request.query_params.get("case_id", "")
    status = params.get("CallStatus", "")
    channel = getattr(request.app.state, "recipient_channel", None)
    manager = getattr(request.app.state, "manager", None)
    if channel is None or manager is None:
        log_event("call_status_ignored", case_id=case_id, status=status)
    else:
        await channel.on_status(case_id, params.get("CallSid", ""), status, manager)
    return Response(status_code=204)
