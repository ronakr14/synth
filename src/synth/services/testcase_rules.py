"""Programmatic validation test cases: everything the field metadata states in a structured way.

Covers DATATYPE, DATAFORMAT, ALLOWED_VALUES, DATALENGTH (and the status fields, whose allowed values come from
patient_journey.txt) plus the few free-text ``rules`` notes that follow a fixed pattern. Notes that need real
language understanding are reported back (``note_cases`` returns ``needs_llm=True``) for a small LLM request.

Cases are ``(category, field, rule_violated, expected_result)``. ``rule_violated`` always quotes the test value
(``value '...'``) or, for long values, states the length and the repeated character, because the
``generate -tc validation`` step turns that text back into the concrete value.
"""
from __future__ import annotations

import difflib
import logging
import re
from typing import Any

log = logging.getLogger("synth.testcase")

__all__ = ["Case", "StatusInfo", "structured_cases", "note_cases", "DATAFORMAT_HINT"]

Case = tuple[str, str, str, str]  # category, field, rule_violated, expected_result

LITERAL_MAX = 30  # values up to this many characters are quoted; longer ones use the "N characters" wording
MUCH_LONGER = 100  # length of the "much longer than allowed" value


class StatusInfo:
    """Valid and foreign (other-pharmcode) status/substatus pairs for one file, taken from patient_journey.txt.

    Attributes:
        valid: ``(status, substatus)`` pairs whose pharmcode is ALL or the file's pharmcode.
        other: pairs that exist only for other pharmacies.
        status_field: Name of the status field in the file (used to name the partner in pair cases), or None.
    """

    def __init__(self, valid: list[tuple[str, str]], other: list[tuple[str, str]], status_field: str | None) -> None:
        self.valid = valid
        self.other = other
        self.status_field = status_field


DATAFORMAT_HINT = "yyyymmdd, yyyymmddhhmmss, '#####.##' style, 'N-Digit ZIP' / 'N-Digit number'"


# ---------------------------------------------------------------- helpers

def q(value: str) -> str:
    """Quote a test value for ``Rule_Violated``; the pipe character cannot appear in a column."""
    return "'" + value.replace("|", "/") + "'"


def val(ch: str, n: int) -> str:
    """Text for a value of ``n`` copies of ``ch``: quoted when short, otherwise the repeat wording."""
    if n <= LITERAL_MAX:
        return f"value {q(ch * n)}"
    return f"value of {n} characters ('{ch}' repeated {n} times)"


def parse_datatype(datatype: Any) -> tuple[str, int | None, int | None] | None:
    """``string(25)`` -> ("string", 25, None); ``decimal(3,2)`` -> ("decimal", 3, 2); None if unrecognised."""
    m = re.fullmatch(r"\s*(integer|decimal|string)\s*(?:\(\s*(\d+)\s*(?:,\s*(\d+))?\s*\))?\s*", str(datatype or ""), re.I)
    if not m:
        return None
    return m.group(1).lower(), int(m.group(2)) if m.group(2) else None, int(m.group(3)) if m.group(3) else None


