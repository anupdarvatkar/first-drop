"""Policy engine (SPEC 7): combines the rules in rules.py. Pure: no I/O.

`evaluate` lists what may be offered; `validate_selection` re-runs the rules on a concrete
choice and rejects anything not allowed. The LLM's tool call is never trusted.
"""

from typing import Any

from app.policy import rules
from app.policy.models import (
    AllowedOption,
    OptionCode,
    PolicyDecision,
    PolicyInput,
    RuleTrace,
    Selection,
    ValidationResult,
)

DEPOT = Selection(code=OptionCode.RETURN_TO_DEPOT)


def evaluate(inp: PolicyInput) -> PolicyDecision:
    outcomes = [rule(inp) for rule in rules.RULES]
    trace = [RuleTrace(rule=o.rule, applied=o.applied, effect=o.effect) for o in outcomes]

    allowed = set(rules.BASE_OPTIONS)
    for o in outcomes:
        allowed -= o.remove
        if o.allow_only is not None:
            allowed &= o.allow_only  # D-015: intersection

    options = []
    for code in rules.BASE_OPTIONS:  # stable order
        if code not in allowed:
            continue
        conditions: dict[str, Any] = {}
        reasons = []
        for o in outcomes:
            if code in o.conditions:
                conditions.update(o.conditions[code])
                reasons.append(o.effect)
        options.append(
            AllowedOption(
                code=code,
                label=rules.LABELS[code],
                params_required=list(rules.PARAMS_REQUIRED[code]),
                reason="; ".join(reasons) or "allowed",
                conditions=conditions,
            )
        )

    default = next((o.default_on_no_answer for o in outcomes if o.default_on_no_answer), None)
    if default is None or default.code not in allowed:
        trace.append(
            RuleTrace(rule="ENGINE", applied=True, effect="no-answer default: return to depot")
        )
        default = DEPOT

    auto = next((o.auto_decision for o in outcomes if o.auto_decision), None)
    if auto is not None and auto.code not in allowed:
        trace.append(
            RuleTrace(
                rule="ENGINE",
                applied=True,
                effect=f"pre-authorised {auto.code.value} not allowed for this parcel",
            )
        )
        auto = None

    return PolicyDecision(
        allowed_options=options, default_on_no_answer=default, auto_decision=auto, trace=trace
    )


def _reject(reason: str, trace: list[RuleTrace]) -> ValidationResult:
    return ValidationResult(
        ok=False,
        reason=reason,
        trace=[*trace, RuleTrace(rule="VALIDATE", applied=True, effect=reason)],
    )


def _text(params: dict[str, Any], key: str) -> str:
    value = params.get(key)
    return value.strip() if isinstance(value, str) else ""


def validate_selection(inp: PolicyInput, selection: Selection) -> ValidationResult:
    """Re-run the rules and check the chosen option and its parameters."""
    decision = evaluate(inp)
    trace = decision.trace
    if decision.option(selection.code) is None:
        return _reject(f"{selection.code.value} is not allowed for this parcel", trace)

    p = selection.params
    clean: dict[str, Any]
    if selection.code == OptionCode.NEIGHBOUR:
        try:
            house = int(p.get("neighbour_house_number"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return _reject("neighbour_house_number must be a house number", trace)
        name = _text(p, "neighbour_name")
        if not name:
            return _reject("neighbour_name is required", trace)
        ok, effect = rules.r6_neighbour(inp, house)
        trace = [*trace, RuleTrace(rule="R6", applied=True, effect=effect)]
        if not ok:
            return _reject(effect, trace)
        clean = {"neighbour_house_number": house, "neighbour_name": name}
    elif selection.code == OptionCode.SAFE_PLACE:
        location = _text(p, "location")
        if not location:
            return _reject("location is required", trace)
        if len(location) > rules.SAFE_PLACE_MAX_LEN:
            return _reject("location is too long", trace)
        clean = {"location": location}
    elif selection.code == OptionCode.PICKUP_POINT:
        point_id = _text(p, "pickup_point_id")
        if point_id not in {pp.id for pp in inp.context.pickup_points}:
            return _reject(f"unknown pickup point {point_id!r}", trace)
        clean = {"pickup_point_id": point_id}
    elif selection.code == OptionCode.REDELIVERY:
        slot_id = _text(p, "slot_id")
        if slot_id not in {s.id for s in inp.context.redelivery_slots}:
            return _reject(f"unknown redelivery slot {slot_id!r}", trace)
        clean = {"slot_id": slot_id}
    else:  # pragma: no cover - evaluate() never offers other codes
        return _reject(f"{selection.code.value} cannot be selected", trace)

    return ValidationResult(
        ok=True,
        reason="allowed",
        selection=Selection(code=selection.code, params=clean),
        trace=[*trace, RuleTrace(rule="VALIDATE", applied=True, effect="accepted")],
    )
