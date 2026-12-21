"""Policy rules R1-R6 (SPEC 7, D-015). AUTHOR-OWNED: propose changes, never change silently.

Each rule is a pure function of the PolicyInput and returns a RuleOutcome. The engine
(engine.py) combines them: options removed by any rule are gone, and `allow_only` sets are
intersected (D-015: an option must be allowed by every rule that applies).
R6 is checked when a neighbour is selected, because it depends on the chosen house number.
"""

from dataclasses import dataclass, field
from typing import Any

from app.policy.models import OptionCode, PolicyInput, Selection

# Options a recipient can be offered before any rule applies. WAIT is a stretch goal and
# RETURN_TO_DEPOT is only ever a fallback (D-015).
BASE_OPTIONS: tuple[OptionCode, ...] = (
    OptionCode.NEIGHBOUR,
    OptionCode.SAFE_PLACE,
    OptionCode.PICKUP_POINT,
    OptionCode.REDELIVERY,
)

LABELS: dict[OptionCode, str] = {
    OptionCode.NEIGHBOUR: "Leave it with a neighbour",
    OptionCode.SAFE_PLACE: "Leave it in a safe place",
    OptionCode.PICKUP_POINT: "Take it to a pickup point",
    OptionCode.REDELIVERY: "Redeliver on another day",
    OptionCode.WAIT: "Courier waits briefly",
    OptionCode.RETURN_TO_DEPOT: "Return it to the depot",
}

PARAMS_REQUIRED: dict[OptionCode, list[str]] = {
    OptionCode.NEIGHBOUR: ["neighbour_house_number", "neighbour_name"],
    OptionCode.SAFE_PLACE: ["location"],
    OptionCode.PICKUP_POINT: ["pickup_point_id"],
    OptionCode.REDELIVERY: ["slot_id"],
    OptionCode.WAIT: [],
    OptionCode.RETURN_TO_DEPOT: [],
}

NEIGHBOUR_MAX_DISTANCE = 10  # R6: house numbers either side on the same street
SAFE_PLACE_MAX_LEN = 100  # keep spoken/SMS text short and sane


@dataclass
class RuleOutcome:
    rule: str
    applied: bool
    effect: str
    remove: set[OptionCode] = field(default_factory=set)
    allow_only: set[OptionCode] | None = None
    conditions: dict[OptionCode, dict[str, Any]] = field(default_factory=dict)
    auto_decision: Selection | None = None
    default_on_no_answer: Selection | None = None


def r1_signature(inp: PolicyInput) -> RuleOutcome:
    if not inp.parcel.signature_required:
        return RuleOutcome("R1", False, "no signature required")
    return RuleOutcome(
        "R1",
        True,
        "signature required: no safe place; neighbour only if the neighbour signs",
        remove={OptionCode.SAFE_PLACE},
        conditions={OptionCode.NEIGHBOUR: {"neighbour_signature": True}},
    )


def r2_age_restricted(inp: PolicyInput) -> RuleOutcome:
    if not inp.parcel.age_restricted:
        return RuleOutcome("R2", False, "not age-restricted")
    return RuleOutcome(
        "R2",
        True,
        "age-restricted: pickup point (ID check) or redelivery only",
        allow_only={OptionCode.PICKUP_POINT, OptionCode.REDELIVERY},
        conditions={OptionCode.PICKUP_POINT: {"id_check": True}},
    )


def r3_high_value(inp: PolicyInput) -> RuleOutcome:
    limit = inp.context.high_value_eur
    value = inp.parcel.declared_value_eur
    if value < limit:
        return RuleOutcome("R3", False, f"value {value} EUR below {limit} EUR")
    return RuleOutcome(
        "R3",
        True,
        f"high value ({value} EUR >= {limit} EUR): pickup point or redelivery only",
        allow_only={OptionCode.PICKUP_POINT, OptionCode.REDELIVERY},
    )


def r4_recipient_prefs(inp: PolicyInput) -> RuleOutcome:
    prefs = inp.recipient.prefs
    notes = []
    auto = None
    if prefs.safe_place_allowed and prefs.safe_place_location:
        auto = Selection(code=OptionCode.SAFE_PLACE, params={"location": prefs.safe_place_location})
        notes.append(f"safe place pre-authorised ({prefs.safe_place_location})")
    if prefs.neighbour_blocklist:
        notes.append(f"neighbour blocklist {sorted(prefs.neighbour_blocklist)}")
    if not notes:
        return RuleOutcome("R4", False, "no stored preferences")
    return RuleOutcome("R4", True, "; ".join(notes), auto_decision=auto)


def r5_no_answer_default(inp: PolicyInput) -> RuleOutcome:
    ctx = inp.context
    if inp.stop.attempt_number >= 2:
        if not ctx.pickup_points:
            return RuleOutcome("R5", True, "attempt >= 2 but no pickup point configured")
        point = ctx.pickup_points[0]
        return RuleOutcome(
            "R5",
            True,
            f"attempt {inp.stop.attempt_number}: default is pickup point {point.name}",
            default_on_no_answer=Selection(
                code=OptionCode.PICKUP_POINT, params={"pickup_point_id": point.id}
            ),
        )
    if not ctx.redelivery_slots:
        return RuleOutcome("R5", True, "first attempt but no redelivery slot available")
    slot = ctx.redelivery_slots[0]
    return RuleOutcome(
        "R5",
        True,
        f"first attempt: default is redelivery ({slot.label})",
        default_on_no_answer=Selection(code=OptionCode.REDELIVERY, params={"slot_id": slot.id}),
    )


RULES = (r1_signature, r2_age_restricted, r3_high_value, r4_recipient_prefs, r5_no_answer_default)


def r6_neighbour(inp: PolicyInput, house_number: int) -> tuple[bool, str]:
    """Is this house on the recipient's street a valid neighbour? (same street is implied:
    the neighbour is identified by house number on the stop's street)."""
    own = inp.stop.house_number
    if house_number == own:
        return False, f"house {house_number} is the recipient's own address"
    if abs(house_number - own) > NEIGHBOUR_MAX_DISTANCE:
        return False, f"house {house_number} is more than {NEIGHBOUR_MAX_DISTANCE} from {own}"
    if house_number in inp.recipient.prefs.neighbour_blocklist:
        return False, f"house {house_number} is on the recipient's neighbour blocklist"
    return True, f"house {house_number} is within {NEIGHBOUR_MAX_DISTANCE} of {own}"
