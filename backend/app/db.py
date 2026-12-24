"""SQLite access with aiosqlite and plain SQL (D-014).

Every function takes an open connection and returns pydantic models, so callers never see
raw rows. Timestamps are ISO 8601 UTC strings.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from app.orchestrator.events import CaseRecord, CaseState
from app.policy.models import (
    Parcel,
    PickupPoint,
    Recipient,
    RecipientPrefs,
    RedeliverySlot,
    RuleTrace,
    Selection,
    Stop,
)

SCHEMA_FILE = Path(__file__).with_name("schema.sql")


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@asynccontextmanager
async def connect(path: Path | str) -> AsyncIterator[aiosqlite.Connection]:
    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
    finally:
        await conn.close()


async def init_schema(conn: aiosqlite.Connection) -> None:
    schema = await asyncio.to_thread(SCHEMA_FILE.read_text, encoding="utf-8")
    await conn.executescript(schema)
    await conn.commit()


# ---------------------------------------------------------------- reference data


class StopContext(Stop):
    """A stop with what the policy engine needs: its parcel and recipient."""

    parcel: Parcel
    recipient: Recipient


_STOP_SELECT = """
SELECT s.id, r.driver_id, s.stop_number, s.street, s.house_number, s.city, s.attempt_number,
       p.id AS parcel_id, p.shop, p.signature_required, p.age_restricted, p.declared_value_eur,
       rc.id AS recipient_id, rc.name AS recipient_name, rc.phone,
       rp.safe_place_allowed, rp.safe_place_location, rp.neighbour_blocklist
FROM stops s
JOIN routes r ON r.id = s.route_id
JOIN parcels p ON p.id = s.parcel_id
JOIN recipients rc ON rc.id = s.recipient_id
LEFT JOIN recipient_prefs rp ON rp.recipient_id = rc.id
"""


def _stop_context(row: aiosqlite.Row) -> StopContext:
    prefs = RecipientPrefs(
        safe_place_allowed=bool(row["safe_place_allowed"]),
        safe_place_location=row["safe_place_location"],
        neighbour_blocklist=json.loads(row["neighbour_blocklist"] or "[]"),
    )
    return StopContext(
        id=row["id"],
        driver_id=row["driver_id"],
        stop_number=row["stop_number"],
        street=row["street"],
        house_number=row["house_number"],
        city=row["city"],
        attempt_number=row["attempt_number"],
        parcel=Parcel(
            id=row["parcel_id"],
            shop=row["shop"],
            signature_required=bool(row["signature_required"]),
            age_restricted=bool(row["age_restricted"]),
            declared_value_eur=row["declared_value_eur"],
        ),
        recipient=Recipient(
            id=row["recipient_id"], name=row["recipient_name"], phone=row["phone"], prefs=prefs
        ),
    )


async def get_driver_name(conn: aiosqlite.Connection, driver_id: str) -> str | None:
    async with conn.execute("SELECT name FROM drivers WHERE id = ?", (driver_id,)) as cur:
        row = await cur.fetchone()
    return None if row is None else row["name"]


async def find_stop(
    conn: aiosqlite.Connection, driver_id: str, stop_number: int
) -> StopContext | None:
    """The driver's stop with this number on their most recent route."""
    sql = _STOP_SELECT + "WHERE r.driver_id = ? AND s.stop_number = ? ORDER BY r.date DESC LIMIT 1"
    async with conn.execute(sql, (driver_id, stop_number)) as cur:
        row = await cur.fetchone()
    return None if row is None else _stop_context(row)


async def get_stop(conn: aiosqlite.Connection, stop_id: int) -> StopContext | None:
    async with conn.execute(_STOP_SELECT + "WHERE s.id = ?", (stop_id,)) as cur:
        row = await cur.fetchone()
    return None if row is None else _stop_context(row)


async def list_pickup_points(conn: aiosqlite.Connection) -> list[PickupPoint]:
    async with conn.execute("SELECT * FROM pickup_points ORDER BY id") as cur:
        return [PickupPoint(**dict(row)) for row in await cur.fetchall()]


async def list_redelivery_slots(
    conn: aiosqlite.Connection, after_date: str | None = None
) -> list[RedeliverySlot]:
    sql = 'SELECT id, date, start, "end" FROM redelivery_slots'
    args: tuple[Any, ...] = ()
    if after_date:
        sql += " WHERE date > ?"
        args = (after_date,)
    async with conn.execute(sql + " ORDER BY date, start", args) as cur:
        return [RedeliverySlot(**dict(row)) for row in await cur.fetchall()]


# ---------------------------------------------------------------- cases


