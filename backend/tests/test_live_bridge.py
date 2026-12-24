"""Phase 3 steps 4-5: courier event delivery, keypad stop entry, courier hang-up, and the
recipient leg ending with Conversation Relay `end`. Runs the real app with a fake LLM and a
fake Twilio; nothing leaves the process."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from conftest import ACCOUNT_SID, AUTH_TOKEN, BASE_URL, HANG, FakeLLM, call, history_text
from fastapi.testclient import TestClient
from test_recipient_call import FakeTelephony, call_settings, until
from twilio.request_validator import RequestValidator

from app.agents.base import CALL_CONNECTED, COURIER_GREETING, Agent
from app.agents.courier import speak_event
from app.config import Settings
from app.llm.gemini import UnavailableLLM
from app.main import create_app
from app.orchestrator.case_manager import CaseManager
from app.orchestrator.events import CaseState, CourierEvent
from app.relay.session import end_grace_s

S1_CALL = [call("identify_stop", driver_id="7", stop_number=14)]
NEIGHBOUR = {"neighbour_house_number": 12, "neighbour_name": "Sam"}


# ---------------------------------------------------------------- speak_event (unit)


async def _say(agent: Agent, event: CourierEvent, first_token_s: float = 1.5) -> str:
    return "".join([p async for p in speak_event(agent, event, first_token_s)])


async def test_template_event_is_spoken_without_llm_and_kept_in_history() -> None:
    llm = FakeLLM()
    agent = Agent(llm, "sys", greeting=COURIER_GREETING)
    said = await _say(agent, CourierEvent(type="progress", text="Still ringing them."))
    assert said == "Still ringing them."
    assert llm.calls == []
    assert history_text(agent.history)[-1] == (
        "model",
        "FirstDrop. Which driver and stop? Still ringing them.",
    )


OUTCOME = CourierEvent(
    type="outcome",
    text="Leave it with Sam at number 12, and take a photo.",
    data={"outcome": "NEIGHBOUR"},
)


async def test_outcome_is_phrased_by_the_model() -> None:
    llm = FakeLLM(["Sam at twelve has it, ", "take a photo."])
    agent = Agent(llm, "sys")
    assert await _say(agent, OUTCOME) == "Sam at twelve has it, take a photo."
    note = history_text(llm.calls[0])[-1][1]
    assert note.startswith("[EVENT] outcome outcome=NEIGHBOUR")
    assert "Leave it with Sam at number 12" in note


async def test_slow_model_falls_back_to_the_template_instruction() -> None:
    llm = FakeLLM([HANG])
    agent = Agent(llm, "sys")
    assert await _say(agent, OUTCOME, first_token_s=0.05) == OUTCOME.text
    assert history_text(agent.history)[-1] == ("model", OUTCOME.text)


async def test_failed_model_falls_back_to_the_template_instruction() -> None:
    agent = Agent(UnavailableLLM(), "sys")
    assert await _say(agent, OUTCOME) == OUTCOME.text


def test_end_grace_grows_with_the_last_line_and_is_capped() -> None:
    assert end_grace_s("") == 0.5
    assert end_grace_s("x" * 30) == pytest.approx(2.5)
    assert end_grace_s("x" * 1000) == pytest.approx(6.5)


# ---------------------------------------------------------------- live app


def _ws_headers(settings: Settings) -> dict[str, str]:
    signature = RequestValidator(AUTH_TOKEN).compute_signature(settings.ws_relay_url, {})
    return {"X-Twilio-Signature": signature}


def _setup(role: str = "courier", case_id: str | None = None) -> str:
    params = {"role": role} | ({"case_id": case_id} if case_id else {})
    return json.dumps(
        {
            "type": "setup",
            "sessionId": "VX1",
            "callSid": "CA-courier",
            "accountSid": ACCOUNT_SID,
            "customParameters": params,
        }
    )


def _prompt(text: str) -> str:
    return json.dumps({"type": "prompt", "voicePrompt": text, "last": True})


def _reply(ws: Any) -> str:
    """Read one spoken reply (text tokens up to last=true)."""
    tokens = []
    while True:
        message = json.loads(ws.receive_text())
        assert message["type"] == "text", message
        tokens.append(message["token"])
        if message["last"]:
            return "".join(tokens).strip()


class Live:
    def __init__(self, client: TestClient, llm: FakeLLM, phone: FakeTelephony) -> None:
        self.client = client
        self.llm = llm
        self.phone = phone
        self.manager: CaseManager = client.app.state.manager  # type: ignore[attr-defined]
        self.settings: Settings = client.app.state.settings  # type: ignore[attr-defined]

    def run(self, fn: Any, *args: Any) -> Any:
        return self.client.portal.call(fn, *args)  # type: ignore[union-attr]

    def ws(self) -> Any:
        return self.client.websocket_connect("/ws/relay", headers=_ws_headers(self.settings))

    def case_id(self) -> str:
        [case_id] = list(self.manager._cases)
        return case_id

    def answered_by_person(self) -> None:
        """Twilio fetches /twiml/recipient for the placed call (signed, as Twilio does)."""
        case_id = self.case_id()
        self.run(until, lambda: self.phone.created)
        params = {"CallSid": "CA1", "AnsweredBy": "human"}
        url = f"{BASE_URL}/twiml/recipient?case_id={case_id}"
        signature = RequestValidator(AUTH_TOKEN).compute_signature(url, params)
        response = self.client.post(
            f"/twiml/recipient?case_id={case_id}",
            data=params,
            headers={"X-Twilio-Signature": signature},
        )
        assert response.status_code == 200

    def wait_state(self, state: CaseState) -> None:
        self.run(until, lambda: self.manager.state(self.case_id()) == state)


@contextmanager
def _live(settings: Settings, *replies: list[object], **overrides: Any) -> Iterator[Live]:
    llm = FakeLLM(*replies)
    phone = FakeTelephony()
    s = call_settings(settings).model_copy(update=overrides)
    with TestClient(create_app(s, llm=llm, telephony=phone)) as client:
        yield Live(client, llm, phone)


@pytest.fixture
def s1(settings: Settings) -> Iterator[Live]:
    with _live(
        settings,
        S1_CALL,
        ["Stop 14, Zilverbloemgracht. Calling them now."],
        ["Leave it with Sam at number 12, take a photo."],
    ) as live:
        yield live


def test_s1_courier_hears_pick_up_and_outcome_then_hangs_up(s1: Live) -> None:
    with s1.ws() as ws:
        ws.send_text(_setup())
        ws.send_text(_prompt("Driver seven, stop fourteen, nobody home."))
        assert _reply(ws) == "Checking that stop. Stop 14, Zilverbloemgracht. Calling them now."
        case_id = s1.case_id()
        s1.answered_by_person()
        assert _reply(ws) == "They've picked up."
        ok, _ = s1.run(s1.manager.select_option, case_id, "NEIGHBOUR", NEIGHBOUR)
        assert ok
        assert _reply(ws) == "Leave it with Sam at number 12, take a photo."
    # Hung up after hearing the outcome: courier informed -> CLOSED (not COURIER_GONE).
    s1.wait_state(CaseState.CLOSED)
    states = [e["data"]["to"] for e in s1.run(_case_events, s1.manager, case_id)]
    assert "COURIER_GONE" not in states
    event_note = history_text(s1.llm.calls[2])[-1][1]
    assert event_note.startswith("[EVENT] outcome outcome=NEIGHBOUR decided_by=recipient")
    # The template line is in the courier agent's history before the outcome.
    assert ("model", "Stop 14, Zilverbloemgracht. Calling them now. They've picked up.") in (
        history_text(s1.llm.calls[2])
    )


async def _case_events(manager: CaseManager, case_id: str) -> list[dict[str, Any]]:
    from app import db

    return [e for e in await db.list_case_events(manager.conn, case_id) if e["type"] == "state"]


def test_progress_lines_while_ringing(settings: Settings) -> None:
    with _live(
        settings,
        S1_CALL,
        ["Calling them now."],
        courier_wait_update_s=0.2,
    ) as live:
        with live.ws() as ws:
            ws.send_text(_setup())
            ws.send_text(_prompt("Driver 7, stop 14."))
            _reply(ws)
            assert _reply(ws) == "Still ringing them."
            assert _reply(ws) == "Still ringing them."


def test_event_waits_for_reply_in_progress(settings: Settings) -> None:
    with _live(
        settings,
        S1_CALL,
        ["Calling them now."],
        ["Still trying, ", 0.3, "hang on."],
        ["Leave it with Sam at 12."],
    ) as live:
        with live.ws() as ws:
            ws.send_text(_setup())
            ws.send_text(_prompt("Driver 7, stop 14."))
            _reply(ws)
            case_id = live.case_id()
            live.answered_by_person()
            assert _reply(ws) == "They've picked up."
            ws.send_text(_prompt("How long?"))
            first = json.loads(ws.receive_text())
            assert first["token"] == "Still trying, "
            # Decided while the courier's reply is still being spoken.
            ok, _ = live.run(live.manager.select_option, case_id, "NEIGHBOUR", NEIGHBOUR)
            assert ok
            assert _reply(ws) == "hang on."  # the reply finishes first
            assert _reply(ws) == "Leave it with Sam at 12."


def test_superseded_template_lines_are_skipped(settings: Settings) -> None:
    with _live(
        settings,
        S1_CALL,
        ["Calling them now."],
        ["One moment, ", 0.3, "please."],
        ["Leave it with Sam at 12."],
    ) as live:
        with live.ws() as ws:
            ws.send_text(_setup())
            ws.send_text(_prompt("Driver 7, stop 14."))
            _reply(ws)
            case_id = live.case_id()
            ws.send_text(_prompt("Any news?"))
            assert json.loads(ws.receive_text())["token"] == "One moment, "
            live.answered_by_person()  # queues "They've picked up."
            live.run(live.manager.select_option, case_id, "NEIGHBOUR", NEIGHBOUR)
            assert _reply(ws) == "please."
            # "They've picked up." was superseded by the outcome: not spoken.
            assert _reply(ws) == "Leave it with Sam at 12."


def test_s3_no_answer_outcome_reaches_courier(settings: Settings) -> None:
    with _live(
        settings,
        [call("identify_stop", driver_id="7", stop_number=16)],
        ["Calling them now."],
        ["They didn't answer. Keep the parcel."],
    ) as live:
        with live.ws() as ws:
            ws.send_text(_setup())
            ws.send_text(_prompt("Driver 7, stop 16."))
            _reply(ws)
            case_id = live.case_id()
            live.run(until, lambda: live.phone.created)
            channel = live.client.app.state.recipient_channel  # type: ignore[attr-defined]
            live.run(channel.on_status, case_id, "CA1", "no-answer", live.manager)
            assert _reply(ws) == "They didn't answer. Keep the parcel."
        note = history_text(live.llm.calls[2])[-1][1]
        assert "decided_by=default" in note and "They didn't answer." in note


def test_keypad_stop_entry(settings: Settings) -> None:
    with _live(settings, ["Which driver?"]) as live:
        with live.ws() as ws:
            ws.send_text(_setup())
            for digit in "9*14#":  # the 9 before "*" is ignored
                ws.send_text(json.dumps({"type": "dtmf", "digit": digit}))
            assert _reply(ws) == "Which driver?"
        assert history_text(live.llm.calls[0])[-1] == ("user", "(typed on keypad) stop 14")


def test_courier_hangs_up_while_dialling(s1: Live) -> None:
    with s1.ws() as ws:
        ws.send_text(_setup())
        ws.send_text(_prompt("Driver 7, stop 14."))
        _reply(ws)
        s1.run(until, lambda: s1.phone.created)
    s1.wait_state(CaseState.CLOSED)
    s1.run(until, lambda: s1.phone.ended)  # hung up just after the case closes
    assert s1.phone.ended == [("CA1", "canceled")]
    states = [e["data"]["to"] for e in s1.run(_case_events, s1.manager, s1.case_id())]
    assert states[-2:] == ["COURIER_GONE", "CLOSED"]


def test_courier_hangs_up_before_any_stop(settings: Settings) -> None:
    with _live(settings, ["Which stop?"]) as live:
        with live.ws() as ws:
            ws.send_text(_setup())
            ws.send_text(_prompt("Hello?"))
            _reply(ws)
        assert live.manager._cases == {}


def test_recipient_leg_ends_after_end_call(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.relay.session.END_GRACE_MAX_S", 0.0)
    with _live(
        settings,
        S1_CALL,
        ["Calling them now."],
        [call("end_call", reason="choice confirmed")],
        ["Thanks, Sam will have it. Bye!"],
    ) as live:
        with live.ws() as courier:
            courier.send_text(_setup())
            courier.send_text(_prompt("Driver 7, stop 14."))
            _reply(courier)
            case_id = live.case_id()
            live.answered_by_person()
            with live.ws() as ws:
                ws.send_text(_setup("recipient", case_id))
                ws.send_text(_prompt("Yes, that's right."))
                assert _reply(ws) == "Thanks, Sam will have it. Bye!"
                ws.send_text(_prompt("Oh, one more thing"))  # after end_call: ignored
                end = json.loads(ws.receive_text())
            assert end["type"] == "end"
            assert json.loads(end["handoffData"]) == {
                "case_id": case_id,
                "reason": "choice confirmed",
            }
            assert len(live.llm.calls) == 4  # nothing ran for the line after end_call
        recipient_history = history_text(live.llm.calls[2])
        assert recipient_history[0] == ("user", CALL_CONNECTED)


def test_recipient_interrupt_mid_sentence(settings: Settings) -> None:
    with _live(
        settings,
        S1_CALL,
        ["Calling them now."],
        ["You can choose a neighbour, ", HANG],
        ["Sure, which number?"],
    ) as live:
        with live.ws() as courier:
            courier.send_text(_setup())
            courier.send_text(_prompt("Driver 7, stop 14."))
            _reply(courier)
            case_id = live.case_id()
            live.answered_by_person()
            with live.ws() as ws:
                ws.send_text(_setup("recipient", case_id))
                ws.send_text(_prompt("Hi."))
                assert json.loads(ws.receive_text())["token"] == "You can choose a neighbour, "
                ws.send_text(
                    json.dumps(
                        {
                            "type": "interrupt",
                            "utteranceUntilInterrupt": "You can choose",
                            "durationUntilInterruptMs": 500,
                        }
                    )
                )
                ws.send_text(_prompt("Neighbour please."))
                assert _reply(ws) == "Sure, which number?"
        history = history_text(live.llm.calls[3])
        assert history[-3:] == [
            ("user", "Hi."),
            ("model", "You can choose"),
            ("user", "Neighbour please."),
        ]
