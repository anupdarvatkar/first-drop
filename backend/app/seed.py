"""Deterministic demo dataset (SPEC 10).

    python -m app.seed            # create tables and seed if empty
    python -m app.seed --reset    # delete the database file and rebuild it

All people, shops and streets are fictional. Recipient phone numbers are not stored: the
demo number comes from settings (DEMO_RECIPIENT_PHONE) or a client: identity at call time.
"""

import argparse
import asyncio
import json
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import aiosqlite

from app.config import get_settings
from app.db import connect, init_schema

CITY = "Amsterdam"
STREET_A = "Zilverbloemgracht"  # fictional
STREET_B = "Kraanvogelstraat"  # fictional


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    driver_id: str
    stop_number: int
    courier_says: str
    recipient_says: str  # what the recipient wants (scripted runs and judge cards)


SCENARIOS: dict[str, Scenario] = {
    "S1": Scenario(
        "S1",
        "Neighbour handoff",
        "7",
        14,
        "Driver seven, stop fourteen, nobody home.",
        "Please leave it with my neighbour Sam at number 12.",
    ),
    "S2": Scenario(
        "S2",
        "Guardrail: signature required",
        "7",
        15,
        "Driver seven, stop fifteen, nobody answers.",
        "Just leave it at the door. ... Okay, then redeliver it tomorrow morning.",
    ),
    "S3": Scenario(
        "S3",
        "No answer",
        "7",
        16,
        "Driver seven, stop sixteen, no one home.",
        "(does not answer)",
    ),
    "S4": Scenario(
        "S4",
        "Pre-authorised safe place",
        "7",
        17,
        "Driver seven, stop seventeen, nobody home.",
        "(not called: safe place pre-authorised)",
    ),
}

DRIVERS = [("7", "Mila"), ("12", "Joris")]

# (stop_number, recipient name, shop, flags) for the scenario and coverage stops on route 7.
SPECIAL_STOPS: dict[int, dict] = {
    14: {
        "name": "Noor Bakker",
        "shop": "Bloom & Co",
        "value": 45,
        "blocklist": [16],
    },
    15: {
        "name": "Daan Visser",
        "shop": "Northwind Books",
        "value": 120,
        "signature": True,
    },
    16: {
        "name": "Eva de Wit",
        "shop": "Bloom & Co",
        "value": 60,
        "attempt": 2,
    },
    17: {
        "name": "Lars Smit",
        "shop": "Northwind Books",
        "value": 35,
        "safe_place": "behind the blue garden gate",
    },
    18: {
        "name": "Sanne Mulder",
        "shop": "Cellar Door Wines",
        "value": 80,
        "age": True,
    },
    19: {
        "name": "Bram Jansen",
        "shop": "Lumen Electronics",
        "value": 750,
    },
}

FILLER_NAMES = [
    "Femke de Vries",
    "Ruben Peters",
    "Lotte Hendriks",
    "Thijs Bos",
    "Iris Dekker",
    "Jesse Vos",
    "Anouk Kok",
    "Milan Brouwer",
    "Julia Meijer",
    "Sem van Dijk",
    "Lisa Smits",
    "Gijs de Graaf",
    "Fleur Prins",
    "Teun Post",
]
FILLER_SHOPS = ["Bloom & Co", "Northwind Books", "Paper Fox Stationery", "Groenhuis Plants"]

PICKUP_POINTS = [
    ("PP1", "Kiosk De Zilvermeeuw", STREET_A, 3, "Mon-Sat 08:00-20:00"),
    ("PP2", "Parcel Locker Kraanvogel", STREET_B, 40, "24/7"),
    ("PP3", "Bookshop Het Open Blad", "Lijsterbeslaan", 9, "Tue-Sun 10:00-18:00"),
]
SLOTS = [("AM", "09:00", "13:00"), ("PM", "13:00", "17:00"), ("EVE", "17:00", "21:00")]


def _tracking(route_id: int, stop_number: int) -> str:
    return f"FD{route_id:02d}{stop_number:02d}{(route_id * 37 + stop_number * 11) % 100:02d}"


