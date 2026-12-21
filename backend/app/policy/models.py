"""Domain models shared by the policy engine, the database layer and the agents (SPEC 7, 10).

Pure data: no I/O. The database layer (app/db.py) maps rows into these models.
"""

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class OptionCode(StrEnum):
    NEIGHBOUR = "NEIGHBOUR"
    SAFE_PLACE = "SAFE_PLACE"
    PICKUP_POINT = "PICKUP_POINT"
    REDELIVERY = "REDELIVERY"
    WAIT = "WAIT"  # stretch: never produced in the MVP
    RETURN_TO_DEPOT = "RETURN_TO_DEPOT"  # fallback only, never offered (D-015)


class Parcel(BaseModel):
    id: str  # tracking number
    shop: str
    signature_required: bool = False
    age_restricted: bool = False
    declared_value_eur: int = 0

    @property
    def tracking_last4(self) -> str:
        return self.id[-4:]


class RecipientPrefs(BaseModel):
    safe_place_allowed: bool = False
    safe_place_location: str | None = None
    neighbour_blocklist: list[int] = Field(default_factory=list)  # house numbers


class Recipient(BaseModel):
    id: int
    name: str
    phone: str | None = None  # None in seed data: the demo number comes from settings
    prefs: RecipientPrefs = Field(default_factory=RecipientPrefs)

    @property
    def first_name(self) -> str:
        return self.name.split()[0]


class Stop(BaseModel):
    id: int
    driver_id: str
    stop_number: int
    street: str
    house_number: int
    city: str
    attempt_number: int = 1

    @property
    def address(self) -> str:
        return f"{self.street} {self.house_number}, {self.city}"


class PickupPoint(BaseModel):
    id: str
    name: str
    street: str
    house_number: int
    city: str
    opening_hours: str

    @property
    def address(self) -> str:
        return f"{self.street} {self.house_number}, {self.city}"


class RedeliverySlot(BaseModel):
    id: str
    date: str  # ISO date
    start: str  # HH:MM
    end: str

    @property
    def label(self) -> str:
        return f"{self.date} {self.start}-{self.end}"


class PolicyContext(BaseModel):
    """Everything besides parcel/recipient/stop that the rules may look at."""

    high_value_eur: int = 500
    pickup_points: list[PickupPoint] = Field(default_factory=list)
    redelivery_slots: list[RedeliverySlot] = Field(default_factory=list)


class PolicyInput(BaseModel):
    parcel: Parcel
    recipient: Recipient
    stop: Stop
    context: PolicyContext = Field(default_factory=PolicyContext)


class AllowedOption(BaseModel):
    code: OptionCode
    label: str
    params_required: list[str] = Field(default_factory=list)
    reason: str = ""
    conditions: dict[str, Any] = Field(default_factory=dict)  # e.g. neighbour_signature


class Selection(BaseModel):
    code: OptionCode
    params: dict[str, Any] = Field(default_factory=dict)


class RuleTrace(BaseModel):
    rule: str  # e.g. "R1"
    applied: bool
    effect: str


class PolicyDecision(BaseModel):
    allowed_options: list[AllowedOption]
    default_on_no_answer: Selection
    auto_decision: Selection | None = None
    trace: list[RuleTrace]

    def option(self, code: OptionCode) -> AllowedOption | None:
        return next((o for o in self.allowed_options if o.code == code), None)


class ValidationResult(BaseModel):
    ok: bool
    reason: str
    selection: Selection | None = None  # normalised params when ok
    trace: list[RuleTrace]
