"""Database layer and seed data (SPEC 10, D-014)."""

from pathlib import Path

import aiosqlite
import pytest
from conftest import SEED_DAY

from app import db
from app.orchestrator.events import CaseRecord, CaseState
from app.policy.models import RuleTrace, Selection
from app.seed import SCENARIOS, build_database

SPEC_TABLES = {
    "drivers",
    "routes",
    "stops",
    "parcels",
    "recipients",
    "recipient_prefs",
    "pickup_points",
    "redelivery_slots",
    "cases",
    "case_events",
    "decisions",
    "transcript_turns",
    "turn_metrics",
    "sms_log",
    "rate_limits",
}


async def _dump(path: Path) -> list[tuple]:
    async with db.connect(path) as conn:
        rows = []
        for table in sorted(SPEC_TABLES):
            async with conn.execute(f"SELECT * FROM {table} ORDER BY 1") as cur:  # noqa: S608
                rows += [(table, *tuple(r)) for r in await cur.fetchall()]
        return rows


async def test_all_spec_tables_exist(conn: aiosqlite.Connection) -> None:
    async with conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cur:
        names = {r["name"] for r in await cur.fetchall()}
    assert SPEC_TABLES <= names


async def test_seed_is_deterministic(tmp_path: Path) -> None:
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    assert await build_database(a, SEED_DAY)
    assert await build_database(b, SEED_DAY)
    assert await _dump(a) == await _dump(b)


async def test_seed_is_idempotent_and_reset_rebuilds(tmp_path: Path) -> None:
    path = tmp_path / "x.db"
    assert await build_database(path, SEED_DAY) is True
    assert await build_database(path, SEED_DAY) is False  # already seeded
    assert await build_database(path, SEED_DAY, reset=True) is True


async def test_no_phone_numbers_in_seed(conn: aiosqlite.Connection) -> None:
    async with conn.execute("SELECT COUNT(*) AS n FROM recipients WHERE phone IS NOT NULL") as cur:
        assert (await cur.fetchone())["n"] == 0


@pytest.mark.parametrize("scenario_id", sorted(SCENARIOS))
async def test_every_scenario_stop_exists(conn: aiosqlite.Connection, scenario_id: str) -> None:
    s = SCENARIOS[scenario_id]
    stop = await _find(conn, s.driver_id, s.stop_number)
    assert stop is not None and stop.stop_number == s.stop_number


async def _find(conn: aiosqlite.Connection, driver_id: str, stop_number: int) -> db.StopContext:
    stop = await db.find_stop(conn, driver_id, stop_number)
    assert stop is not None
    return stop


async def test_scenario_data_matches_the_scenarios(conn: aiosqlite.Connection) -> None:
    s1 = await _find(conn, "7", 14)
    assert (s1.house_number, s1.parcel.signature_required) == (14, False)
    assert s1.recipient.prefs.neighbour_blocklist == [16]
    s2 = await _find(conn, "7", 15)
    assert s2.parcel.signature_required
    s3 = await _find(conn, "7", 16)
    assert s3.attempt_number == 2
    s4 = await _find(conn, "7", 17)
    assert s4.recipient.prefs.safe_place_allowed
    assert s4.recipient.prefs.safe_place_location
    assert (await _find(conn, "7", 18)).parcel.age_restricted
    assert (await _find(conn, "7", 19)).parcel.declared_value_eur >= 500


async def test_unknown_stop_or_driver(conn: aiosqlite.Connection) -> None:
    assert await db.find_stop(conn, "7", 99) is None
    assert await db.find_stop(conn, "99", 1) is None


async def test_reference_lists(conn: aiosqlite.Connection) -> None:
    assert [p.id for p in await db.list_pickup_points(conn)] == ["PP1", "PP2", "PP3"]
    slots = await db.list_redelivery_slots(conn)
    assert len(slots) == 9 and slots[0].date == "2027-01-05" and slots[0].start == "09:00"


async def test_case_round_trip_with_events_and_decisions(conn: aiosqlite.Connection) -> None:
    stop = await _find(conn, "7", 14)
    now = db.now_iso()
    case = CaseRecord(
        id="C1",
        driver_id="7",
        stop_id=stop.id,
        state=CaseState.CONTEXT_LOADED,
        created_at=now,
        updated_at=now,
    )
    await db.insert_case(conn, case)
    case.state = CaseState.OUTCOME_DECIDED
    case.outcome = Selection(code="NEIGHBOUR", params={"neighbour_house_number": 12})
    case.decided_by = "recipient"
    await db.update_case(conn, case)
    assert await db.get_case(conn, "C1") == case

    await db.insert_case_event(conn, "C1", "state", {"to": "OUTCOME_DECIDED"})
    trace = [RuleTrace(rule="R1", applied=False, effect="not signature-required")]
    await db.insert_decision(conn, "C1", "validate", {"ok": True}, trace, {"code": "X"}, True)
    await db.insert_transcript_turn(conn, "C1", "courier", "caller", "hello")
    assert (await db.list_case_events(conn, "C1"))[0]["data"] == {"to": "OUTCOME_DECIDED"}
    decision = (await db.list_decisions(conn, "C1"))[0]
    assert decision["accepted"] is True and decision["trace"][0]["rule"] == "R1"
    assert await db.list_transcript(conn, "C1") == [
        {"leg": "courier", "speaker": "caller", "text": "hello"}
    ]
