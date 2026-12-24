import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from conftest import ACCOUNT_SID, AUTH_TOKEN, BASE_URL, HANG, FakeLLM, history_text
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from twilio.request_validator import RequestValidator

from app.agents.base import CALL_CONNECTED, COURIER_GREETING
from app.config import Settings
from app.llm.gemini import FALLBACK_LINE, UnavailableLLM
from app.main import create_app

OPENING = [("user", CALL_CONNECTED), ("model", COURIER_GREETING)]


def _setup(account_sid: str = ACCOUNT_SID) -> str:
    return json.dumps(
        {
            "type": "setup",
            "sessionId": "VX1",
            "callSid": "CA1",
            "accountSid": account_sid,
            "from": "+15550001111",
            "to": "+15550002222",
            "direction": "inbound",
            "customParameters": {"role": "courier"},
        }
    )


def _signed(settings: Settings) -> dict[str, str]:
    """Handshake header as Twilio sends it: signed over the wss:// relay URL (D-008)."""
    signature = RequestValidator(AUTH_TOKEN).compute_signature(settings.ws_relay_url, {})
    return {"X-Twilio-Signature": signature}


@contextmanager
def _connect(settings: Settings, llm: Any) -> Iterator[Any]:
    with TestClient(create_app(settings, llm=llm)) as client:  # runs the lifespan
        with client.websocket_connect("/ws/relay", headers=_signed(settings)) as ws:
            yield ws


def _prompt(text: str) -> str:
    return json.dumps({"type": "prompt", "voicePrompt": text, "lang": "en-US", "last": True})


def _read_reply(ws: Any) -> list[dict[str, Any]]:
    """Read text messages until one with last=true."""
    messages = []
    while True:
        message = json.loads(ws.receive_text())
        messages.append(message)
        if message.get("last"):
            return messages


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    recorded: list[tuple[str, dict[str, Any]]] = []

    def record(event: str, level: int = 0, **fields: Any) -> None:
        recorded.append((event, fields))

    monkeypatch.setattr("app.relay.session.log_event", record)
    monkeypatch.setattr("app.twilio_routes.security.log_event", record)
    return recorded


def test_streams_reply_as_whole_word_tokens(settings: Settings, events: list) -> None:
    llm = FakeLLM(["Hel", "lo, driver ", "seven."])
    with _connect(settings, llm) as ws:
        ws.send_text(_setup())
        ws.send_text(_prompt("hi"))
        reply = _read_reply(ws)
    assert [m["type"] for m in reply] == ["text"] * len(reply)
    assert "".join(m["token"] for m in reply) == "Hello, driver seven."
    assert reply[-1]["last"] is True and all(not m["last"] for m in reply[:-1])
    assert history_text(llm.calls[0]) == OPENING + [("user", "hi")]


def test_interrupt_cancels_reply_and_fixes_history(settings: Settings, events: list) -> None:
    llm = FakeLLM(["Hello there, ", HANG], ["Sure. "])
    with _connect(settings, llm) as ws:
        ws.send_text(_setup())
        ws.send_text(_prompt("hi"))
        first = json.loads(ws.receive_text())
        assert first["token"] == "Hello there, " and first["last"] is False
        ws.send_text(
            json.dumps(
                {
                    "type": "interrupt",
                    "utteranceUntilInterrupt": "Hello there",
                    "durationUntilInterruptMs": 400,
                }
            )
        )
        ws.send_text(_prompt("what?"))
        second = _read_reply(ws)
    # Nothing more from the cancelled reply: the next tokens are the new reply only.
    assert "".join(m["token"] for m in second) == "Sure. "
    assert history_text(llm.calls[1]) == OPENING + [
        ("user", "hi"),
        ("model", "Hello there"),  # what the caller heard, not what was generated
        ("user", "what?"),
    ]
    outcomes = [f["outcome"] for e, f in events if e == "turn_latency"]
    assert outcomes == ["interrupted", "ok"]


def test_new_prompt_cancels_running_reply(settings: Settings, events: list) -> None:
    llm = FakeLLM(["Thinking ", HANG], ["Done. "])
    with _connect(settings, llm) as ws:
        ws.send_text(_setup())
        ws.send_text(_prompt("one"))
        assert json.loads(ws.receive_text())["token"] == "Thinking "
        ws.send_text(_prompt("two"))
        assert "".join(m["token"] for m in _read_reply(ws)) == "Done. "
    assert [f["outcome"] for e, f in events if e == "turn_latency"] == ["interrupted", "ok"]


