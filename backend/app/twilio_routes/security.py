"""Twilio request validation (SPEC 5.5).

Webhooks: X-Twilio-Signature over PUBLIC_BASE_URL + path (+ query) and the form params.
Bodies are parsed with the standard library (no python-multipart; proposed D-009).

WebSocket: Twilio sends X-Twilio-Signature on the Conversation Relay handshake, but the
docs don't say exactly which URL is signed. Until confirmed on a real call (proposed D-008)
the handshake check is logged, not enforced; `setup.accountSid` is always enforced.
"""

from urllib.parse import parse_qsl

from fastapi import HTTPException, Request, WebSocket
from twilio.request_validator import RequestValidator

from app.config import Settings
from app.observability import log_event

ENFORCE_WS_SIGNATURE = False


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
    """Check the handshake signature against the candidate URLs; log which one matched."""
    signature = websocket.headers.get("x-twilio-signature", "")
    if not signature or not settings.twilio_auth_token:
        log_event("ws_signature", result="missing", enforced=ENFORCE_WS_SIGNATURE)
        return False
    validator = RequestValidator(settings.twilio_auth_token)
    query = websocket.url.query
    candidates = [settings.ws_relay_url, settings.public_url("/ws/relay")]
    for candidate in candidates:
        url = f"{candidate}?{query}" if query else candidate
        if validator.validate(url, {}, signature):
            log_event("ws_signature", result="valid", signed_url=url)
            return True
    log_event("ws_signature", result="invalid", enforced=ENFORCE_WS_SIGNATURE)
    return False
