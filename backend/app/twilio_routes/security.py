"""Twilio request validation (SPEC 5.5).

Webhooks: X-Twilio-Signature over PUBLIC_BASE_URL + path (+ query) and the form params.
Bodies are parsed with the standard library (no python-multipart; proposed D-009).

WebSocket: Twilio sends X-Twilio-Signature on the Conversation Relay handshake, signed over
the wss:// form of the relay URL (confirmed on a real call, D-008). It is enforced, and
`setup.accountSid` is checked as well.
"""

from urllib.parse import parse_qsl

from fastapi import HTTPException, Request, WebSocket
from twilio.request_validator import RequestValidator

from app.config import Settings
from app.observability import log_event


async def verify_twilio_webhook(request: Request, settings: Settings) -> dict[str, str]:
    """Return the form params if the signature is valid, else raise 403."""
    body = (await request.body()).decode("utf-8")
    params = dict(parse_qsl(body, keep_blank_values=True))
    url = settings.public_url(request.url.path, request.url.query)
    signature = request.headers.get("X-Twilio-Signature", "")
    if not settings.twilio_auth_token or not settings.public_base_url:
        log_event("webhook_rejected", reason="twilio auth token or PUBLIC_BASE_URL not set")
        raise HTTPException(status_code=403)
    if not RequestValidator(settings.twilio_auth_token).validate(url, params, signature):
        log_event("webhook_rejected", reason="bad signature", path=request.url.path)
        raise HTTPException(status_code=403)
    return params


def check_ws_signature(websocket: WebSocket, settings: Settings) -> bool:
    """True if the handshake carries a valid signature over the wss:// relay URL."""
    signature = websocket.headers.get("x-twilio-signature", "")
    if not signature or not settings.twilio_auth_token or not settings.public_base_url:
        log_event("ws_signature", result="missing")
        return False
    query = websocket.url.query
    url = f"{settings.ws_relay_url}?{query}" if query else settings.ws_relay_url
    if RequestValidator(settings.twilio_auth_token).validate(url, {}, signature):
        log_event("ws_signature", result="valid")
        return True
    log_event("ws_signature", result="invalid")
    return False
