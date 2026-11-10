"""PII masking for dashboard APIs, logs and telemetry. Pure functions, never mutate input."""
from __future__ import annotations

import re
from typing import Any

# key name -> (rule, n). "last": keep last n chars; "first": keep first n chars + "***".
# narrative, loss_place and vehicle_location are intentionally unmasked (admin view needs them).
PII_RULES: dict[str, tuple[str, int]] = {
    "caller_phone": ("last", 4),
    "phone": ("last", 4),
    "driver_licence": ("last", 4),
    "policy_number": ("last", 4),
    "vehicle_registration": ("last", 4),
    "fir_number": ("last", 3),
    "caller_name": ("first", 1),
    "driver_name": ("first", 1),
}


def mask_value(field: str, value: Any) -> Any:
    rule = PII_RULES.get(field)
    if rule is None or not isinstance(value, str) or value == "":
        return value
    kind, n = rule
    if kind == "first":
        return value[:n] + "***"
    if len(value) <= n:
        return "*" * len(value)
    return "*" * (len(value) - n) + value[-n:]


def mask_pii_fields(data: Any) -> Any:
    """Return a copy of data with PII masked, recursing into dicts and lists."""
    if isinstance(data, dict):
        return {
            k: mask_value(k, v) if isinstance(k, str) and not isinstance(v, (dict, list))
            else mask_pii_fields(v)
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [mask_pii_fields(v) for v in data]
    return data


# Free-text lookalikes of the PII above, for labels that must never carry PII
# (dashboard: model names, scenario ids). Deliberately broad: a false positive
# only hides a label.
_LOOKALIKES = (
    re.compile(r"IN[\s\-]*AUTO[\s\-]*\d+", re.IGNORECASE),                      # policy number
    re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9](?:[\s-]?\d){9}(?!\d)"),           # Indian mobile
    re.compile(r"[A-Za-z]{2}[\s-]?\d{2}[\s-]?\d{11}"),                          # driving licence
    re.compile(r"(?<![A-Za-z])[A-Za-z]{2}[\s-]?\d{1,2}[\s-]?[A-Za-z]{1,3}[\s-]?\d{4}(?!\d)"),  # plate
)


def looks_like_pii(text: Any) -> bool:
    """True when `text` contains a policy, phone, licence or plate lookalike."""
    return isinstance(text, str) and any(rx.search(text) for rx in _LOOKALIKES)
