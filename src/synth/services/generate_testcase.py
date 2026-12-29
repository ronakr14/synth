"""Turn validation test cases into data rows for ``generate -tc validation``.

Each test case becomes one row: a valid base row (from the normal generate pipeline) with the tested field(s)
overwritten. The values are read from the case text in code when it matches a ``testcase_rules`` template exactly;
only the remaining cases (mostly the free-form conditional rules written by the LLM) are sent to the LLM.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from synth.services.generate_master import GenerateError
from synth.utils.llm import LazyLLM, LLMClient, LLMConfigError, LLMError

log = logging.getLogger("synth.generate")

__all__ = ["VALUE_SPEC", "read_cases", "parse_case_values", "case_values", "resolve_values", "build_rows", "build_map"]

VALUE_SPEC = Path("master_files") / "testcases" / "validation_data.txt"
HEADER = ["TCID", "Category", "Field", "Rule_Violated", "Expected_Result"]
BATCH_CASES = 20  # test cases per LLM request
MAX_REPEAT = 1000

Case = tuple[str, str, str, str, str]  # tcid, category, field, rule_violated, expected_result


def read_cases(path: Path) -> list[Case]:
    """Parse a ``<label>_validation.txt`` test case file.

    Raises:
        GenerateError: If the file is missing, unreadable, has a wrong header/row, or has no cases.
    """
    if not path.is_file():
        raise GenerateError(f"Test case file not found: {path}. Run 'testcase' first.")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise GenerateError(f"Cannot read {path}: {exc}") from exc
    if not lines or [p.strip() for p in lines[0].split("|")] != HEADER:
        raise GenerateError(f"{path}: first line must be {'|'.join(HEADER)}")
    cases: list[Case] = []
    seen: set[str] = set()
    for n, raw in enumerate(lines[1:], start=2):
        if not raw.strip():
            continue
        parts = [p.strip() for p in raw.split("|")]
        if len(parts) != 5 or not parts[0]:
            raise GenerateError(f"{path} line {n}: expected 5 columns, got {len(parts)}: {raw[:80]!r}")
        if parts[0] in seen:
            raise GenerateError(f"{path} line {n}: duplicate TCID {parts[0]}")
        seen.add(parts[0])
        cases.append((parts[0], parts[1], parts[2], parts[3], parts[4]))
    if not cases:
        raise GenerateError(f"{path} has no test cases")
    return cases


def _expand(spec: Any, where: str) -> str:
    """One value spec (literal string or ``{"repeat": s, "count": n}``) -> the value; ValueError if unusable."""
    if isinstance(spec, str):
        value = spec
    elif isinstance(spec, dict) and set(spec) == {"repeat", "count"}:
        rep, count = spec["repeat"], spec["count"]
        if not isinstance(rep, str) or not rep:
            raise ValueError(f"{where}: 'repeat' must be a non-empty string")
        if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= MAX_REPEAT:
            raise ValueError(f"{where}: 'count' must be an integer from 1 to {MAX_REPEAT}")
        value = rep * count
    else:
        raise ValueError(f"{where}: value must be a string or {{repeat, count}}, got {spec!r}")
    if "|" in value or "\n" in value or "\r" in value:
        raise ValueError(f"{where}: value contains a pipe or line break")
    return value


def _parse_values(text: str, tcids: list[str], field_names: list[str]) -> dict[str, dict[str, str]]:
    """Parse one LLM reply into ``{tcid: {field: value}}``. Raises ValueError (=> LLM retry) on any problem."""
    body = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text.strip())
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ValueError(f"reply is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("reply must be a JSON object keyed by TCID")
    known = {f.casefold(): f for f in field_names}
    result: dict[str, dict[str, str]] = {}
    for tcid in tcids:
        entry = data.get(tcid)
        if not isinstance(entry, dict) or not entry:
            raise ValueError(f"{tcid}: missing or empty field map")
        values: dict[str, str] = {}
        for name, spec in entry.items():
            exact = known.get(str(name).casefold())
            if exact is None:
                raise ValueError(f"{tcid}: field {name!r} is not in the metadata")
            values[exact] = _expand(spec, f"{tcid}/{exact}")
        result[tcid] = values
    return result


def _build_prompt(batch: list[Case], fields: dict[str, dict[str, Any]], n: int, total: int) -> str:
    """User prompt for one batch: the cases plus the metadata of every field they mention (and all names)."""
    wanted = {c[2].casefold() for c in batch}
    meta = {
        name: {k: v for k, v in attrs.items() if k not in ("source_rows", "position", "master_field", "instance", "mapping_note")}
        for name, attrs in fields.items()
        if name.casefold() in wanted
    }
    return "\n\n".join([
        f"Batch {n} of {total}. Return the JSON object for exactly these test cases.",
        "All field names in the file: " + json.dumps(list(fields), ensure_ascii=False),
        "Metadata of the tested fields:\n" + json.dumps(meta, ensure_ascii=False, default=str, indent=1),
        "Test cases (" + "|".join(HEADER) + "):\n" + "\n".join("|".join(c) for c in batch),
    ])


def resolve_values(cases: list[Case], fields: dict[str, dict[str, Any]], llm: LLMClient) -> dict[str, dict[str, str]]:
    """Ask the LLM for the concrete value(s) of every case, in batches. Returns ``{tcid: {field: value}}``.

    Raises:
        GenerateError: If a batch fails after the LLM client's retries.
    """
    try:
        spec = VALUE_SPEC.read_text(encoding="utf-8")
    except OSError as exc:
        raise GenerateError(f"Cannot read test data spec {VALUE_SPEC}: {exc}") from exc
    names = list(fields)
    batches = [cases[i:i + BATCH_CASES] for i in range(0, len(cases), BATCH_CASES)]
    values: dict[str, dict[str, str]] = {}
    for n, batch in enumerate(batches, start=1):
        tcids = [c[0] for c in batch]
        try:
            got = llm.complete(spec, _build_prompt(batch, fields, n, len(batches)), lambda t, ids=tcids: _parse_values(t, ids, names))
        except LLMError as exc:
            raise GenerateError(f"test data batch {n}/{len(batches)} ({tcids[0]}..{tcids[-1]}) failed: {exc}") from exc
        log.info("Test data batch %d/%d: %d case(s)", n, len(batches), len(got))
        values.update(got)
    return values


# ---------------------------------------------------------------- programmatic values
# Full-match templates of the Rule_Violated texts built in testcase_rules. Anything else is left to the LLM.
_QUOTED = r"'(?P<v>.*)'"
_REPEATED = r"value of (?P<n>\d+) characters \('(?P<c>.)' repeated (?P=n) times\)"
_PASS_LABELS = r"(?:leap day|end of month|start of month|end of year|start of day|zero value|all zeros|leading zeros kept)"
_TEMPLATES: dict[str, list[str]] = {
    "DATATYPE": [
        rf"datatype [^;]+; valid value {_QUOTED}",
        rf"datatype [^;]+; [^;']+; value {_QUOTED}",
    ],
    "DATAFORMAT": [
        rf"dataformat .+?; valid value {_QUOTED}",
        rf"dataformat .+?; {_PASS_LABELS} {_QUOTED}",
        rf"dataformat .+; [^;']+; value {_QUOTED}",
    ],
    "ALLOWED_VALUES": [
        rf"(?:allowed_values|value not in list|case variant \((?:lower|upper) case\)|leading space|trailing space"
        rf"|near-miss value); value {_QUOTED}",
        rf"listed value but \d+ chars exceeds datalength \d+; value {_QUOTED}",
        rf"value from another field's list \([^)]*\); value {_QUOTED}",
        rf"valid code that exists only for another pharmcode, not in this file's list; value {_QUOTED}",
    ],
    "DATALENGTH": [
        rf"datalength \d+; (?:much longer |exactly |1 character )?value {_QUOTED}",
        rf"datalength \d+; (?:much longer |exactly )?{_REPEATED}",
        rf"datalength integer\(\d+\); (?:exactly )?\d+ digits {_QUOTED}",
        rf"datalength decimal\(\d+,\d+\); (?:more than \d+ total digits|more than \d+ decimal places"
        rf"|exactly \d+ digits and \d+ decimal places) {_QUOTED}",
    ],
    "CONDITIONAL_RULE": [
        rf"note '[Nn]o special characters\.?'; (?:contains special characters|no special characters); value {_QUOTED}",
    ],
}
_PATTERNS = {cat: [re.compile(t) for t in items] for cat, items in _TEMPLATES.items()}
_PAIR = re.compile(
    r"valid substatus '(?P<sub>.*)' paired with status '(?P<st>.*)' in (?P<field>.+), "
    r"a combination not in patient_journey\.txt; value '(?P=sub)'"
)
_REQUIRED = re.compile(
    r"note '.*'; (?P<cond>.+) is '(?P<want>[^']*)'(?: \(condition false\))? and (?P<name>.+) "
    r"(?:is empty \(value ''\)|has value '(?P<v>[^']*)')"
)


def parse_case_values(case: Case, field_names: list[str]) -> dict[str, str] | None:
    """Values stated by the case text as ``{field: value}``, or None when the text is not an exact known template."""
    _, category, name, rule, _ = case
    if category == "ALLOWED_VALUES":
        m = _PAIR.fullmatch(rule)
        if m:
            return {m["field"]: m["st"], name: m["sub"]} if m["field"] in field_names else None
    if category == "CONDITIONAL_RULE":
        m = _REQUIRED.fullmatch(rule)
        if m and m["name"] == name and m["cond"] in field_names:
            return {m["cond"]: m["want"], name: m["v"] or ""}
    for pattern in _PATTERNS.get(category, []):
        m = pattern.fullmatch(rule)
        if m:
            found = m.groupdict()
            return {name: found["c"] * int(found["n"]) if found.get("n") else found["v"]}
    return None


def case_values(cases: list[Case], fields: dict[str, dict[str, Any]], llm: LazyLLM) -> dict[str, dict[str, str]]:
    """``{tcid: {field: value}}`` for every case: programmatic first, the LLM only for what is left.

    Raises:
        GenerateError: If a case names an unknown field, or the LLM is needed and fails.
    """
    names = list(fields)
    stale = [f"{c[0]} ({c[2]})" for c in cases if c[2] not in fields]
    if stale:
        raise GenerateError(
            f"{len(stale)} test case(s) name fields that are not in the metadata, e.g. {', '.join(stale[:5])}. "
            "Regenerate the test cases with 'testcase --force'."
        )
    values: dict[str, dict[str, str]] = {}
    pending: list[Case] = []
    for case in cases:
        got = parse_case_values(case, names)
        if got is None:
            pending.append(case)
        else:
            values[case[0]] = got
    log.info("Test data values: %d case(s) read in code, %d left for the LLM", len(values), len(pending))
    if pending:
        try:
            client = llm.get()
        except LLMConfigError as exc:
            raise GenerateError(f"{len(pending)} case(s) need the LLM. {exc}") from exc
        values.update(resolve_values(pending, fields, client))
    return values


def build_rows(
    header: list[str],
    base_rows: list[list[str]],
    cases: list[Case],
    values: dict[str, dict[str, str]],
) -> list[str]:
    """Output lines (header + one per case, inbound columns only). Case *i* uses base row ``i mod len(base_rows)``."""
    if not base_rows:
        raise GenerateError("No valid base rows were generated; cannot build test case rows")
    index = {h: i for i, h in enumerate(header)}
    lines = ["|".join(header)]
    for i, case in enumerate(cases):
        row = list(base_rows[i % len(base_rows)])
        for name, value in values[case[0]].items():
            row[index[name]] = value
        lines.append("|".join(row))
    return lines


def build_map(cases: list[Case]) -> list[str]:
    """Mapping lines (header + one per case): ``DataRow`` is the 1-based data row number in the data file."""
    lines = ["|".join(["DataRow"] + HEADER)]
    lines += [f"{i}|" + "|".join(c) for i, c in enumerate(cases, start=1)]
    return lines
