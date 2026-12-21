"""Tool schemas and handlers for the courier and recipient agents (SPEC 8.2, 8.3).

Tools are bound to one call's case: the model never passes a case_id (D-017), so it can't
reach another case. identify_stop also starts the recipient call when one is needed
(D-018). Every choice goes through CaseManager.select_option, which re-validates with the
policy engine. Handlers return plain dicts for the model and never raise for expected
problems: errors come back as {"error": ...}.
"""

import re
from collections.abc import Callable
from typing import Any

from app.agents.base import Tool
from app.orchestrator.case_manager import CaseError, CaseManager
from app.orchestrator.events import CaseState
from app.policy.models import OptionCode
from app.policy.rules import BASE_OPTIONS

_UNITS = {
    w: i
    for i, w in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_TENS = {
    w: 10 * i
    for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)
}


def parse_number(value: Any) -> int | None:
    """Spoken or typed number -> int: 14, "14", "stop 14", "fourteen", "twenty-one"."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if not isinstance(value, str):
        return None
    digits = re.findall(r"\d+", value)
    if digits:
        return int(digits[0])
    total, seen = 0, False
    for word in re.findall(r"[a-z]+", value.lower()):
        if word in _TENS:
            total += _TENS[word]
            seen = True
        elif word in _UNITS:
            total += _UNITS[word]
            seen = True
    return total if seen else None


def _schema(props: dict[str, Any] | None = None, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props or {}, "required": required or []}


def _options(manager: CaseManager, case_id: str, with_params: bool) -> list[dict[str, Any]]:
    out = []
    for o in manager.decision(case_id).allowed_options:
        item: dict[str, Any] = {"code": o.code.value, "label": o.label}
        if o.conditions:
            item["conditions"] = o.conditions
        if with_params:
            item["params_required"] = o.params_required
        out.append(item)
    return out


# ---------------------------------------------------------------- courier


class CourierCase:
    """Which case this courier call is working on (set by identify_stop)."""

    def __init__(self, manager: CaseManager) -> None:
        self.manager = manager
        self.case_id: str | None = None


def courier_tools(cc: CourierCase) -> list[Tool]:
    m = cc.manager

    def need_case() -> str:
        if cc.case_id is None:
            raise CaseError("no stop identified yet: call identify_stop first")
        return cc.case_id

    async def identify_stop(args: dict[str, Any]) -> dict[str, Any]:
        driver = parse_number(args.get("driver_id"))
        stop = parse_number(args.get("stop_number"))
        if driver is None or stop is None:
            return {"error": "need a driver number and a stop number, as digits"}
        if cc.case_id is not None and m.state(cc.case_id) in (
            CaseState.RECIPIENT_DIALING,
            CaseState.RECIPIENT_CONNECTED,
        ):
            return {"error": "the recipient is being contacted for the current stop"}
        try:
            case_id = await m.open_case(str(driver), stop)
        except CaseError as exc:
            return {"found": False, "error": str(exc)}
        cc.case_id = case_id
        live = m.live(case_id)
        result: dict[str, Any] = {
            "found": True,
            "stop_number": live.stop.stop_number,
            "address": live.stop.address,
            "state": live.record.state.value,
        }
        if live.record.state == CaseState.OUTCOME_DECIDED:
            result["instruction"] = live.instruction  # pre-authorised (S4)
            return result
        # D-018: the server, not the model, starts the recipient call.
        try:
            await m.contact_recipient(case_id)
        except CaseError as exc:
            result["recipient"] = f"cannot call the recipient: {exc}"
        else:
            result["recipient"] = "calling now; the outcome will arrive as an [EVENT] line"
        result["state"] = live.record.state.value
        return result

    async def get_allowed_options(args: dict[str, Any]) -> dict[str, Any]:
        case_id = need_case()
        d = m.decision(case_id)
        return {
            "options": _options(m, case_id, with_params=False),
            "auto_decision": d.auto_decision.code.value if d.auto_decision else None,
            "default_if_no_answer": d.default_on_no_answer.code.value,
        }

    async def get_case_status(args: dict[str, Any]) -> dict[str, Any]:
        case_id = need_case()
        return {"state": m.state(case_id).value, "instruction": m.instruction(case_id)}

    async def confirm_courier_done(args: dict[str, Any]) -> dict[str, Any]:
        await m.confirm_courier_done(need_case())
        return {"closed": True}

    def guarded(fn: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
        async def run(args: dict[str, Any]) -> dict[str, Any]:
            try:
                return await fn(args)
            except CaseError as exc:
                return {"error": str(exc)}

        return run

    return [
        Tool(
            "identify_stop",
            "Look up the courier's stop and open a case. Call as soon as you know the driver "
            "number and the stop number. Pass both as digits. If the recipient needs to be "
            "asked, this also starts calling them.",
            _schema(
                {
                    "driver_id": {"type": "string", "description": "driver number, digits"},
                    "stop_number": {"type": "integer"},
                },
                ["driver_id", "stop_number"],
            ),
            guarded(identify_stop),
            filler="Checking that stop.",
        ),
        Tool(
            "get_allowed_options",
            "The delivery options policy allows for this stop's parcel.",
            _schema(),
            guarded(get_allowed_options),
        ),
        Tool(
            "get_case_status",
            "Current state of the case and the courier instruction, if decided.",
            _schema(),
            guarded(get_case_status),
        ),
        Tool(
            "confirm_courier_done",
            "Close the case after the courier confirms they followed the instruction.",
            _schema(),
            guarded(confirm_courier_done),
        ),
    ]


# ---------------------------------------------------------------- recipient


def recipient_tools(
    manager: CaseManager, case_id: str, on_end: Callable[[str], None]
) -> list[Tool]:
    m = manager

    async def get_case_summary(args: dict[str, Any]) -> dict[str, Any]:
        live = m.live(case_id)
        summary: dict[str, Any] = {
            "shop": live.stop.parcel.shop,
            "tracking_last4": live.stop.parcel.tracking_last4,
            "options": _options(m, case_id, with_params=True),
        }
        if m.decision(case_id).option(OptionCode.PICKUP_POINT):
            summary["pickup_points"] = [
                {"id": p.id, "name": p.name, "address": p.address, "hours": p.opening_hours}
                for p in live.policy.context.pickup_points
            ]
        return summary

    async def get_allowed_options(args: dict[str, Any]) -> dict[str, Any]:
        return {"options": _options(m, case_id, with_params=True)}

    async def get_redelivery_slots(args: dict[str, Any]) -> dict[str, Any]:
        if not m.decision(case_id).option(OptionCode.REDELIVERY):
            return {"error": "redelivery is not an option for this parcel"}
        slots = m.live(case_id).policy.context.redelivery_slots
        return {"slots": [{"slot_id": s.id, "when": s.label} for s in slots]}

    async def select_option(args: dict[str, Any]) -> dict[str, Any]:
        code = str(args.get("option_code", "")).strip().upper()
        params = {k: v for k, v in args.items() if k != "option_code" and v not in (None, "")}
        if "neighbour_house_number" in params:
            number = parse_number(params["neighbour_house_number"])
            params["neighbour_house_number"] = (
                number if number is not None else params["neighbour_house_number"]
            )
        ok, info = await m.select_option(case_id, code, params)
        return {"accepted": True} if ok else {"accepted": False, "reason": info}

    async def end_call(args: dict[str, Any]) -> dict[str, Any]:
        on_end(str(args.get("reason", "")))
        return {"ending": True}

    option_codes = [c.value for c in BASE_OPTIONS]
    return [
        Tool(
            "get_case_summary",
            "Shop, tracking digits, allowed options and pickup points for this parcel.",
            _schema(),
            get_case_summary,
        ),
        Tool(
            "get_allowed_options",
            "The options the recipient may choose from, with the details each one needs.",
            _schema(),
            get_allowed_options,
        ),
        Tool(
            "get_redelivery_slots",
            "Available redelivery slots. Offer at most three.",
            _schema(),
            get_redelivery_slots,
        ),
        Tool(
            "select_option",
            "Record the recipient's confirmed choice. Only after reading it back and hearing "
            "yes. Pass the details the option needs.",
            _schema(
                {
                    "option_code": {"type": "string", "enum": option_codes},
                    "neighbour_house_number": {"type": "integer"},
                    "neighbour_name": {"type": "string"},
                    "location": {"type": "string", "description": "safe place, short"},
                    "pickup_point_id": {"type": "string"},
                    "slot_id": {"type": "string"},
                },
                ["option_code"],
            ),
            select_option,
        ),
        Tool(
            "end_call",
            "End the call after confirming, or if the person can't or won't choose.",
            _schema({"reason": {"type": "string"}}),
            end_call,
        ),
    ]