async def seed(conn: aiosqlite.Connection, today: date) -> None:
    """Insert the dataset into an empty schema. Deterministic for a given `today`."""
    await conn.executemany("INSERT INTO drivers (id, name) VALUES (?, ?)", DRIVERS)
    routes = [(1, "7", today.isoformat(), STREET_A), (2, "12", today.isoformat(), STREET_B)]
    recipient_id = 0
    filler = 0
    for route_id, driver_id, route_date, street in routes:
        await conn.execute(
            "INSERT INTO routes (id, driver_id, date) VALUES (?, ?, ?)",
            (route_id, driver_id, route_date),
        )
        for stop_number in range(1, 21):
            special = SPECIAL_STOPS.get(stop_number, {}) if driver_id == "7" else {}
            recipient_id += 1
            name = special.get("name") or FILLER_NAMES[filler % len(FILLER_NAMES)]
            shop = special.get("shop") or FILLER_SHOPS[filler % len(FILLER_SHOPS)]
            if not special:
                filler += 1
            parcel_id = _tracking(route_id, stop_number)
            await conn.execute(
                "INSERT INTO recipients (id, name, phone) VALUES (?, ?, NULL)",
                (recipient_id, name),
            )
            await conn.execute(
                "INSERT INTO recipient_prefs (recipient_id, safe_place_allowed,"
                " safe_place_location, neighbour_blocklist) VALUES (?, ?, ?, ?)",
                (
                    recipient_id,
                    int("safe_place" in special),
                    special.get("safe_place"),
                    json.dumps(special.get("blocklist", [])),
                ),
            )
            await conn.execute(
                "INSERT INTO parcels (id, shop, signature_required, age_restricted,"
                " declared_value_eur) VALUES (?, ?, ?, ?, ?)",
                (
                    parcel_id,
                    shop,
                    int(special.get("signature", False)),
                    int(special.get("age", False)),
                    special.get("value", 25 + (stop_number * 7) % 60),
                ),
            )
            await conn.execute(
                "INSERT INTO stops (route_id, stop_number, street, house_number, city,"
                " attempt_number, parcel_id, recipient_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    route_id,
                    stop_number,
                    street,
                    stop_number,  # house number = stop number keeps scenarios easy to say
                    CITY,
                    special.get("attempt", 1),
                    parcel_id,
                    recipient_id,
                ),
            )
    await conn.executemany(
        "INSERT INTO pickup_points (id, name, street, house_number, city, opening_hours)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        [(pid, name, street, num, CITY, hours) for pid, name, street, num, hours in PICKUP_POINTS],
    )
    for offset in (1, 2, 3):
        day = today + timedelta(days=offset)
        await conn.executemany(
            'INSERT INTO redelivery_slots (id, date, start, "end") VALUES (?, ?, ?, ?)',
            [
                (f"SLOT-{day:%Y%m%d}-{tag}", day.isoformat(), start, end)
                for tag, start, end in SLOTS
            ],
        )
    await conn.commit()


async def is_seeded(conn: aiosqlite.Connection) -> bool:
    async with conn.execute("SELECT COUNT(*) AS n FROM drivers") as cur:
        row = await cur.fetchone()
    return bool(row and row["n"])


def _prepare_file(path: Path, reset: bool) -> None:
    if reset:
        path.unlink(missing_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)


async def build_database(path: Path, today: date, reset: bool = False) -> bool:
    """Create the schema and seed it. Returns True if data was inserted."""
    await asyncio.to_thread(_prepare_file, path, reset)
    async with connect(path) as conn:
        await init_schema(conn)
        if await is_seeded(conn):
            return False
        await seed(conn, today)
        return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Create and seed the FirstDrop database")
    parser.add_argument("--reset", action="store_true", help="delete the database first")
    args = parser.parse_args()
    path = get_settings().database_file
    inserted = asyncio.run(build_database(path, date.today(), reset=args.reset))
    print(f"{'Seeded' if inserted else 'Already seeded'}: {path}")


if __name__ == "__main__":
    main()
