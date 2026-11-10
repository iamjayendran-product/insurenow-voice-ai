"""PII masking for dashboard APIs, logs and telemetry. Pure functions, never mutate input."""
from __future__ import annotations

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
