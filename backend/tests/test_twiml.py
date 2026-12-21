import xml.etree.ElementTree as ET

import httpx
import pytest
from conftest import AUTH_TOKEN, BASE_URL, FakeLLM
from twilio.request_validator import RequestValidator

from app.config import Settings
from app.main import create_app

PARAMS = {"CallSid": "CA123", "From": "+15550001111", "To": "+15550002222", "Direction": "inbound"}


def _signed(path: str, params: dict[str, str]) -> dict[str, str]:
    signature = RequestValidator(AUTH_TOKEN).compute_signature(f"{BASE_URL}{path}", params)
    return {"X-Twilio-Signature": signature}


async def _post(settings: Settings, path: str, params: dict[str, str], headers: dict[str, str]):
    app = create_app(settings, llm=FakeLLM())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://internal") as client:
        return await client.post(path, data=params, headers=headers)


async def test_courier_twiml_with_valid_signature(settings: Settings) -> None:
    response = await _post(settings, "/twiml/courier", PARAMS, _signed("/twiml/courier", PARAMS))
    assert response.status_code == 200
    root = ET.fromstring(response.text)
    connect = root.find("Connect")
    assert connect is not None
    assert connect.get("action") == f"{BASE_URL}/twiml/relay-ended"
    relay = connect.find("ConversationRelay")
    assert relay is not None
    assert relay.get("url") == "wss://example.ngrok-free.app/ws/relay"
    assert relay.get("welcomeGreeting") == "FirstDrop. Which driver and stop?"
    assert relay.get("interruptible") == "any"
    assert relay.get("welcomeGreetingInterruptible") == "any"
    assert relay.get("dtmfDetection") == "true"
    assert relay.get("ttsProvider") == "ElevenLabs"
    assert relay.get("voice") is None  # empty COURIER_VOICE -> Twilio default
    param = relay.find("Parameter")
    assert param is not None
    assert (param.get("name"), param.get("value")) == ("role", "courier")


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Twilio-Signature": "bogus"}],
    ids=["missing", "invalid"],
)
async def test_courier_twiml_rejects_bad_signature(
    settings: Settings, headers: dict[str, str]
) -> None:
    response = await _post(settings, "/twiml/courier", PARAMS, headers)
    assert response.status_code == 403


async def test_signature_over_different_params_rejected(settings: Settings) -> None:
    headers = _signed("/twiml/courier", PARAMS)
    tampered = {**PARAMS, "From": "+15559999999"}
    response = await _post(settings, "/twiml/courier", tampered, headers)
    assert response.status_code == 403


async def test_webhooks_rejected_without_auth_token(settings: Settings) -> None:
    no_token = settings.model_copy(update={"twilio_auth_token": ""})
    response = await _post(no_token, "/twiml/courier", PARAMS, _signed("/twiml/courier", PARAMS))
    assert response.status_code == 403


async def test_relay_ended_hangs_up(settings: Settings) -> None:
    params = {"CallSid": "CA123", "SessionStatus": "ended", "HandoffData": "{}"}
    response = await _post(
        settings, "/twiml/relay-ended", params, _signed("/twiml/relay-ended", params)
    )
    assert response.status_code == 200
    assert ET.fromstring(response.text).find("Hangup") is not None


def test_invalid_voice_config_fails_at_startup(settings: Settings) -> None:
    bad = settings.model_copy(update={"courier_voice": "not-a-voice"})
    with pytest.raises(RuntimeError, match="courier"):
        create_app(bad, llm=FakeLLM())
    unknown = settings.model_copy(update={"recipient_tts_provider": "Acme"})
    with pytest.raises(RuntimeError, match="unknown TTS provider"):
        create_app(unknown, llm=FakeLLM())


def test_elevenlabs_voice_with_model_suffix_allowed(settings: Settings) -> None:
    ok = settings.model_copy(update={"courier_voice": "21m00Tcm4TlvDq8ikWAM-v4-0.35_0.8"})
    assert ok.voice_config_errors() == []
