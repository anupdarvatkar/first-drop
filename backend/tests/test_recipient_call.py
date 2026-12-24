"""Phase 3: outbound recipient call (TwilioRecipientChannel), its webhooks and relay leg.
Twilio's REST API is replaced by FakeTelephony; nothing leaves the process."""

import asyncio
import json
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Callable
from typing import Any

import aiosqlite
import pytest
from conftest import ACCOUNT_SID, AUTH_TOKEN, BASE_URL, SEED_DAY, FakeLLM, history_text
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from twilio.request_validator import RequestValidator

from app import db
from app.agents.base import CALL_CONNECTED
from app.config import Settings
from app.main import create_app
from app.orchestrator.case_manager import CaseManager, Timeouts
from app.orchestrator.events import CaseState
from app.telephony.calls import Answer, TwilioRecipientChannel, recipient_number

DEMO = "+15550009999"
FAST = Timeouts(ring_s=0.2, recipient_leg_max_s=0.3, courier_wait_update_s=5, max_courier_wait_s=2)


class FakeTelephony:
    def __init__(
        self, fail_create: bool = False, fail_end: set[str] | None = None, fail_sms: bool = False
    ) -> None:
        self.fail_create = fail_create
        self.fail_end = fail_end or set()
        self.fail_sms = fail_sms
        self.created: list[dict[str, str]] = []
        self.ended: list[tuple[str, str]] = []
        self.sms: list[tuple[str, str]] = []

    async def create_call(self, to: str, url: str, status_callback: str) -> str:
        await asyncio.sleep(0)
        if self.fail_create:
            raise RuntimeError("twilio refused the call")
        self.created.append({"to": to, "url": url, "status_callback": status_callback})
        return f"CA{len(self.created)}"

    async def end_call(self, call_sid: str, status: str) -> None:
        self.ended.append((call_sid, status))
        if status in self.fail_end:
            raise RuntimeError(f"cannot set {status}")

    async def send_sms(self, to: str, body: str) -> str:
        await asyncio.sleep(0)
        if self.fail_sms:
            raise RuntimeError("twilio refused the message")
        self.sms.append((to, body))
        return "queued"


async def until(check: Callable[[], object]) -> None:
    """Poll for up to 2 s (the fakes finish within a few event-loop turns)."""
    for _ in range(200):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met in time")


def call_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "twilio_phone_number": "+15550001234",
            "demo_recipient_phone": DEMO,
            "allowed_outbound_numbers": f"+15550000000, {DEMO}",
        }
    )


# ---------------------------------------------------------------- channel (no HTTP)


@pytest.fixture
async def rig(
    conn: aiosqlite.Connection, settings: Settings
) -> AsyncIterator[tuple[CaseManager, TwilioRecipientChannel, FakeTelephony]]:
    s = call_settings(settings)
    phone = FakeTelephony()
    channel = TwilioRecipientChannel(s, phone)
    manager = CaseManager(conn, s, channel, FAST, today=SEED_DAY)
    yield manager, channel, phone
    await manager.close()


async def dial(manager: CaseManager, phone: FakeTelephony, stop: int = 14) -> str:
    case_id = await manager.open_case("7", stop)
    await manager.contact_recipient(case_id)
    await until(lambda: phone.created)
    return case_id


async def leg_done(manager: CaseManager, case_id: str) -> None:
    task = manager.live(case_id).channel_task
    assert task is not None
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)


async def test_places_call_to_allowed_number_with_case_urls(rig: Any) -> None:
    manager, channel, phone = rig
    case_id = await dial(manager, phone)
    [created] = phone.created
    assert created["to"] == DEMO
    assert created["url"] == f"{BASE_URL}/twiml/recipient?case_id={case_id}"
    assert created["status_callback"] == f"{BASE_URL}/twilio/call-status?case_id={case_id}"
    assert channel.legs[case_id].call_sid == "CA1"
    assert manager.state(case_id) == CaseState.RECIPIENT_DIALING


