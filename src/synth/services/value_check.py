"""Does a value satisfy its field's metadata (datatype length/precision, dataformat, allowed_values)?"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from synth.services.testcase_rules import parse_datatype

__all__ = ["violation"]

_DATES = {"yyyymmdd": "%Y%m%d", "yyyymmddhhmmss": "%Y%m%d%H%M%S"}


def violation(value: str, attrs: dict[str, Any], check_allowed: bool = True) -> str | None:
    """Why ``value`` breaks the field's metadata, or None when it is fine. Blank is always fine.

    An allowed value may be given as the full text or as the code before `` - ``. Unknown dataformats are not checked.
    """
    if not value:
        return None
    allowed = [str(v).strip() for v in attrs.get("allowed_values") or []] if check_allowed else []
    if allowed and value not in {*allowed, *(v.split(" - ", 1)[0].strip() for v in allowed)}:
        return f"not one of the allowed values: {'; '.join(allowed)}"
    parsed = parse_datatype(attrs.get("datatype"))
    if parsed:
        kind, n, s = parsed
        if kind == "string" and n and len(value) > n:
            return f"longer than {n} characters"
        if kind == "integer" and not (re.fullmatch(r"\d+", value) and (not n or len(value) <= n)):
            return f"not an integer of at most {n} digits"
        if kind == "decimal":
            m = re.fullmatch(r"(\d+)(?:\.(\d+))?", value)
            if not m or (n and (len(m[1].lstrip("0")) > n - (s or 0) or len(m[2] or "") > (s or 0))):
                return f"not a decimal({n},{s})"
    fmt = str(attrs.get("dataformat") or "").strip().lower()
    if fmt in _DATES:
        try:
            if len(value) != len(fmt):
                raise ValueError
            datetime.strptime(value, _DATES[fmt])
        except ValueError:
            return f"not a date in format {fmt}"
    m = re.fullmatch(r"(#+)\.(#+)", fmt)
    if m and not re.fullmatch(rf"\d{{1,{len(m[1])}}}(\.\d{{1,{len(m[2])}}})?", value):
        return f"not in format {fmt}"
    m = re.fullmatch(r"(\d+)-digit (?:zip|number)(?:;.*)?", fmt)
    if m and not re.fullmatch(rf"\d{{{m[1]}}}", value):
        return f"not exactly {m[1]} digits"
    return None