def _digits(n: int) -> str:
    """``n`` digits cycling 1234567890."""
    return ("1234567890" * (n // 10 + 1))[:n]


# ---------------------------------------------------------------- dataformat

def _format_cases(fmt: str) -> tuple[str, list[tuple[str, str]], list[tuple[str, str]]] | None:
    """``(valid, passes, rejects)`` for a known dataformat, else None.

    ``passes`` are extra valid boundary ``(label, value)`` pairs, ``rejects`` the invalid ones.
    """
    f = fmt.strip().lower()
    if f == "yyyymmdd":
        return "20240115", [("leap day", "20240229"), ("end of month", "20231231"), ("start of month", "20240101")], [
            ("wrong separators", "2024-01-15"), ("wrong separators", "2024/01/15"),
            ("wrong order MMDDYYYY", "01152024"), ("wrong order DDMMYYYY", "15012024"),
            ("missing digit (7 digits)", "2024011"), ("extra digit (9 digits)", "202401155"),
            ("two-digit year (6 digits)", "240115"), ("timestamp instead of date", "20240115120000"),
            ("impossible month 13", "20241301"), ("impossible month 00", "20240015"),
            ("impossible day 32", "20240132"), ("impossible day 00", "20240100"),
            ("30 Feb", "20240230"), ("29 Feb in non-leap year", "20230229"), ("31 April", "20240431"),
            ("letters instead of digits", "ABCDEFGH"), ("leading space", " 20240115"),
        ]
    if f == "yyyymmddhhmmss":
        return "20240115123045", [("leap day", "20240229235959"), ("end of year", "20231231235959"),
                                  ("start of day", "20240101000000")], [
            ("date only (8 digits)", "20240115"), ("wrong separators", "2024-01-15 12:30:45"),
            ("missing digit (13 digits)", "2024011512304"), ("extra digit (15 digits)", "202401151230455"),
            ("impossible hour 25", "20240115250000"), ("impossible minute 60", "20240115126000"),
            ("impossible month 13", "20241301123045"), ("impossible day 32", "20240132123045"),
            ("30 Feb", "20240230123045"), ("29 Feb in non-leap year", "20230229123045"),
            ("letters instead of digits", "ABCDEFGHIJKLMN"), ("leading space", " 20240115123045"),
        ]
    m = re.fullmatch(r"(#+)\.(#+)", f)
    if m:
        a, b = len(m.group(1)), len(m.group(2))
        valid = _digits(a) + "." + _digits(b)
        return valid, [("zero value", "0" * a + "." + "0" * b)], [
            (f"too many integer digits ({a + 1})", _digits(a + 1) + "." + _digits(b)),
            (f"too many decimal places ({b + 1})", _digits(a) + "." + _digits(b + 1)),
            ("comma as decimal separator", _digits(a) + "," + _digits(b)),
            ("no decimal point", _digits(a + b)),
            ("two decimal points", _digits(a) + "." + _digits(b) + ".1"),
            ("letters instead of digits", "ABCDE." + "XY"),
        ]
    m = re.fullmatch(r"(\d+)-digit (zip|number)(?:;.*)?", f)
    if m:
        n, kind = int(m.group(1)), m.group(2)
        valid = ("0" + _digits(n))[:n]
        rejects = [
            (f"too short ({n - 1} digits)", _digits(n - 1)), (f"too long ({n + 1} digits)", _digits(n + 1)),
            ("letters instead of digits", "A" * n), ("embedded space", valid[:1] + " " + valid[2:]),
        ]
        if kind == "zip":
            rejects.append(("ZIP+4 format", _digits(n) + "-6789"))
        return valid, [("all zeros", "0" * n), ("leading zeros kept", valid)], rejects
    return None


def dataformat_cases(name: str, meta: dict[str, Any]) -> list[Case]:
    """DATAFORMAT cases for a field with ``dataformat``; none (and a warning) for a format this module doesn't know."""
    fmt = meta.get("dataformat")
    if not fmt:
        return []
    info = _format_cases(str(fmt))
    if info is None:
        log.warning("%s: dataformat %r is not recognised (known: %s); no DATAFORMAT cases", name, fmt, DATAFORMAT_HINT)
        return []
    valid, passes, rejects = info
    out: list[Case] = [("DATAFORMAT", name, f"dataformat {fmt}; valid value {q(valid)}", "PASS")]
    out += [("DATAFORMAT", name, f"dataformat {fmt}; {label} {q(v)}", "PASS") for label, v in passes]
    out += [("DATAFORMAT", name, f"dataformat {fmt}; {label}; value {q(v)}", "REJECT") for label, v in rejects]
    return out


# ---------------------------------------------------------------- datatype / datalength

def sample_value(meta: dict[str, Any], values: list[str] | None = None) -> str:
    """A value that satisfies every structured requirement of the field (used for PASS cases)."""
    parsed = parse_datatype(meta.get("datatype"))
    kind, n, s = parsed if parsed else ("string", None, None)
    allowed = values if values is not None else [str(v) for v in meta.get("allowed_values") or []]
    for v in allowed:
        if n is None or len(v) <= n:
            return v
    info = _format_cases(str(meta["dataformat"])) if meta.get("dataformat") else None
    if info:
        return info[0]
    if kind == "integer":
        return "1" if n is None else "1" * min(n, 3)
    if kind == "decimal":
        p, sc = n or 3, s or 0
        return ("1" * max(p - sc, 1)) + ("." + "1" * sc if sc else "")
    base = "Abc123"
    return base if n is None else base[:max(n, 1)]


def datatype_cases(name: str, meta: dict[str, Any], values: list[str] | None = None) -> list[Case]:
    """DATATYPE cases: invalid values for integer/decimal, and one valid value for every typed field."""
    parsed = parse_datatype(meta.get("datatype"))
    if parsed is None:
        if meta.get("datatype"):
            log.warning("%s: datatype %r is not recognised; no DATATYPE cases", name, meta["datatype"])
        return []
    kind, _, _ = parsed
    tag = f"datatype {meta['datatype']}"
    ok = sample_value(meta, values)
    out: list[Case] = [("DATATYPE", name, f"{tag}; valid value {q(ok)}", "PASS")]
    rejects: list[tuple[str, str]] = []
    if kind == "integer":
        rejects = [("letters", "ABC"), ("decimal number", "1.5"), ("special characters", "1@3"),
                   ("embedded space", "1 2"), ("thousands separator", "1,234"), ("text", "N/A")]
    elif kind == "decimal":
        rejects = [("letters", "ABC"), ("multiple decimal points", "1.2.3"), ("comma as decimal separator", "1,5"),
                   ("special characters", "1$5"), ("text", "N/A")]
    out += [("DATATYPE", name, f"{tag}; {label}; value {q(v)}", "REJECT") for label, v in rejects]
    return out


def datalength_cases(name: str, meta: dict[str, Any], restricted: bool = False) -> list[Case]:
    """DATALENGTH cases from the length in ``datatype`` (``string(25)``, ``integer(3)``, ``decimal(5,2)``).

    ``restricted``: the field only accepts certain values even though the metadata lists none (status fields).
    """
    parsed = parse_datatype(meta.get("datatype"))
    if parsed is None or parsed[1] is None:
        return []
    kind, n, s = parsed
    assert n is not None
    free = not restricted and not meta.get("dataformat") and not meta.get("allowed_values")  # arbitrary text is a valid value
    out: list[Case] = []
    if kind == "string":
        tag = f"datalength {n}"
        longer = MUCH_LONGER if n < MUCH_LONGER else n * 2
        ch = "A" if free else "1"
        out.append(("DATALENGTH", name, f"{tag}; {val(ch, n + 1)}", "REJECT"))
        out.append(("DATALENGTH", name, f"{tag}; much longer {val(ch, min(longer, 1000))}", "REJECT"))
        if free:
            out.append(("DATALENGTH", name, f"{tag}; exactly {val('A', n)}", "PASS"))
            out.append(("DATALENGTH", name, f"{tag}; 1 character value 'A'", "PASS"))
    elif kind == "integer":
        tag = f"datalength integer({n})"
        out.append(("DATALENGTH", name, f"{tag}; {n + 1} digits {q('1' * (n + 1))}", "REJECT"))
        out.append(("DATALENGTH", name, f"{tag}; exactly {n} digits {q('1' * n)}", "PASS"))
    elif kind == "decimal":
        sc = s or 0
        ip = max(n - sc, 0)
        tag = f"datalength decimal({n},{sc})"
        over_total = "1" * (ip + 1) + ("." + "1" * sc if sc else "")
        out.append(("DATALENGTH", name, f"{tag}; more than {n} total digits {q(over_total)}", "REJECT"))
        if sc:
            out.append(("DATALENGTH", name, f"{tag}; more than {sc} decimal places {q('1' * max(ip, 1) + '.' + '1' * (sc + 1))}", "REJECT"))
        exact = ("1" * max(ip, 1) if ip else "0") + ("." + "1" * sc if sc else "")
        out.append(("DATALENGTH", name, f"{tag}; exactly {n} digits and {sc} decimal places {q(exact)}", "PASS"))
    return out


# ---------------------------------------------------------------- allowed values

def _near_miss(value: str, taken: set[str]) -> str | None:
    """A value that looks like ``value`` but is not in ``taken`` (lower-cased set); None if none can be built."""
    cands: list[str] = []
    if len(value) > 1:
        cands.append(value[:-1])
    for i in range(len(value) - 1):
        if value[i] != value[i + 1]:
            cands.append(value[:i] + value[i + 1] + value[i] + value[i + 2:])
            break
    cands.append(value + "X")
    return next((c for c in cands if c.casefold() not in taken and c.strip()), None)


def allowed_cases(
    name: str, meta: dict[str, Any], others: dict[str, list[str]], values: list[str] | None = None,
) -> list[Case]:
    """ALLOWED_VALUES cases: one PASS per value and the usual invalid variants.

    Args:
        name: Field name.
        meta: Field metadata.
        others: ``{other field name: its allowed values}`` for the "value from another field's list" case.
        values: Valid values to use instead of the metadata's (status fields).
    """
    vals = list(dict.fromkeys(str(v) for v in (values if values is not None else meta.get("allowed_values") or [])))
    if not vals:
        return []
    parsed = parse_datatype(meta.get("datatype"))
    limit = parsed[1] if parsed and parsed[0] == "string" else None
    taken = {v.casefold() for v in vals}
    out: list[Case] = []
    fits: list[str] = []
    for v in vals:
        if limit is not None and len(v) > limit:
            out.append(("ALLOWED_VALUES", name, f"listed value but {len(v)} chars exceeds datalength {limit}; value {q(v)}", "REJECT"))
        else:
            fits.append(v)
            out.append(("ALLOWED_VALUES", name, f"allowed_values; value {q(v)}", "PASS"))
    base = fits[0] if fits else vals[0]
    out.append(("ALLOWED_VALUES", name, "value not in list; value 'INVALID'", "REJECT"))
    for label, variant in (("case variant (lower case)", base.lower()), ("case variant (upper case)", base.upper())):
        if variant != base and variant not in vals:
            out.append(("ALLOWED_VALUES", name, f"{label}; value {q(variant)}", "REJECT"))
    out.append(("ALLOWED_VALUES", name, f"leading space; value {q(' ' + base)}", "REJECT"))
    out.append(("ALLOWED_VALUES", name, f"trailing space; value {q(base + ' ')}", "REJECT"))
    near = _near_miss(base, taken)
    if near:
        out.append(("ALLOWED_VALUES", name, f"near-miss value; value {q(near)}", "REJECT"))
    for other, ovals in others.items():
        pick = next((str(v) for v in ovals if str(v).casefold() not in taken), None)
        if pick:
            out.append(("ALLOWED_VALUES", name, f"value from another field's list ({other}); value {q(pick)}", "REJECT"))
            break
    return out


def status_cases(name: str, kind: str, info: StatusInfo) -> list[Case]:
    """Extra ALLOWED_VALUES cases for a status field: codes of other pharmacies, and mismatched pairs.

    ``kind`` is "status" or "substatus".
    """
    out: list[Case] = []
    idx = 0 if kind == "status" else 1
    valid_vals = {p[idx].casefold() for p in info.valid}
    foreign = [p[idx] for p in info.other if p[idx] and p[idx].casefold() not in valid_vals]
    if foreign:
        out.append(("ALLOWED_VALUES", name, f"valid code that exists only for another pharmcode, not in this file's list; value {q(foreign[0])}", "REJECT"))
    if kind == "substatus" and info.status_field:
        pairs = set(info.valid)
        statuses = list(dict.fromkeys(p[0] for p in info.valid))
        subs = list(dict.fromkeys(p[1] for p in info.valid))
        for st in statuses:
            sub = next((x for x in subs if (st, x) not in pairs), None)
            if sub:
                out.append((
                    "ALLOWED_VALUES", name,
                    f"valid substatus {q(sub)} paired with status {q(st)} in {info.status_field}, a combination not in patient_journey.txt; value {q(sub)}",
                    "REJECT",
                ))
                break
    return out


# ---------------------------------------------------------------- per-field entry point

def structured_cases(
    name: str, meta: dict[str, Any], others: dict[str, list[str]],
    status: StatusInfo | None = None, status_kind: str | None = None,
) -> list[Case]:
    """All structured cases for one field, in category order, without duplicates.

    Args:
        name: Field name.
        meta: Field metadata (datatype, dataformat, allowed_values, ...).
        others: Allowed values of the other fields (see ``allowed_cases``).
        status: Journey data when this is a status field (and it has pairs), else None.
        status_kind: "status" or "substatus" for status fields.
    """
    values: list[str] | None = None
    if status is not None and status_kind:
        idx = 0 if status_kind == "status" else 1
        values = list(dict.fromkeys(p[idx] for p in status.valid if p[idx]))
    cases = datatype_cases(name, meta, values) + dataformat_cases(name, meta) + allowed_cases(name, meta, others, values)
    if status is not None and status_kind:
        cases += status_cases(name, status_kind, status)
    cases += datalength_cases(name, meta, restricted=values is not None)
    seen: set[tuple[str, str]] = set()
    out: list[Case] = []
    for c in cases:
        key = (c[0], c[2].casefold())
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


# ---------------------------------------------------------------- free-text rules notes

_SKIP_NOTE = re.compile(
    r"^(from\b|will\b|ncpdp code|valid values are listed|y/n$|[a-z] = |defines\b|denotes\b|indicates\b|examples?\b|used in\b"
    r"|utilize\b|us state\b|variable based on|code indicating\b)"
    r"|comma\s+sep[ae]r|date provided may be|flag cr|not a validation",
    re.I,
)
_REQUIRED_WHEN = re.compile(r"^required\s+(?:when|if)\s+(.+?)(?:\s*=\s*|\s+is\s+)['\"]?([^'\";.]+?)['\"]?\s*(?:[.;].*)?$", re.I)
_NO_SPECIAL = re.compile(r"^no special characters\.?$", re.I)


def _resolve(ref: str, names: list[str]) -> str | None:
    """Exact (case-insensitive) match of ``ref`` in ``names``, else a very close spelling, else None."""
    low = {n.casefold(): n for n in names}
    if ref.casefold() in low:
        return low[ref.casefold()]
    close = difflib.get_close_matches(ref.casefold(), list(low), n=1, cutoff=0.85)
    if close:
        log.info("rule refers to %r; using field %r", ref, low[close[0]])
        return low[close[0]]
    return None


def note_cases(name: str, meta: dict[str, Any], fields: dict[str, dict[str, Any]]) -> tuple[list[Case], bool]:
    """CONDITIONAL_RULE cases for a field's free-text ``rules`` note.

    Returns:
        ``(cases, needs_llm)``. ``needs_llm`` is True when the note looks testable but isn't one of the
        patterns handled here.
    """
    note = meta.get("rules")
    if not isinstance(note, str) or not note.strip() or _SKIP_NOTE.search(note.strip()):
        return [], False
    note = note.strip()
    tag = f"note {q(note)}"
    m = _REQUIRED_WHEN.match(note)
    if m:
        cond = _resolve(m.group(1).strip(), list(fields))
        if cond is None:
            log.info("%s: rule %r names %r, which is not a field name; left to the LLM", name, note, m.group(1))
            return [], True
        want = m.group(2).strip()
        cmeta = fields[cond]
        calls = [str(v) for v in cmeta.get("allowed_values") or []]
        true_val = next((v for v in calls if v == want or v.split(" ", 1)[0] == want), want)
        false_val = next((v for v in calls if v != true_val and v.split(" ", 1)[0] != want), None)
        ok = sample_value(meta)
        out: list[Case] = [
            ("CONDITIONAL_RULE", name, f"{tag}; {cond} is {q(true_val)} and {name} is empty (value '')", "WARN"),
            ("CONDITIONAL_RULE", name, f"{tag}; {cond} is {q(true_val)} and {name} has value {q(ok)}", "PASS"),
        ]
        if false_val:
            out.append(("CONDITIONAL_RULE", name, f"{tag}; {cond} is {q(false_val)} (condition false) and {name} is empty (value '')", "PASS"))
        return out, False
    if _NO_SPECIAL.match(note):
        if meta.get("dataformat") or meta.get("allowed_values"):
            return [], False
        parsed = parse_datatype(meta.get("datatype"))
        n = parsed[1] if parsed and parsed[1] else 4
        return [
            ("CONDITIONAL_RULE", name, f"{tag}; contains special characters; value {q('#AB!'[:max(n, 1)])}", "WARN"),
            ("CONDITIONAL_RULE", name, f"{tag}; no special characters; value {q('AB12'[:max(n, 1)])}", "PASS"),
        ], False
    return [], True