async def test_s1_human_answers_chooses_then_hangs_up(rig: Any) -> None:
    manager, channel, phone = rig
    case_id = await dial(manager, phone)
    await channel.on_status(case_id, "CA1", "in-progress", manager)
    assert await channel.on_answer(case_id, "CA1", "human", manager) == Answer.CONNECT
    assert manager.state(case_id) == CaseState.RECIPIENT_CONNECTED
    ok, _ = await manager.select_option(
        case_id, "NEIGHBOUR", {"neighbour_house_number": 12, "neighbour_name": "Sam"}
    )
    assert ok
    await channel.on_status(case_id, "CA1", "completed", manager)
    await leg_done(manager, case_id)
    assert manager.state(case_id) == CaseState.OUTCOME_DECIDED
    assert manager.live(case_id).record.decided_by == "recipient"
    assert phone.ended == []  # the call ended by itself: nothing to hang up
    assert channel.legs == {}


async def test_unknown_answer_counts_as_a_person(rig: Any) -> None:
    manager, channel, phone = rig
    case_id = await dial(manager, phone)
    assert await channel.on_answer(case_id, "CA1", "unknown", manager) == Answer.CONNECT
    assert manager.state(case_id) == CaseState.RECIPIENT_CONNECTED


@pytest.mark.parametrize("status", ["busy", "no-answer", "failed", "canceled"])
async def test_s3_unreachable_status_applies_policy_default(rig: Any, status: str) -> None:
    manager, channel, phone = rig
    case_id = await dial(manager, phone, stop=16)
    await channel.on_status(case_id, "CA1", "ringing", manager)
    await channel.on_status(case_id, "CA1", status, manager)
    await leg_done(manager, case_id)
    record = manager.live(case_id).record
    assert record.state == CaseState.OUTCOME_DECIDED and record.decided_by == "default"
    events = await db.list_case_events(manager.conn, case_id)
    assert {"from": "RECIPIENT_DIALING", "to": "NO_ANSWER", "reason": status} in [
        e["data"] for e in events
    ]
    assert phone.ended == []


async def test_answering_machine_gets_voicemail_and_default(rig: Any) -> None:
    manager, channel, phone = rig
    case_id = await dial(manager, phone, stop=16)
    assert await channel.on_answer(case_id, "CA1", "machine_end_beep", manager) == Answer.VOICEMAIL
    assert manager.live(case_id).record.decided_by == "default"
    await channel.on_status(case_id, "CA1", "completed", manager)  # after the voicemail
    await leg_done(manager, case_id)
    assert phone.ended == []


async def test_number_not_in_allowlist_is_never_dialled(
    conn: aiosqlite.Connection, settings: Settings
) -> None:
    s = call_settings(settings).model_copy(update={"allowed_outbound_numbers": "+15550000000"})
    phone = FakeTelephony()
    manager = CaseManager(conn, s, TwilioRecipientChannel(s, phone), FAST, today=SEED_DAY)
    try:
        case_id = await manager.open_case("7", 14)
        await manager.contact_recipient(case_id)
        await leg_done(manager, case_id)
        assert phone.created == []
        assert manager.live(case_id).record.decided_by == "default"
    finally:
        await manager.close()


def test_recipient_number_prefers_database_and_needs_allowlist(settings: Settings) -> None:
    s = call_settings(settings)
    assert recipient_number(None, s) == DEMO
    assert recipient_number("+15550000000", s) == "+15550000000"
    assert recipient_number("+15557777777", s) is None  # in the database, not allowed
    assert recipient_number(None, s.model_copy(update={"demo_recipient_phone": ""})) is None


async def test_failed_call_creation_is_no_answer(
    conn: aiosqlite.Connection, settings: Settings
) -> None:
    s = call_settings(settings)
    phone = FakeTelephony(fail_create=True)
    manager = CaseManager(conn, s, TwilioRecipientChannel(s, phone), FAST, today=SEED_DAY)
    try:
        case_id = await manager.open_case("7", 14)
        await manager.contact_recipient(case_id)
        await leg_done(manager, case_id)
        assert manager.live(case_id).record.decided_by == "default"
    finally:
        await manager.close()


async def test_ring_timeout_cancels_ringing_call(rig: Any) -> None:
    manager, channel, phone = rig
    case_id = await dial(manager, phone)
    await channel.on_status(case_id, "CA1", "ringing", manager)
    await leg_done(manager, case_id)  # FAST.ring_s
    assert phone.ended == [("CA1", "canceled")]
    assert manager.live(case_id).record.decided_by == "default"
    assert channel.legs == {}