def _case(row: aiosqlite.Row) -> CaseRecord:
    outcome = json.loads(row["outcome"]) if row["outcome"] else None
    return CaseRecord(
        id=row["id"],
        driver_id=row["driver_id"],
        stop_id=row["stop_id"],
        state=CaseState(row["state"]),
        outcome=Selection(**outcome) if outcome else None,
        decided_by=row["decided_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


async def insert_case(conn: aiosqlite.Connection, case: CaseRecord) -> None:
    await conn.execute(
        "INSERT INTO cases (id, driver_id, stop_id, state, outcome, decided_by, created_at,"
        " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            case.id,
            case.driver_id,
            case.stop_id,
            case.state.value,
            case.outcome.model_dump_json() if case.outcome else None,
            case.decided_by,
            case.created_at,
            case.updated_at,
        ),
    )
    await conn.commit()


async def update_case(conn: aiosqlite.Connection, case: CaseRecord) -> None:
    await conn.execute(
        "UPDATE cases SET state = ?, outcome = ?, decided_by = ?, updated_at = ? WHERE id = ?",
        (
            case.state.value,
            case.outcome.model_dump_json() if case.outcome else None,
            case.decided_by,
            case.updated_at,
            case.id,
        ),
    )
    await conn.commit()


async def get_case(conn: aiosqlite.Connection, case_id: str) -> CaseRecord | None:
    async with conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)) as cur:
        row = await cur.fetchone()
    return None if row is None else _case(row)


async def insert_case_event(
    conn: aiosqlite.Connection, case_id: str, type_: str, data: dict[str, Any] | None = None
) -> None:
    await conn.execute(
        "INSERT INTO case_events (case_id, ts, type, data) VALUES (?, ?, ?, ?)",
        (case_id, now_iso(), type_, json.dumps(data or {}, default=str)),
    )
    await conn.commit()


async def list_case_events(conn: aiosqlite.Connection, case_id: str) -> list[dict[str, Any]]:
    sql = "SELECT ts, type, data FROM case_events WHERE case_id = ? ORDER BY id"
    async with conn.execute(sql, (case_id,)) as cur:
        rows = await cur.fetchall()
    return [{"ts": r["ts"], "type": r["type"], "data": json.loads(r["data"])} for r in rows]


async def insert_decision(
    conn: aiosqlite.Connection,
    case_id: str,
    kind: str,
    result: dict[str, Any],
    trace: list[RuleTrace],
    request: dict[str, Any] | None = None,
    accepted: bool | None = None,
) -> None:
    await conn.execute(
        "INSERT INTO decisions (case_id, ts, kind, request, result, accepted, trace)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            case_id,
            now_iso(),
            kind,
            json.dumps(request or {}, default=str),
            json.dumps(result, default=str),
            None if accepted is None else int(accepted),
            json.dumps([t.model_dump() for t in trace]),
        ),
    )
    await conn.commit()


async def list_decisions(conn: aiosqlite.Connection, case_id: str) -> list[dict[str, Any]]:
    sql = (
        "SELECT kind, request, result, accepted, trace FROM decisions WHERE case_id = ? ORDER BY id"
    )
    async with conn.execute(sql, (case_id,)) as cur:
        rows = await cur.fetchall()
    return [
        {
            "kind": r["kind"],
            "request": json.loads(r["request"]),
            "result": json.loads(r["result"]),
            "accepted": None if r["accepted"] is None else bool(r["accepted"]),
            "trace": json.loads(r["trace"]),
        }
        for r in rows
    ]


async def insert_transcript_turn(
    conn: aiosqlite.Connection,
    case_id: str,
    leg: str,
    speaker: str,
    text: str,
    interrupted: bool = False,
) -> None:
    await conn.execute(
        "INSERT INTO transcript_turns (case_id, leg, speaker, text, ts, interrupted)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (case_id, leg, speaker, text, now_iso(), int(interrupted)),
    )
    await conn.commit()


async def list_transcript(conn: aiosqlite.Connection, case_id: str) -> list[dict[str, Any]]:
    sql = "SELECT leg, speaker, text FROM transcript_turns WHERE case_id = ? ORDER BY id"
    async with conn.execute(sql, (case_id,)) as cur:
        return [dict(r) for r in await cur.fetchall()]


# ---------------------------------------------------------------- SMS


async def insert_sms(
    conn: aiosqlite.Connection, case_id: str, to_number: str, body: str, status: str
) -> None:
    await conn.execute(
        "INSERT INTO sms_log (case_id, to_number, body, ts, status) VALUES (?, ?, ?, ?, ?)",
        (case_id, to_number, body, now_iso(), status),
    )
    await conn.commit()


async def list_sms(conn: aiosqlite.Connection, case_id: str) -> list[dict[str, Any]]:
    sql = "SELECT to_number, body, status FROM sms_log WHERE case_id = ? ORDER BY id"
    async with conn.execute(sql, (case_id,)) as cur:
        return [dict(r) for r in await cur.fetchall()]
