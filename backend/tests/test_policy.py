"""Policy engine: every rule (R1-R6), D-015 decisions, and negative cases (SPEC 7)."""

from typing import Any

import pytest
from pydantic import ValidationError

from app.policy.engine import evaluate, validate_selection
from app.policy.models import (
    OptionCode,
    Parcel,
    PickupPoint,
    PolicyContext,
    PolicyInput,
    Recipient,
    RecipientPrefs,
    RedeliverySlot,
    Selection,
    Stop,
)

N, SP, PP, RD, DEPOT = (
    OptionCode.NEIGHBOUR,
    OptionCode.SAFE_PLACE,
    OptionCode.PICKUP_POINT,
    OptionCode.REDELIVERY,
    OptionCode.RETURN_TO_DEPOT,
)
POINTS = [
    PickupPoint(id="PP1", name="Kiosk", street="A", house_number=3, city="X", opening_hours="")
]
SLOTS = [
    RedeliverySlot(id="S-1", date="2027-01-05", start="09:00", end="13:00"),
    RedeliverySlot(id="S-2", date="2027-01-05", start="13:00", end="17:00"),
]


def make(
    *,
    signature: bool = False,
    age: bool = False,
    value: int = 50,
    attempt: int = 1,
    safe_place: str | None = None,
    blocklist: list[int] | None = None,
    points: list[PickupPoint] | None = None,
    slots: list[RedeliverySlot] | None = None,
) -> PolicyInput:
    return PolicyInput(
        parcel=Parcel(
            id="FD000014",
            shop="Bloom & Co",
            signature_required=signature,
            age_restricted=age,
            declared_value_eur=value,
        ),
        recipient=Recipient(
            id=1,
            name="Noor Bakker",
            prefs=RecipientPrefs(
                safe_place_allowed=safe_place is not None,
                safe_place_location=safe_place,
                neighbour_blocklist=blocklist or [],
            ),
        ),
        stop=Stop(
            id=1,
            driver_id="7",
            stop_number=14,
            street="Zilverbloemgracht",
            house_number=14,
            city="Amsterdam",
            attempt_number=attempt,
        ),
        context=PolicyContext(
            high_value_eur=500,
            pickup_points=POINTS if points is None else points,
            redelivery_slots=SLOTS if slots is None else slots,
        ),
    )


def codes(inp: PolicyInput) -> list[OptionCode]:
    return [o.code for o in evaluate(inp).allowed_options]


def applied(inp: PolicyInput) -> dict[str, bool]:
    return {t.rule: t.applied for t in evaluate(inp).trace if t.rule.startswith("R")}


def select(inp: PolicyInput, code: OptionCode, **params: Any) -> tuple[bool, str]:
    result = validate_selection(inp, Selection(code=code, params=params))
    return result.ok, result.reason


NEIGHBOUR_12 = {"neighbour_house_number": 12, "neighbour_name": "Sam"}


# ---------------------------------------------------------------- evaluate


def test_standard_parcel_offers_all_base_options() -> None:
    inp = make()
    assert codes(inp) == [N, SP, PP, RD]
    assert evaluate(inp).auto_decision is None
    assert applied(inp) == {"R1": False, "R2": False, "R3": False, "R4": False, "R5": True}


def test_r1_signature_removes_safe_place_and_conditions_neighbour() -> None:
    decision = evaluate(make(signature=True))
    assert [o.code for o in decision.allowed_options] == [N, PP, RD]
    assert decision.option(N).conditions == {"neighbour_signature": True}  # type: ignore[union-attr]


def test_r2_age_restricted_only_pickup_or_redelivery_with_id_check() -> None:
    decision = evaluate(make(age=True))
    assert [o.code for o in decision.allowed_options] == [PP, RD]
    assert decision.option(PP).conditions == {"id_check": True}  # type: ignore[union-attr]


@pytest.mark.parametrize("value", [500, 750])
def test_r3_high_value_only_pickup_or_redelivery(value: int) -> None:
    assert codes(make(value=value)) == [PP, RD]


def test_r3_just_below_threshold_is_not_high_value() -> None:
    assert codes(make(value=499)) == [N, SP, PP, RD]


def test_r2_and_r3_together_intersect() -> None:  # D-015 (3)
    inp = make(age=True, value=900, signature=True)
    assert codes(inp) == [PP, RD]
    assert applied(inp) == {"R1": True, "R2": True, "R3": True, "R4": False, "R5": True}


def test_r4_preauthorised_safe_place_auto_decides() -> None:  # S4
    decision = evaluate(make(safe_place="behind the blue garden gate"))
    assert decision.auto_decision == Selection(
        code=SP, params={"location": "behind the blue garden gate"}
    )


def test_r4_preauthorised_safe_place_blocked_by_signature() -> None:  # negative
    decision = evaluate(make(safe_place="porch", signature=True))
    assert decision.auto_decision is None
    assert any("not allowed" in t.effect for t in decision.trace if t.rule == "ENGINE")


@pytest.mark.parametrize("kwargs", [{"age": True}, {"value": 600}])
def test_r4_preauthorised_safe_place_blocked_by_r2_r3(kwargs: dict[str, Any]) -> None:
    assert evaluate(make(safe_place="porch", **kwargs)).auto_decision is None


