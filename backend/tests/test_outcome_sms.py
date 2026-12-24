"""Phase 3 steps 6-7: outcome SMS when a case closes, and the courier leaving (SPEC 5.4, 6)."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import aiosqlite
import pytest
from conftest import SEED_DAY
from test_live_bridge import NEIGHBOUR, S1_CALL, _live, _prompt, _reply, _setup
from test_recipient_call import DEMO, FakeTelephony, call_settings, until

from app import db
from app.config import Settings
from app.orchestrator.case_manager import CaseManager, Timeouts
from app.orchestrator.events import CaseState
from app.orchestrator.wording import courier_gone_line, outcome_summary, slot_text, sms_body
from app.policy.models import RedeliverySlot, Selection
from app.telephony.calls import TwilioRecipientChannel
from app.telephony.sms import OutcomeSms

FAST = Timeouts(ring_s=5, recipient_leg_max_s=5, courier_wait_update_s=5, max_courier_wait_s=10)


# ---------------------------------------------------------------- wording


def test_slot_text_reads_naturally() -> None:
    slot = RedeliverySlot(id="X", date="2027-01-05", start="09:00", end="13:00")
    assert slot_text(slot) == "Tuesday 5 January between 09:00 and 13:00"


# ---------------------------------------------------------------- manager + SMS


class Rig:
    def __init__(self, manager: CaseManager, channel: TwilioRecipientChannel, phone: FakeTelephony):
        self.m = manager
        self.channel = channel
        self.phone = phone

    async def dial_and_answer(self, stop: int = 14) -> str:
        case_id = await self.m.open_case("7", stop)
        await self.m.contact_recipient(case_id)
        await until(lambda: self.phone.created)
        await self.channel.on_answer(case_id, "CA1", "human", self.m)
        return case_id

    async def sms_rows(self, case_id: str) -> list[dict[str, Any]]:
        for _ in range(100):
            rows = await db.list_sms(self.m.conn, case_id)
            if rows:
                return rows
            await asyncio.sleep(0.01)
        return []


async def _rig(conn: aiosqlite.Connection, settings: Settings, phone: FakeTelephony) -> Rig:
    s = call_settings(settings)
    channel = TwilioRecipientChannel(s, phone)
    m = CaseManager(conn, s, channel, FAST, today=SEED_DAY, sms=OutcomeSms(s, phone))
    return Rig(m, channel, phone)


@pytest.fixture
async def rig(conn: aiosqlite.Connection, settings: Settings) -> AsyncIterator[Rig]:
    r = await _rig(conn, settings, FakeTelephony())
    yield r
    await r.m.close()


async def test_s1_sms_sent_when_courier_confirms(rig: Rig) -> None:
    case_id = await rig.dial_and_answer()
    ok, _ = await rig.m.select_option(case_id, "NEIGHBOUR", NEIGHBOUR)
    assert ok
    await asyncio.sleep(0.05)
    assert rig.phone.sms == []  # not until the courier has done it
    await rig.m.confirm_courier_done(case_id)
    [row] = await rig.sms_rows(case_id)
    assert row == {
        "to_number": DEMO,
        "body": "FirstDrop: Your parcel from Bloom & Co was left with Sam at number 12.",
        "status": "queued",
    }
    assert rig.phone.sms == [(DEMO, row["body"])]


async def test_s4_preauthorised_safe_place_sms(rig: Rig) -> None:
    case_id = await rig.m.open_case("7", 17)
    await rig.m.confirm_courier_done(case_id)
    [row] = await rig.sms_rows(case_id)
    assert row["body"].startswith("FirstDrop: Your parcel from ")
    assert row["body"].endswith(" was left behind the blue garden gate.")


async def test_s3_no_answer_sms_says_we_couldnt_reach_you(rig: Rig) -> None:
    case_id = await rig.m.open_case("7", 16)
    await rig.m.contact_recipient(case_id)
    await until(lambda: rig.phone.created)
    await rig.channel.on_status(case_id, "CA1", "no-answer", rig.m)
    await rig.m.confirm_courier_done(case_id)
    [row] = await rig.sms_rows(case_id)
    live = rig.m.live(case_id)
    assert live.record.outcome is not None
    summary = outcome_summary(live.policy, live.record.outcome)
    assert row["body"] == f"FirstDrop: We couldn't reach you, so {summary}."


async def test_sms_failure_is_logged_not_raised(
    conn: aiosqlite.Connection, settings: Settings
) -> None:
    rig = await _rig(conn, settings, FakeTelephony(fail_sms=True))
    try:
        case_id = await rig.m.open_case("7", 17)
        await rig.m.confirm_courier_done(case_id)
        [row] = await rig.sms_rows(case_id)
        assert row["status"] == "failed"
        assert rig.m.state(case_id) == CaseState.CLOSED
    finally:
        await rig.m.close()


async def test_no_sms_without_an_allowed_number(
    conn: aiosqlite.Connection, settings: Settings
) -> None:
    s = call_settings(settings).model_copy(update={"allowed_outbound_numbers": ""})
    phone = FakeTelephony()
    m = CaseManager(conn, s, None, FAST, today=SEED_DAY, sms=OutcomeSms(s, phone))
    try:
        case_id = await m.open_case("7", 17)
        await m.confirm_courier_done(case_id)
        await asyncio.sleep(0.05)
        assert phone.sms == [] and await db.list_sms(conn, case_id) == []
    finally:
        await m.close()


# ---------------------------------------------------------------- courier gone


async def test_courier_gone_while_dialling_gets_default_and_sms(rig: Rig) -> None:
    case_id = await rig.m.open_case("7", 14)
    await rig.m.contact_recipient(case_id)
    await until(lambda: rig.phone.created)
    await rig.m.courier_gone(case_id)
    live = rig.m.live(case_id)
    assert live.record.state == CaseState.CLOSED
    assert live.record.decided_by == "courier_gone"
    assert live.record.outcome == live.decision.default_on_no_answer
    assert rig.phone.ended == [("CA1", "canceled")]
    [row] = await rig.sms_rows(case_id)
    assert row["body"].startswith("FirstDrop: Your courier couldn't wait, so your parcel")
    assert rig.m.recipient_events(case_id).empty()  # nobody on the line to tell


async def test_courier_gone_with_recipient_on_line_tells_them_then_hangs_up(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.orchestrator.case_manager.COURIER_GONE_LEG_GRACE_S", 0.1)
    case_id = await rig.dial_and_answer()
    await rig.m.courier_gone(case_id)
    live = rig.m.live(case_id)
    assert live.record.state == CaseState.CLOSED
    assert live.record.decided_by == "courier_gone"
    event = rig.m.recipient_events(case_id).get_nowait()
    assert event.type == "courier_gone" and not event.is_template
    assert event.text == courier_gone_line(live.policy, live.decision.default_on_no_answer)
    assert event.text.startswith("I'm sorry, your courier has had to move on, so your parcel")
    assert rig.phone.ended == []  # not hung up straight away: they hear the news first
    await until(lambda: rig.phone.ended)
    assert rig.phone.ended == [("CA1", "completed")]
    ok, _ = await rig.m.select_option(case_id, "NEIGHBOUR", NEIGHBOUR)
    assert not ok  # too late to choose


async def test_courier_gone_before_hearing_neighbour_choice_falls_back(rig: Rig) -> None:
    """The recipient chose a neighbour but the courier left before hearing it: nobody will
    hand the parcel over, so the default applies and the SMS says so."""
    case_id = await rig.dial_and_answer()
    await rig.m.select_option(case_id, "NEIGHBOUR", NEIGHBOUR)
    await rig.m.courier_gone(case_id)
    live = rig.m.live(case_id)
    assert live.record.decided_by == "courier_gone"
    assert live.record.outcome == live.decision.default_on_no_answer
    [row] = await rig.sms_rows(case_id)
    assert "Sam" not in row["body"]


async def test_courier_gone_keeps_a_choice_that_needs_no_courier(rig: Rig) -> None:
    case_id = await rig.dial_and_answer(stop=15)
    slot = rig.m.decision(case_id).default_on_no_answer.params.get("slot_id")
    slot = slot or rig.m.live(case_id).policy.context.redelivery_slots[0].id
    ok, _ = await rig.m.select_option(case_id, "REDELIVERY", {"slot_id": slot})
    assert ok
    await rig.m.courier_gone(case_id)
    live = rig.m.live(case_id)
    assert live.record.decided_by == "recipient"
    assert live.record.outcome == Selection(code="REDELIVERY", params={"slot_id": slot})
    [row] = await rig.sms_rows(case_id)
    assert row["body"] == sms_body(live.policy, live.record.outcome, "recipient")
    assert "will be redelivered on" in row["body"]


# ---------------------------------------------------------------- live, both legs


def test_courier_hangs_up_recipient_hears_why_then_call_ends(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.relay.session.END_GRACE_MAX_S", 0.0)
    with _live(
        settings,
        S1_CALL,
        ["Calling them now."],
        ["Sorry, the courier had to go, so your parcel will be redelivered. Bye."],
    ) as live:
        with live.ws() as courier:
            courier.send_text(_setup())
            courier.send_text(_prompt("Driver 7, stop 14."))
            _reply(courier)
            case_id = live.case_id()
            live.answered_by_person()
            with live.ws() as ws:
                ws.send_text(_setup("recipient", case_id))
                courier.close()  # the courier hangs up while the recipient is on the line
                said = _reply(ws)
                end = json.loads(ws.receive_text())
        assert said.startswith("Sorry, the courier had to go")
        assert end["type"] == "end"
        assert json.loads(end["handoffData"])["reason"] == "case closed"
        note = live.llm.calls[2][-1].parts[0].text
        assert note.startswith("[EVENT] courier_gone")
        assert "I'm sorry, your courier has had to move on" in note
        rows = live.run(_sms_rows, live.manager, case_id)
        assert rows and rows[0]["body"].startswith("FirstDrop: Your courier couldn't wait")
        assert live.phone.sms and live.phone.sms[0][0] == DEMO


async def _sms_rows(manager: CaseManager, case_id: str) -> list[dict[str, Any]]:
    for _ in range(100):
        rows = await db.list_sms(manager.conn, case_id)
        if rows:
            return rows
        await asyncio.sleep(0.01)
    return []


def test_courier_gone_template_if_model_fails(settings: Settings) -> None:
    """The recipient leg's model fails: they still hear the template line."""
    with _live(settings, S1_CALL, ["Calling them now."]) as live:
        live.llm.replies.append([])  # recipient: model says nothing -> template
        with live.ws() as courier:
            courier.send_text(_setup())
            courier.send_text(_prompt("Driver 7, stop 14."))
            _reply(courier)
            case_id = live.case_id()
            live.answered_by_person()
            with live.ws() as ws:
                ws.send_text(_setup("recipient", case_id))
                courier.close()
                said = _reply(ws)
        assert said.startswith("I'm sorry, your courier has had to move on, so your parcel")
