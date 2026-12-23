"""Synthetic values for context-less filetypes (chargebacks, factory), driven by the field metadata.

Only used when a field is unmapped (or mapped but blank and required): values come from ``allowed_values``,
``datatype``, ``datalength`` and ``dataformat``. Every value is cut to a numeric ``datalength``.
"""
from __future__ import annotations

import logging
import random
import re
import string
from datetime import datetime, timedelta
from typing import Any

from synth.services.generate_master import DATE_FORMATS

log = logging.getLogger("synth.generate")

_ALNUM = string.ascii_uppercase + string.digits
_DEC_RE = re.compile(r"^\(?\s*(\d+)\s*,\s*(\d+)\s*\)?$")
MAX_DIGITS = 9  # keep generated numbers small even when the metadata allows 38 digits
MAX_INT_DIGITS_DECIMAL = 3
DATE_WINDOW_DAYS = 90


def is_required(name: str, attrs: dict[str, Any]) -> bool:
    """True when a rule of the field says it is not null (``{then: {field: <self>, op: not_null}}``, no ``when``)."""
    for rule in attrs.get("rules") or []:
        cond = rule.get("then")
        if "when" not in rule and isinstance(cond, dict) and cond.get("op") == "not_null" and cond.get("field") == name:
            return True
    return False


def _length(attrs: dict[str, Any]) -> int | None:
    """Numeric ``datalength`` or None (blank or a ``(p,s)`` string)."""
    n = attrs.get("datalength")
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else None


def _date(name: str, attrs: dict[str, Any], rng: random.Random, now: datetime) -> str:
    """Random recent date in the field's ``dataformat`` (yyyymmdd when it has none)."""
    fmt = DATE_FORMATS.get(str(attrs.get("dataformat") or "").strip().lower(), "%Y%m%d")
    return (now - timedelta(days=rng.randint(0, DATE_WINDOW_DAYS), seconds=rng.randint(0, 86399))).strftime(fmt)


def synth_value(name: str, attrs: dict[str, Any], rng: random.Random, now: datetime) -> str:
    """One generated value for a field, from allowed_values, then datatype / datalength / dataformat."""
    allowed = attrs.get("allowed_values") or []
    if allowed:
        return str(rng.choice(allowed))
    key = name.casefold()
    datatype = attrs.get("datatype")
    length = _length(attrs)
    if attrs.get("dataformat") or ("date" in key and datatype == "string"):
        return _date(name, attrs, rng, now)
    if datatype == "integer":
        digits = min(length or MAX_DIGITS, MAX_DIGITS)
        return str(rng.randint(10 ** (digits - 1) if digits > 1 else 1, 10**digits - 1))
    if datatype == "decimal":
        match = _DEC_RE.match(str(attrs.get("datalength") or ""))
        precision, scale = (int(match.group(1)), int(match.group(2))) if match else (12, 2)
        int_digits = max(1, min(precision - scale, MAX_INT_DIGITS_DECIMAL))
        return f"{rng.uniform(1, 10**int_digits - 1):.{scale}f}"
    if key in ("unique", "unique id"):
        return f"{rng.getrandbits(64):016x}"
    size = min(length or 8, 10)
    return "".join(rng.choice(_ALNUM) for _ in range(size))


def finish_value(
    name: str,
    attrs: dict[str, Any],
    entity: str | None,
    value: str,
    rng: random.Random,
    now: datetime,
    truncated: dict[str, int],
) -> str:
    """Fill an unmapped (or required-but-blank) field, then cut to ``datalength``; counts cuts per field."""
    if not value and (entity is None or is_required(name, attrs)):
        value = synth_value(name, attrs, rng, now)
    length = _length(attrs)
    if length is not None and len(value) > length:
        value = value[:length]
        truncated[name] = truncated.get(name, 0) + 1
    return value


def log_truncations(truncated: dict[str, int]) -> None:
    """One warning per field whose values were cut to ``datalength``."""
    for name, count in truncated.items():
        log.warning("Field '%s': %d value(s) truncated to datalength", name, count)