async def test_pick_up_stops_ring_timeout_during_machine_detection(rig: Any) -> None:
    manager, channel, phone = rig
    case_id = await dial(manager, phone)
    await channel.on_status(case_id, "CA1", "in-progress", manager)
    await asyncio.sleep(FAST.ring_s + 0.1)
    assert manager.state(case_id) == CaseState.RECIPIENT_DIALING  # not timed out
    assert await channel.on_answer(case_id, "CA1", "human", manager) == Answer.CONNECT


async def test_leg_timeout_hangs_up_answered_call(rig: Any) -> None:
    manager, channel, phone = rig
    case_id = await dial(manager, phone)
    await channel.on_answer(case_id, "CA1", "human", manager)
    await leg_done(manager, case_id)  # FAST.recipient_leg_max_s
    assert phone.ended == [("CA1", "completed")]
    assert manager.live(case_id).record.decided_by == "default"


async def test_hang_up_falls_back_to_the_other_status(
    conn: aiosqlite.Connection, settings: Settings
) -> None:
    s = call_settings(settings)
    phone = FakeTelephony(fail_end={"canceled"})
    manager = CaseManager(conn, s, TwilioRecipientChannel(s, phone), FAST, today=SEED_DAY)
    try:
        case_id = await dial(manager, phone)
        await leg_done(manager, case_id)
        assert phone.ended == [("CA1", "canceled"), ("CA1", "completed")]
    finally:
        await manager.close()


async def test_courier_gone_while_dialling_cancels_the_call(rig: Any) -> None:
    manager, channel, phone = rig
    case_id = await dial(manager, phone)
    await manager.courier_gone(case_id)
    assert phone.ended == [("CA1", "canceled")]
    assert manager.state(case_id) == CaseState.CLOSED


async def test_callbacks_for_other_calls_are_ignored(rig: Any) -> None:
    manager, channel, phone = rig
    case_id = await dial(manager, phone)
    await channel.on_status(case_id, "CA-old", "no-answer", manager)
    assert await channel.on_answer(case_id, "CA-old", "human", manager) == Answer.HANGUP
    assert await channel.on_answer("C-unknown", "CA1", "human", manager) == Answer.HANGUP
    await channel.on_status("C-unknown", "CA1", "completed", manager)
    assert manager.state(case_id) == CaseState.RECIPIENT_DIALING


# ---------------------------------------------------------------- webhooks + relay leg


def _signed(path: str, query: str, params: dict[str, str]) -> dict[str, str]:
    url = f"{BASE_URL}{path}?{query}"
    return {"X-Twilio-Signature": RequestValidator(AUTH_TOKEN).compute_signature(url, params)}


@pytest.fixture
def app_rig(settings: Settings) -> Any:
    """Running app (lifespan entered) with a fake Twilio, and helpers to drive it."""
    phone = FakeTelephony()
    llm = FakeLLM(["Would you like a neighbour, or redelivery? "])
    with TestClient(create_app(call_settings(settings), llm=llm, telephony=phone)) as client:
        manager: CaseManager = client.app.state.manager  # type: ignore[attr-defined]

        def dialling(stop: int = 14) -> str:
            async def go() -> str:
                case_id = await manager.open_case("7", stop)
                await manager.contact_recipient(case_id)
                await until(lambda: phone.created)
                return case_id

            return client.portal.call(go)  # type: ignore[union-attr]

        def post(path: str, case_id: str, params: dict[str, str], signed: bool = True) -> Any:
            query = f"case_id={case_id}"
            headers = _signed(path, query, params) if signed else {}
            return client.post(f"{path}?{query}", data=params, headers=headers)

        yield client, manager, phone, llm, dialling, post


def test_recipient_twiml_connects_a_person(app_rig: Any) -> None:
    client, manager, _, _, dialling, post = app_rig
    case_id = dialling()
    response = post("/twiml/recipient", case_id, {"CallSid": "CA1", "AnsweredBy": "human"})
    assert response.status_code == 200
    connect = ET.fromstring(response.text).find("Connect")
    assert connect is not None and connect.get("action") == f"{BASE_URL}/twiml/relay-ended"
    relay = connect.find("ConversationRelay")
    assert relay is not None
    assert relay.get("url") == "wss://example.ngrok-free.app/ws/relay"
    greeting = relay.get("welcomeGreeting") or ""
    assert greeting.startswith("Hi, this is FirstDrop calling about your parcel from")
    assert relay.get("ttsProvider") == "ElevenLabs"
    params = {p.get("name"): p.get("value") for p in relay.findall("Parameter")}
    assert params == {"role": "recipient", "case_id": case_id}
    assert manager.state(case_id) == CaseState.RECIPIENT_CONNECTED