def test_llm_failure_speaks_fallback(settings: Settings, events: list) -> None:
    with _connect(settings, UnavailableLLM()) as ws:
        ws.send_text(_setup())
        ws.send_text(_prompt("hi"))
        reply = _read_reply(ws)
    assert reply == [{"type": "text", "token": FALLBACK_LINE, "last": True}]
    assert [f["outcome"] for e, f in events if e == "turn_latency"] == ["fallback"]


def test_latency_logged_for_every_turn(settings: Settings, events: list) -> None:
    llm = FakeLLM(["One. "], ["Two. "], ["Three. "])
    with _connect(settings, llm) as ws:
        ws.send_text(_setup())
        for text in ("a", "b", "c"):
            ws.send_text(_prompt(text))
            _read_reply(ws)
    turns = [f for e, f in events if e == "turn_latency"]
    assert len(turns) == 3
    for turn in turns:
        assert turn["outcome"] == "ok"
        for key in ("prompt_to_first_text_ms", "llm_first_token_ms", "total_ms"):
            assert isinstance(turn[key], int) and turn[key] >= 0


def test_partial_prompt_is_ignored(settings: Settings, events: list) -> None:
    llm = FakeLLM(["Ok. "])
    with _connect(settings, llm) as ws:
        ws.send_text(_setup())
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "dri", "last": False}))
        ws.send_text(_prompt("driver seven"))
        _read_reply(ws)
    assert len(llm.calls) == 1
    assert history_text(llm.calls[0]) == OPENING + [("user", "driver seven")]


def test_wrong_account_sid_closes_socket(settings: Settings, events: list) -> None:
    llm = FakeLLM()
    with _connect(settings, llm) as ws:
        ws.send_text(_setup(account_sid="AC" + "9" * 32))
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
    assert closed.value.code == 1008
    assert llm.calls == []


def test_messages_before_setup_are_ignored(settings: Settings, events: list) -> None:
    llm = FakeLLM(["Hi. "])
    with _connect(settings, llm) as ws:
        ws.send_text(_prompt("too early"))
        ws.send_text('{"type":"bogus"}')
        ws.send_text(_setup())
        ws.send_text(_prompt("hello"))
        _read_reply(ws)
    assert history_text(llm.calls[0]) == OPENING + [("user", "hello")]
    assert any(e == "relay_message_before_setup" for e, _ in events)
    assert any(e == "relay_message_unparsed" for e, _ in events)


def test_ws_handshake_with_valid_signature_is_accepted(settings: Settings, events: list) -> None:
    llm = FakeLLM(["Hi. "])
    with _connect(settings, llm) as ws:
        ws.send_text(_setup())
        ws.send_text(_prompt("hello"))
        _read_reply(ws)
    assert [f["result"] for e, f in events if e == "ws_signature"] == ["valid"]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Twilio-Signature": "bogus"},
        # Signed over the https:// form: Twilio signs wss://, so this must not pass.
        {
            "X-Twilio-Signature": RequestValidator(AUTH_TOKEN).compute_signature(
                f"{BASE_URL}/ws/relay", {}
            )
        },
    ],
    ids=["missing", "bogus", "https-form"],
)
def test_ws_handshake_without_valid_signature_is_rejected(
    settings: Settings, events: list, headers: dict[str, str]
) -> None:
    llm = FakeLLM()
    client = TestClient(create_app(settings, llm=llm))
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect("/ws/relay", headers=headers):
            pass
    assert closed.value.code == 1008
    assert llm.calls == []
    assert [f["result"] for e, f in events if e == "ws_signature"] in (["missing"], ["invalid"])


def test_ws_signature_rejected_without_auth_token(events: list) -> None:
    unsigned = Settings(_env_file=None, public_base_url=BASE_URL)
    client = TestClient(create_app(unsigned, llm=FakeLLM()))
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/relay", headers={"X-Twilio-Signature": "x"}):
            pass


def _interrupt(heard: str, after_ms: int) -> str:
    return json.dumps(
        {
            "type": "interrupt",
            "utteranceUntilInterrupt": heard,
            "durationUntilInterruptMs": after_ms,
        }
    )


def test_cut_off_greeting_is_trimmed_to_what_was_heard(settings: Settings, events: list) -> None:
    # The 2026-12-21 call: caller said "Yes." over the greeting after hearing "FirstDrop."
    llm = FakeLLM(["Which driver and stop? "])
    with _connect(settings, llm) as ws:
        ws.send_text(_setup())
        ws.send_text(_interrupt("FirstDrop.", 673))
        ws.send_text(_prompt("Yes."))
        _read_reply(ws)
    assert history_text(llm.calls[0]) == [
        ("user", CALL_CONNECTED),
        ("model", "FirstDrop."),
        ("user", "Yes."),
    ]
