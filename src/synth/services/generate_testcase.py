"""Turn validation test cases into data rows for ``generate -tc validation``.

Each test case becomes one row: a valid base row (from the normal generate pipeline) with the tested field(s)
overwritten by the value the LLM extracts from the case text. The TCID is appended as the last column.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from synth.services.generate_master import GenerateError
from synth.utils.llm import LLMClient, LLMError

log = logging.getLogger("synth.generate")

__all__ = ["VALUE_SPEC", "read_cases", "resolve_values", "build_rows"]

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
        raise GenerateError(f"Test case file not found: {path}. Run 'testcase -v' first.")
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
        name: {k: v for k, v in attrs.items() if k not in ("source_rows", "position")}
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
