"""Claim domain model. No I/O and no logging (fields hold PII)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, fields
from datetime import date
from enum import Enum


class LossType(str, Enum):
    OWN_DAMAGE = "own_damage"
    THEFT = "theft"
    THIRD_PARTY_PROPERTY = "third_party_property"
    THIRD_PARTY_INJURY = "third_party_injury"
    FIRE = "fire"
    FLOOD = "flood"
    GLASS = "glass"


# Order in which fields are collected on the call. fir_number is conditional
# (see FIR_LOSS_TYPES). garage_preference is optional and not listed.
REQUIRED_ORDER: tuple[str, ...] = (
    "policy_number",
    "vehicle_registration",
    "caller_name",
    "caller_phone",
    "loss_type",
    "loss_date",
    "loss_time",
    "loss_place",
    "narrative",
    "driver_name",
    "driver_licence",
    "driver_is_insured",
    "injuries",
    "police_informed",
    "fir_number",
    "drivable",
    "vehicle_location",
)

# Any one of these identifies the policyholder; once one is known the other two are not required.
IDENTITY_FIELDS: tuple[str, ...] = ("policy_number", "vehicle_registration", "caller_phone")

# Asked once, but the caller may skip them: a claim is logged without them and the surveyor collects
# them later. (fir_number is only asked for the loss types in FIR_LOSS_TYPES.)
OPTIONAL_FIELDS: tuple[str, ...] = ("driver_name", "driver_licence", "driver_is_insured", "fir_number")

FIR_LOSS_TYPES = frozenset({LossType.THEFT, LossType.THIRD_PARTY_INJURY})


def _filled(v: object) -> bool:
    return v is not None and not (isinstance(v, str) and not v.strip())


@dataclass
class ClaimDraft:
    policy_number: str | None = None
    vehicle_registration: str | None = None
    caller_name: str | None = None
    caller_phone: str | None = None
    loss_type: LossType | None = None
    loss_date: str | None = None  # ISO date
    loss_time: str | None = None
    loss_place: str | None = None
    narrative: str | None = None
    driver_name: str | None = None
    driver_licence: str | None = None
    driver_is_insured: bool | None = None
    injuries: bool | None = None
    police_informed: bool | None = None
    fir_number: str | None = None
    drivable: bool | None = None
    vehicle_location: str | None = None
    garage_preference: str | None = None

    def has_identity(self) -> bool:
        return any(_filled(getattr(self, n)) for n in IDENTITY_FIELDS)

    def missing_fields(self) -> list[str]:
        out = []
        identified = self.has_identity()
        for name in REQUIRED_ORDER:
            if identified and name in IDENTITY_FIELDS:
                continue
            if name in OPTIONAL_FIELDS:
                continue
            if not _filled(getattr(self, name)):
                out.append(name)
        return out

    def optional_gaps(self) -> list[str]:
        """Optional details not given yet (FIR number only counts for theft and third-party injury)."""
        return [n for n in REQUIRED_ORDER
                if n in OPTIONAL_FIELDS
                and not (n == "fir_number" and self.loss_type not in FIR_LOSS_TYPES)
                and not _filled(getattr(self, n))]

    def to_dict(self) -> dict:
        d = {}
        for f in fields(self):
            v = getattr(self, f.name)
            d[f.name] = v.value if isinstance(v, Enum) else v
        return d


@dataclass
class CallbackRequest:
    reason: str
    preferred_window: str
    phone: str
    language: str = "en"
    call_id: str | None = None
    claim_snapshot: dict = field(default_factory=dict)


def _norm_reg(reg: str) -> str:
    return re.sub(r"[\s-]", "", reg).upper()


@dataclass(frozen=True)
class Policy:
    policy_number: str
    holder_name: str
    vehicle_registration: str
    start_date: date
    end_date: date
    status: str  # "active" | "expired"
    phone: str = ""  # the holder's 10 digit mobile number

    def covers(self, on: date, vehicle_registration: str) -> tuple[bool, str | None]:
        if self.status != "active":
            return False, "the policy has expired"
        if not (self.start_date <= on <= self.end_date):
            return False, "the loss date is outside the policy period"
        if _norm_reg(vehicle_registration) != _norm_reg(self.vehicle_registration):
            return False, "the vehicle does not match the policy"
        return True, None