def test_recipient_twiml_voicemail_for_machine(app_rig: Any) -> None:
    client, manager, _, _, dialling, post = app_rig
    case_id = dialling(16)
    response = post("/twiml/recipient", case_id, {"CallSid": "CA1", "AnsweredBy": "machine_start"})
    root = ET.fromstring(response.text)
    say = root.find("Say")
    assert say is not None and "FirstDrop" in (say.text or "")
    assert "Bloom" not in (say.text or "")  # nothing about the parcel on a voicemail
    assert root.find("Hangup") is not None and root.find("Connect") is None
    assert manager.live(case_id).record.decided_by == "default"


def test_recipient_twiml_for_unknown_case_hangs_up(app_rig: Any) -> None:
    _, _, _, _, _, post = app_rig
    response = post("/twiml/recipient", "C-nope", {"CallSid": "CA9", "AnsweredBy": "human"})
    root = ET.fromstring(response.text)
    assert root.find("Hangup") is not None and root.find("Connect") is None


@pytest.mark.parametrize("path", ["/twiml/recipient", "/twilio/call-status"])
def test_recipient_webhooks_need_a_valid_signature(app_rig: Any, path: str) -> None:
    _, manager, _, _, dialling, post = app_rig
    case_id = dialling()
    response = post(path, case_id, {"CallSid": "CA1", "CallStatus": "no-answer"}, signed=False)
    assert response.status_code == 403
    assert manager.state(case_id) == CaseState.RECIPIENT_DIALING


def test_call_status_no_answer_applies_default(app_rig: Any) -> None:
    _, manager, _, _, dialling, post = app_rig
    case_id = dialling(16)
    response = post("/twilio/call-status", case_id, {"CallSid": "CA1", "CallStatus": "no-answer"})
    assert response.status_code == 204
    assert manager.live(case_id).record.decided_by == "default"


def _ws_headers(settings: Settings) -> dict[str, str]:
    signature = RequestValidator(AUTH_TOKEN).compute_signature(settings.ws_relay_url, {})
    return {"X-Twilio-Signature": signature}


def _setup(case_id: str) -> str:
    return json.dumps(
        {
            "type": "setup",
            "sessionId": "VX2",
            "callSid": "CA1",
            "accountSid": ACCOUNT_SID,
            "direction": "outbound-api",
            "customParameters": {"role": "recipient", "case_id": case_id},
        }
    )


def test_recipient_leg_runs_recipient_agent_and_records_transcript(app_rig: Any) -> None:
    client, manager, _, llm, dialling, post = app_rig
    case_id = dialling()
    post("/twiml/recipient", case_id, {"CallSid": "CA1", "AnsweredBy": "human"})
    settings = client.app.state.settings
    with client.websocket_connect("/ws/relay", headers=_ws_headers(settings)) as ws:
        ws.send_text(_setup(case_id))
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "Yes, hi.", "last": True}))
        while not json.loads(ws.receive_text()).get("last"):
            pass
    history = history_text(llm.calls[0])
    assert history[0] == ("user", CALL_CONNECTED)
    assert history[1][1].startswith("Hi, this is FirstDrop calling about your parcel")
    assert history[2] == ("user", "Yes, hi.")
    assert "Current case state" in llm.systems[0] and '"shop"' in llm.systems[0]

    async def transcript() -> list[dict[str, Any]]:
        turns: list[dict[str, Any]] = []
        for _ in range(100):
            turns = await db.list_transcript(manager.conn, case_id)
            if len(turns) >= 2:
                return turns
            await asyncio.sleep(0.01)
        return turns

    turns = client.portal.call(transcript)
    assert [(t["leg"], t["speaker"], t["text"]) for t in turns] == [
        ("recipient", "caller", "Yes, hi."),
        ("recipient", "agent", "Would you like a neighbour, or redelivery? "),
    ]


def test_recipient_leg_for_unknown_case_is_closed(app_rig: Any) -> None:
    client, _, _, llm, _, _ = app_rig
    settings = client.app.state.settings
    with client.websocket_connect("/ws/relay", headers=_ws_headers(settings)) as ws:
        ws.send_text(_setup("C-nope"))
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
    assert closed.value.code == 1008
    assert llm.calls == []
