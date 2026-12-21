"""CaseManager: SPEC 6 state machine, timeouts, courier events, decisions logging."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable

import aiosqlite
import pytest
from conftest import SEED_DAY

from app import db
from app.config import Settings
from app.orchestrator.case_manager import (
    CaseError,
    CaseManager,
    Timeouts,
    case_state_json,
)
from app.orchestrator.events import TRANSITIONS, CaseState, CourierEvent, InvalidTransition

FAST = Timeouts(
    ring_s=0.2, recipient_leg_max_s=0.2, courier_wait_update_s=0.05, max_courier_wait_s=1
)

Script = Callable[[str, CaseManager], Awaitable[None]]


class ScriptedChannel:
    def __init__(self, script: Script) -> None:
        self.script = script
        self.cancelled = False

    async def contact(self, case_id: str, manager: CaseManager) -> None:
        try:
            await self.script(case_id, manager)
        except asyncio.CancelledError:
            self.cancelled = True
            raise


_MANAGERS: list[CaseManager] = []


def manager(conn: aiosqlite.Connection, script: Script | None = None) -> CaseManager:
    channel = ScriptedChannel(script) if script else None
    m = CaseManager(conn, Settings(_env_file=None), channel, FAST, today=SEED_DAY)
    _MANAGERS.append(m)
    return m


@pytest.fixture(autouse=True)
async def close_managers(conn: aiosqlite.Connection) -> AsyncIterator[None]:
    """Stop timers and legs before the database fixture closes the connection (depending
    on `conn` makes this tear down first)."""
    yield
    while _MANAGERS:
        await _MANAGERS.pop().close()


async def settle(m: CaseManager, case_id: str) -> CaseState:
    """Wait for the recipient leg itself to finish (the state passes through NO_ANSWER a
    moment before the outcome is recorded), then return the case state."""
    task = m.live(case_id).channel_task
    if task is not None:
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
    return m.state(case_id)


def drain(m: CaseManager, case_id: str) -> list[CourierEvent]:
    q = m.courier_events(case_id)
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


async def states(conn: aiosqlite.Connection, case_id: str) -> list[str]:
    return [
        e["data"]["to"] for e in await db.list_case_events(conn, case_id) if e["type"] == "state"
    ]


# ---------------------------------------------------------------- opening a case


async def test_unknown_stop_is_an_error(conn: aiosqlite.Connection) -> None:
    with pytest.raises(CaseError):
        await manager(conn).open_case("7", 99)


async def test_s4_preauthorised_safe_place_decides_without_calling(
    conn: aiosqlite.Connection,
) -> None:
    m = manager(conn, script=None)
    case_id = await m.open_case("7", 17)
    assert m.state(case_id) == CaseState.OUTCOME_DECIDED
    assert drain(m, case_id) == []  # no event: identify_stop gives the instruction
    assert m.instruction(case_id) == "Leave it behind the blue garden gate and take a photo."
    with pytest.raises(CaseError):
        await m.contact_recipient(case_id)
    assert await states(conn, case_id) == ["CONTEXT_LOADED", "OUTCOME_DECIDED"]
    record = await db.get_case(conn, case_id)
    assert record is not None and record.decided_by == "policy"


async def test_evaluation_is_logged_with_trace(conn: aiosqlite.Connection) -> None:
    m = manager(conn)
    case_id = await m.open_case("7", 15)
    [decision] = await db.list_decisions(conn, case_id)
    assert decision["kind"] == "evaluate"
    assert [t["rule"] for t in decision["trace"]][:5] == ["R1", "R2", "R3", "R4", "R5"]
    codes = [o["code"] for o in decision["result"]["allowed_options"]]
    assert "SAFE_PLACE" not in codes


# ---------------------------------------------------------------- recipient leg


async def test_s1_neighbour_choice(conn: aiosqlite.Connection) -> None:
    async def recipient(case_id: str, m: CaseManager) -> None:
        await m.recipient_answered(case_id)
        ok, info = await m.select_option(
            case_id, "NEIGHBOUR", {"neighbour_house_number": 12, "neighbour_name": "Sam"}
        )
        assert ok, info

    m = manager(conn, recipient)
    case_id = await m.open_case("7", 14)
    await m.contact_recipient(case_id)
    assert await settle(m, case_id) == CaseState.OUTCOME_DECIDED
    events = drain(m, case_id)
    assert [e.type for e in events] == ["recipient_connected", "outcome"]
    assert events[-1].text == "Leave it with Sam at number 12, and take a photo."
    assert await states(conn, case_id) == [
        "CONTEXT_LOADED",
        "RECIPIENT_DIALING",
        "RECIPIENT_CONNECTED",
        "OUTCOME_DECIDED",
    ]
    await m.confirm_courier_done(case_id)
    assert m.state(case_id) == CaseState.CLOSED


async def test_s2_safe_place_rejected_then_redelivery(conn: aiosqlite.Connection) -> None:
    results: list[tuple[bool, str]] = []

    async def recipient(case_id: str, m: CaseManager) -> None:
        await m.recipient_answered(case_id)
        results.append(await m.select_option(case_id, "SAFE_PLACE", {"location": "at the door"}))
        slot = m.decision(case_id).default_on_no_answer.params["slot_id"]
        results.append(await m.select_option(case_id, "REDELIVERY", {"slot_id": slot}))

    m = manager(conn, recipient)
    case_id = await m.open_case("7", 15)
    await m.contact_recipient(case_id)
    assert await settle(m, case_id) == CaseState.OUTCOME_DECIDED
    assert results[0] == (False, "SAFE_PLACE is not allowed for this parcel")
    assert results[1][0] and "Keep the parcel on the van" in results[1][1]
    validations = [d for d in await db.list_decisions(conn, case_id) if d["kind"] == "validate"]
    assert [v["accepted"] for v in validations] == [False, True]


async def test_s3_no_answer_applies_pickup_point_default(conn: aiosqlite.Connection) -> None:
    async def recipient(case_id: str, m: CaseManager) -> None:
        await m.recipient_unreachable(case_id, "no-answer")

    m = manager(conn, recipient)
    case_id = await m.open_case("7", 16)  # attempt 2
    await m.contact_recipient(case_id)
    assert await settle(m, case_id) == CaseState.OUTCOME_DECIDED
    [outcome] = [e for e in drain(m, case_id) if e.type == "outcome"]
    assert outcome.text.startswith("They didn't answer. Keep the parcel. It goes to pickup point")
    assert outcome.data["decided_by"] == "default" and outcome.data["outcome"] == "PICKUP_POINT"
    assert await states(conn, case_id) == [
        "CONTEXT_LOADED",
        "RECIPIENT_DIALING",
        "NO_ANSWER",
        "OUTCOME_DECIDED",
    ]


async def test_ring_timeout_cancels_the_leg(conn: aiosqlite.Connection) -> None:
    async def never_answers(case_id: str, m: CaseManager) -> None:
        await asyncio.sleep(60)

    m = manager(conn, never_answers)
    case_id = await m.open_case("7", 14)
    await m.contact_recipient(case_id)
    assert await settle(m, case_id) == CaseState.OUTCOME_DECIDED
    events = await db.list_case_events(conn, case_id)
    assert any(e["data"].get("reason") == "ring timeout" for e in events)
    assert m.channel.cancelled  # type: ignore[union-attr]


async def test_recipient_leg_timeout_without_choice(conn: aiosqlite.Connection) -> None:
    async def dithers(case_id: str, m: CaseManager) -> None:
        await m.recipient_answered(case_id)
        await asyncio.sleep(60)

    m = manager(conn, dithers)
    case_id = await m.open_case("7", 14)
    await m.contact_recipient(case_id)
    assert await settle(m, case_id) == CaseState.OUTCOME_DECIDED
    reasons = [e["data"].get("reason") for e in await db.list_case_events(conn, case_id)]
    assert "recipient leg timeout" in reasons


async def test_hangup_without_choice_is_no_answer(conn: aiosqlite.Connection) -> None:
    async def hangs_up(case_id: str, m: CaseManager) -> None:
        await m.recipient_answered(case_id)

    m = manager(conn, hangs_up)
    case_id = await m.open_case("7", 14)
    await m.contact_recipient(case_id)
    assert await settle(m, case_id) == CaseState.OUTCOME_DECIDED
    record = await db.get_case(conn, case_id)
    assert record is not None and record.decided_by == "default"
    assert record.outcome is not None and record.outcome.code == "REDELIVERY"  # attempt 1


async def test_failing_leg_is_no_answer_not_a_crash(conn: aiosqlite.Connection) -> None:
    async def broken(case_id: str, m: CaseManager) -> None:
        raise RuntimeError("twilio down")

    m = manager(conn, broken)
    case_id = await m.open_case("7", 14)
    await m.contact_recipient(case_id)
    assert await settle(m, case_id) == CaseState.OUTCOME_DECIDED


async def test_courier_gets_progress_lines_while_waiting(conn: aiosqlite.Connection) -> None:
    async def slow(case_id: str, m: CaseManager) -> None:
        await asyncio.sleep(0.12)
        await m.recipient_answered(case_id)
        await asyncio.sleep(0.12)
        await m.select_option(case_id, "REDELIVERY", {"slot_id": "SLOT-20270105-AM"})

    m = manager(conn, slow)
    case_id = await m.open_case("7", 14)
    await m.contact_recipient(case_id)
    await settle(m, case_id)
    texts = [e.text for e in drain(m, case_id)]
    assert "Still ringing them." in texts
    assert "They're on the line, one moment." in texts
    assert texts[-1].startswith("Keep the parcel on the van. Redelivery is 2027-01-05")


async def test_selection_outside_connected_state_is_refused(conn: aiosqlite.Connection) -> None:
    m = manager(conn)
    case_id = await m.open_case("7", 14)
    ok, reason = await m.select_option(case_id, "REDELIVERY", {"slot_id": "SLOT-20270105-AM"})
    assert not ok and "CONTEXT_LOADED" in reason


async def test_made_up_option_code_is_refused_and_logged(conn: aiosqlite.Connection) -> None:
    results: list[tuple[bool, str]] = []

    async def recipient(case_id: str, m: CaseManager) -> None:
        await m.recipient_answered(case_id)
        results.append(await m.select_option(case_id, "LEAVE_IN_CAR", {}))

    m = manager(conn, recipient)
    case_id = await m.open_case("7", 14)
    await m.contact_recipient(case_id)
    await settle(m, case_id)
    assert results == [(False, "LEAVE_IN_CAR is not an option")]
    rejected = [d for d in await db.list_decisions(conn, case_id) if d["accepted"] is False]
    assert rejected and rejected[0]["request"]["code"] == "LEAVE_IN_CAR"


async def test_no_channel_configured(conn: aiosqlite.Connection) -> None:
    m = manager(conn, script=None)
    case_id = await m.open_case("7", 14)
    with pytest.raises(CaseError):
        await m.contact_recipient(case_id)


async def test_confirm_before_outcome_is_refused(conn: aiosqlite.Connection) -> None:
    m = manager(conn)
    case_id = await m.open_case("7", 14)
    with pytest.raises(CaseError):
        await m.confirm_courier_done(case_id)


async def test_courier_hangs_up_mid_call(conn: aiosqlite.Connection) -> None:
    async def never_answers(case_id: str, m: CaseManager) -> None:
        await asyncio.sleep(60)

    m = manager(conn, never_answers)
    case_id = await m.open_case("7", 14)
    await m.contact_recipient(case_id)
    await m.courier_gone(case_id)
    assert m.state(case_id) == CaseState.CLOSED
    assert m.channel.cancelled  # type: ignore[union-attr]
    assert (await states(conn, case_id))[-2:] == ["COURIER_GONE", "CLOSED"]
    await m.courier_gone(case_id)  # idempotent
    await m.close()


async def test_closed_case_cannot_move() -> None:
    assert TRANSITIONS[CaseState.CLOSED] == set()
    assert CaseState.COURIER_GONE in TRANSITIONS[CaseState.RECIPIENT_DIALING]
    assert CaseState.RECIPIENT_DIALING not in TRANSITIONS[CaseState.OUTCOME_DECIDED]


async def test_invalid_transition_raises(conn: aiosqlite.Connection) -> None:
    m = manager(conn)
    case_id = await m.open_case("7", 14)
    with pytest.raises(InvalidTransition):
        await m._transition(m.live(case_id), CaseState.CLOSED)


async def test_state_views_for_agents(conn: aiosqlite.Connection) -> None:
    m = manager(conn)
    case_id = await m.open_case("7", 14)
    courier = json.loads(case_state_json(m, case_id, "courier") or "{}")
    recipient = json.loads(case_state_json(m, case_id, "recipient") or "{}")
    assert courier["address"] == "Zilverbloemgracht 14, Amsterdam"
    assert courier["allowed_options"] == ["NEIGHBOUR", "SAFE_PLACE", "PICKUP_POINT", "REDELIVERY"]
    assert recipient["shop"] == "Bloom & Co" and recipient["recipient_first_name"] == "Noor"
    assert "address" not in recipient and "case_id" not in recipient
    assert json.loads(case_state_json(m, None, "courier") or "{}")["case"] is None
