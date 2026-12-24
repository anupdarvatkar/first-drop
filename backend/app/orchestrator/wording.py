"""What the recipient is told about an outcome: the SMS (SPEC 5.4) and the line spoken if
the courier leaves while they are on the phone. Templates only, never model output, so the
facts (place, slot, neighbour) are exactly the validated selection."""

from datetime import date

from app.policy.models import OptionCode, PolicyInput, RedeliverySlot, Selection

# Outcomes the courier must carry out at the door; impossible once the courier has gone.
NEEDS_COURIER = {OptionCode.NEIGHBOUR, OptionCode.SAFE_PLACE}


def slot_text(slot: RedeliverySlot) -> str:
    """'Tuesday 5 January between 09:00 and 12:00'."""
    day = date.fromisoformat(slot.date)
    return f"{day:%A} {day.day} {day:%B} between {slot.start} and {slot.end}"


def outcome_summary(policy: PolicyInput, selection: Selection) -> str:
    """'your parcel from Bloom & Co was left with Sam at number 12' (no final full stop)."""
    p = selection.params
    parcel = f"your parcel from {policy.parcel.shop}"
    if selection.code == OptionCode.NEIGHBOUR:
        return (
            f"{parcel} was left with {p['neighbour_name']} at number {p['neighbour_house_number']}"
        )
    if selection.code == OptionCode.SAFE_PLACE:
        return f"{parcel} was left {p['location']}"
    if selection.code == OptionCode.PICKUP_POINT:
        point = next(pp for pp in policy.context.pickup_points if pp.id == p["pickup_point_id"])
        id_note = ". Please bring photo ID" if policy.parcel.age_restricted else ""
        return f"{parcel} is going to pickup point {point.name}, {point.address}{id_note}"
    if selection.code == OptionCode.REDELIVERY:
        slot = next(s for s in policy.context.redelivery_slots if s.id == p["slot_id"])
        return f"{parcel} will be redelivered on {slot_text(slot)}"
    return f"{parcel} is going back to our depot, and we'll be in touch"


def _sentence(text: str) -> str:
    return text[0].upper() + text[1:] + "."


def sms_body(policy: PolicyInput, selection: Selection, decided_by: str | None) -> str:
    """Short, no links, nothing to reply to (SPEC 5.4)."""
    summary = outcome_summary(policy, selection)
    if decided_by == "default":
        return f"FirstDrop: We couldn't reach you, so {summary}."
    if decided_by == "courier_gone":
        return f"FirstDrop: Your courier couldn't wait, so {summary}."
    return f"FirstDrop: {_sentence(summary)}"


def courier_gone_line(policy: PolicyInput, selection: Selection) -> str:
    """Told to a recipient still on the line when the courier has left."""
    return (
        "I'm sorry, your courier has had to move on, so "
        f"{outcome_summary(policy, selection)}. We'll text you the details."
    )
