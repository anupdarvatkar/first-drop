"""Courier/recipient tools (SPEC 8.2, 8.3) and prompt safety rules (SPEC 8.4)."""

from typing import Any

import aiosqlite
import pytest
from conftest import SEED_DAY

from app.agents.base import load_prompt
from app.agents.tools import CourierCase, courier_tools, parse_number, recipient_tools
from app.config import Settings
from app.orchestrator.case_manager import CaseManager, Timeouts
from app.orchestrator.events import CaseState


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (14, 14),
        (14.0, 14),
        ("14", 14),
        ("stop 14", 14),
        ("seven", 7),
        ("Fourteen", 14),
        ("twenty-one", 21),
        ("twenty one", 21),
        ("ninety nine", 99),
        ("", None),
        ("none", None),
        (None, None),
        (True, None),
        (14.5, None),
    ],
)
def test_parse_number(value: Any, expected: int | None) -> None:
    assert parse_number(value) == expected


def _manager(conn: aiosqlite.Connection) -> CaseManager:
    return CaseManager(conn, Settings(_env_file=None), None, Timeouts(5, 5, 5, 5), SEED_DAY)


def _by_name(tools: list) -> dict:
    return {t.name: t.handler for t in tools}


async def test_courier_tools_need_a_stop_first(conn: aiosqlite.Connection) -> None:
    tools = _by_name(courier_tools(CourierCase(_manager(conn))))
    for name in ("get_allowed_options", "get_case_status", "confirm_courier_done"):
        assert "identify_stop first" in (await tools[name]({}))["error"]


async def test_identify_stop_accepts_spoken_numbers(conn: aiosqlite.Connection) -> None:
    cc = CourierCase(_manager(conn))
    tools = _by_name(courier_tools(cc))
    result = await tools["identify_stop"]({"driver_id": "seven", "stop_number": "fourteen"})
    assert result["found"] and result["address"] == "Zilverbloemgracht 14, Amsterdam"
    assert cc.case_id is not None
    # no recipient channel in this test: the server says so instead of failing (D-018)
    assert result["recipient"].startswith("cannot call the recipient")
    assert result["state"] == "CONTEXT_LOADED"
    options = await tools["get_allowed_options"]({})
    assert [o["code"] for o in options["options"]] == [
        "NEIGHBOUR",
        "SAFE_PLACE",
        "PICKUP_POINT",
        "REDELIVERY",
    ]
    assert (await tools["identify_stop"]({"driver_id": "x", "stop_number": None}))["error"]


async def test_tools_never_take_a_case_id(conn: aiosqlite.Connection) -> None:  # proposed D-017
    m = _manager(conn)
    for tool in courier_tools(CourierCase(m)):
        assert "case_id" not in tool.parameters["properties"]
    case_id = await m.open_case("7", 14)
    for tool in recipient_tools(m, case_id, lambda reason: None):
        assert "case_id" not in tool.parameters["properties"]


async def test_select_option_only_offers_base_codes(conn: aiosqlite.Connection) -> None:
    m = _manager(conn)
    case_id = await m.open_case("7", 14)
    [select] = [t for t in recipient_tools(m, case_id, lambda r: None) if t.name == "select_option"]
    enum = select.parameters["properties"]["option_code"]["enum"]
    assert enum == ["NEIGHBOUR", "SAFE_PLACE", "PICKUP_POINT", "REDELIVERY"]


async def test_recipient_tools_follow_policy(conn: aiosqlite.Connection) -> None:
    m = _manager(conn)
    case_id = await m.open_case("7", 18)  # age-restricted: pickup point or redelivery
    ended: list[str] = []
    tools = _by_name(recipient_tools(m, case_id, ended.append))
    summary = await tools["get_case_summary"]({})
    assert [o["code"] for o in summary["options"]] == ["PICKUP_POINT", "REDELIVERY"]
    assert summary["options"][0]["conditions"] == {"id_check": True}
    assert len(summary["pickup_points"]) == 3
    assert len((await tools["get_redelivery_slots"]({}))["slots"]) == 9
    # not connected yet: the server refuses any selection
    refused = await tools["select_option"](
        {"option_code": "PICKUP_POINT", "pickup_point_id": "PP1"}
    )
    assert refused["accepted"] is False
    await tools["end_call"]({"reason": "done"})
    assert ended == ["done"]


async def test_recipient_select_normalises_spoken_house_number(conn: aiosqlite.Connection) -> None:
    m = _manager(conn)
    case_id = await m.open_case("7", 14)
    live = m.live(case_id)
    live.record.state = CaseState.RECIPIENT_CONNECTED  # as if the recipient picked up
    tools = _by_name(recipient_tools(m, case_id, lambda r: None))
    result = await tools["select_option"](
        {"option_code": "neighbour", "neighbour_house_number": "twelve", "neighbour_name": "Sam"}
    )
    assert result == {"accepted": True}
    assert live.record.outcome is not None
    assert live.record.outcome.params["neighbour_house_number"] == 12


async def test_no_slots_offered_when_redelivery_not_allowed(conn: aiosqlite.Connection) -> None:
    m = _manager(conn)
    case_id = await m.open_case("7", 14)
    m.live(case_id).decision.allowed_options = [
        o for o in m.decision(case_id).allowed_options if o.code != "REDELIVERY"
    ]
    tools = _by_name(recipient_tools(m, case_id, lambda r: None))
    assert "error" in await tools["get_redelivery_slots"]({})


# ---------------------------------------------------------------- prompt safety (SPEC 8.4)


def test_courier_prompt_has_safety_rules() -> None:
    prompt = load_prompt("courier").lower()
    assert "never state a delivery option" in prompt  # only facts from tools (Phase 1 calls)
    assert "never offer or invent an option" in prompt
    assert "never promise" in prompt
    assert "payment" in prompt and "passwords" in prompt
    assert "[event]" in prompt


def test_recipient_prompt_has_safety_rules() -> None:
    prompt = load_prompt("recipient").lower()
    assert "only offer options listed" in prompt
    assert "never ask for payment" in prompt and "never asks for payment" in prompt
    assert "id numbers" in prompt and "passwords" in prompt
    assert "read the choice back" in prompt
    assert "don't read out the recipient's address" in prompt


async def test_identify_stop_starts_the_recipient_call(conn: aiosqlite.Connection) -> None:  # D-018
    started: list[str] = []

    class Channel:
        async def contact(self, case_id: str, manager: CaseManager) -> None:
            started.append(case_id)
            await manager.recipient_unreachable(case_id, "no-answer")

    m = CaseManager(conn, Settings(_env_file=None), Channel(), Timeouts(5, 5, 5, 5), SEED_DAY)
    cc = CourierCase(m)
    tools = courier_tools(cc)
    assert "contact_recipient" not in {t.name for t in tools}
    result = await _by_name(tools)["identify_stop"]({"driver_id": "7", "stop_number": 14})
    assert result["state"] == "RECIPIENT_DIALING"
    assert result["recipient"].startswith("calling now")
    task = m.live(cc.case_id).channel_task  # type: ignore[arg-type]
    assert task is not None
    await task
    assert started == [cc.case_id]
    await m.close()


async def test_identify_stop_does_not_call_for_preauthorised(conn: aiosqlite.Connection) -> None:
    m = _manager(conn)
    cc = CourierCase(m)
    result = await _by_name(courier_tools(cc))["identify_stop"](
        {"driver_id": "7", "stop_number": 17}
    )
    assert result["instruction"].startswith("Leave it behind the blue garden gate")
    assert "recipient" not in result