def test_r4_only_safe_place_auto_decides_not_neighbours() -> None:  # D-015 (2)
    decision = evaluate(make(blocklist=[16]))
    assert decision.auto_decision is None
    assert applied(make(blocklist=[16]))["R4"] is True


def test_r5_first_attempt_defaults_to_first_redelivery_slot() -> None:
    assert evaluate(make()).default_on_no_answer == Selection(code=RD, params={"slot_id": "S-1"})


def test_r5_second_attempt_defaults_to_pickup_point() -> None:  # S3
    default = evaluate(make(attempt=2)).default_on_no_answer
    assert default == Selection(code=PP, params={"pickup_point_id": "PP1"})


def test_r5_falls_back_to_depot_without_slots_or_points() -> None:  # D-015 (1)
    assert evaluate(make(slots=[])).default_on_no_answer.code == DEPOT
    assert evaluate(make(attempt=2, points=[])).default_on_no_answer.code == DEPOT


def test_depot_and_wait_are_never_offered() -> None:  # D-015 (1)
    for inp in (make(), make(age=True), make(signature=True), make(value=900)):
        assert DEPOT not in codes(inp) and OptionCode.WAIT not in codes(inp)


def test_every_evaluation_has_a_full_trace() -> None:
    rules_seen = [t.rule for t in evaluate(make()).trace]
    assert rules_seen[:5] == ["R1", "R2", "R3", "R4", "R5"]


# ---------------------------------------------------------------- validate_selection


def test_s1_neighbour_at_12_accepted_and_normalised() -> None:
    result = validate_selection(
        make(),
        Selection(code=N, params={"neighbour_house_number": "12", "neighbour_name": " Sam "}),
    )
    assert result.ok
    assert result.selection == Selection(code=N, params=NEIGHBOUR_12)
    assert [t.rule for t in result.trace][-2:] == ["R6", "VALIDATE"]


def test_unknown_params_are_dropped() -> None:
    result = validate_selection(
        make(), Selection(code=RD, params={"slot_id": "S-2", "phone": "+1"})
    )
    assert result.ok and result.selection.params == {"slot_id": "S-2"}  # type: ignore[union-attr]


def test_s2_safe_place_rejected_for_signature_parcel() -> None:  # S2 guardrail
    ok, reason = select(make(signature=True), SP, location="at the door")
    assert not ok and "SAFE_PLACE is not allowed" in reason


def test_neighbour_allowed_for_signature_parcel() -> None:
    assert select(make(signature=True), N, **NEIGHBOUR_12)[0]


@pytest.mark.parametrize("code", [N, SP])
def test_age_and_high_value_reject_neighbour_and_safe_place(code: OptionCode) -> None:
    params = NEIGHBOUR_12 if code == N else {"location": "porch"}
    assert not select(make(age=True), code, **params)[0]
    assert not select(make(value=600), code, **params)[0]


@pytest.mark.parametrize(
    ("house", "fragment"),
    [
        (25, "more than 10"),  # 11 away
        (3, "more than 10"),
        (14, "own address"),
        (16, "blocklist"),
    ],
)
def test_r6_rejects_bad_neighbours(house: int, fragment: str) -> None:
    ok, reason = select(make(blocklist=[16]), N, neighbour_house_number=house, neighbour_name="X")
    assert not ok and fragment in reason


@pytest.mark.parametrize("house", [4, 24, 13, 15])
def test_r6_accepts_edges_of_range(house: int) -> None:
    assert select(make(), N, neighbour_house_number=house, neighbour_name="X")[0]


@pytest.mark.parametrize(
    "params",
    [
        {"neighbour_name": "Sam"},  # no house
        {"neighbour_house_number": "twelve", "neighbour_name": "Sam"},
        {"neighbour_house_number": 12},  # no name
        {"neighbour_house_number": 12, "neighbour_name": "   "},
    ],
)
def test_neighbour_missing_or_bad_params(params: dict[str, Any]) -> None:
    assert not select(make(), N, **params)[0]


def test_safe_place_needs_a_sane_location() -> None:
    assert not select(make(), SP)[0]
    assert not select(make(), SP, location="")[0]
    assert not select(make(), SP, location="x" * 101)[0]
    assert select(make(), SP, location="behind the bins")[0]


def test_pickup_point_and_slot_must_exist() -> None:
    assert select(make(), PP, pickup_point_id="PP1")[0]
    assert not select(make(), PP, pickup_point_id="PP9")[0]
    assert not select(make(), PP)[0]
    assert select(make(), RD, slot_id="S-2")[0]
    assert not select(make(), RD, slot_id="S-99")[0]


@pytest.mark.parametrize("code", [DEPOT, OptionCode.WAIT])
def test_fallback_and_stretch_codes_cannot_be_selected(code: OptionCode) -> None:
    assert not select(make(), code)[0]


def test_made_up_option_code_is_rejected_by_the_model() -> None:
    with pytest.raises(ValidationError):
        Selection(code="LEAVE_IN_CAR", params={})  # type: ignore[arg-type]


def test_rejections_are_traced() -> None:
    result = validate_selection(make(signature=True), Selection(code=SP, params={"location": "x"}))
    assert result.trace[-1].rule == "VALIDATE" and not result.ok
