"""Metadata command: read the inbound requirement sheet and write field metadata YAML using the LLM."""
from __future__ import annotations

import json
import logging
import os
import re
import textwrap
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import openpyxl
import yaml
from openpyxl.utils import get_column_letter

from synth.services.discover import DiscoverError, _find_sheet, load_config, require_config_str
from synth.utils.llm import LLMClient, LLMConfig, LLMError

log = logging.getLogger("synth.metadata")

DATATYPES = ("integer", "decimal", "string")
LAYOUT_HEAD_ROWS = 30  # first non-empty rows sent for the layout review
BATCH_MAX_ROWS = 15  # keeps each reply well under the proxy's output-token cap (see journey.py)
BATCH_MAX_CHARS = 6000
_FIELD_ATTRS = ("position", "datatype", "datalength", "dataformat", "allowed_values", "description", "rules")
_COL_RE = re.compile(r"[A-Z]{1,3}")
_COLUMN_MEANINGS = ("field_name", "description", "format_values", "comments_conditional", "required_flag")

GridRow = dict[str, Any]  # {"row": <excel row number>, "cells": {<column letter>: value}}


class MetadataError(Exception):
    """User-facing failure; message is shown on the console and logged."""


@dataclass(frozen=True)
class Target:
    """One metadata file to produce.

    Attributes:
        product: Product key from ``ib`` in config.yaml.
        filetype: File type key from ``ib``.
        pharmcode: Pharmacy code (upper case).
        sheet: Sheet name in the inbound requirement workbook.
    """

    product: str
    filetype: str
    pharmcode: str
    sheet: str

    @property
    def label(self) -> str:
        """Short name used in logs and the output file name."""
        return f"{self.pharmcode}_{self.filetype}_{self.product}"


@dataclass
class Summary:
    """Outcome of a run.

    Attributes:
        generated: Output files fully written (``complete: Y``).
        skipped: Output files left alone because they already exist.
        failed: ``(label, reason)`` for each target that failed.
        incomplete: Files left on disk with ``complete: N``.
    """

    generated: list[Path] = field(default_factory=list)
    skipped: list[Path] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    incomplete: list[Path] = field(default_factory=list)


# --------------------------------------------------------------------------- targets
def _as_mapping(value: Any, where: str) -> dict[str, Any]:
    """Return ``value`` if it is a non-empty mapping; MetadataError naming ``where`` otherwise."""
    if not isinstance(value, dict) or not value:
        raise MetadataError(f"{where} must be a non-empty mapping")
    return value


def resolve_targets(
    config: dict[str, Any], config_path: Path, product: str | None, filetype: str | None, pharmcode: str | None
) -> list[Target]:
    """Expand the ``ib`` section of config.yaml into targets, filtered by the given arguments.

    ``ib`` is ``product -> filetype -> PHARMCODE -> sheet name``. An omitted argument matches everything.
    Matching is case-insensitive and exact otherwise; an unknown value is an error, never a guess.

    Raises:
        MetadataError: If ``ib`` is malformed or a filter matches nothing (the message lists valid values).
    """
    ib = _as_mapping(config.get("ib"), f"'ib' in {config_path}")

    def pick(options: list[str], wanted: str | None, what: str, within: str) -> list[str]:
        """All ``options`` when ``wanted`` is None, else the case-insensitive match; MetadataError if none."""
        if wanted is None:
            return options
        found = [o for o in options if str(o).strip().casefold() == wanted.strip().casefold()]
        if not found:
            raise MetadataError(f"{what} '{wanted}' not found{within}. Available: {', '.join(map(str, options))}")
        return found

    products = pick(list(ib), product, "Product", f" under 'ib' in {config_path}")
    targets: list[Target] = []
    seen_filetypes: list[str] = []
    seen_pharmcodes: list[str] = []
    filetype_matched = False
    for prod in products:
        types = _as_mapping(ib[prod], f"'ib.{prod}' in {config_path}")
        for ftype in types:
            if filetype is not None and str(ftype).strip().casefold() != filetype.strip().casefold():
                seen_filetypes.append(str(ftype))
                continue
            filetype_matched = True
            pharms = _as_mapping(types[ftype], f"'ib.{prod}.{ftype}' in {config_path}")
            for code, sheet in pharms.items():
                if pharmcode is not None and str(code).strip().casefold() != pharmcode.strip().casefold():
                    seen_pharmcodes.append(str(code))
                    continue
                if not isinstance(sheet, str) or not sheet.strip():
                    raise MetadataError(f"'ib.{prod}.{ftype}.{code}' in {config_path} must be a sheet name, got {sheet!r}")
                targets.append(Target(str(prod), str(ftype), str(code).strip().upper(), sheet))
    if not targets:
        if filetype is not None and not filetype_matched:
            raise MetadataError(
                f"Filetype '{filetype}' not found for product(s) {', '.join(map(str, products))}. "
                f"Available: {', '.join(dict.fromkeys(seen_filetypes))}"
            )
        if pharmcode is not None:
            raise MetadataError(
                f"Pharmcode '{pharmcode}' not found for the selected product/filetype. "
                f"Available: {', '.join(dict.fromkeys(seen_pharmcodes)) or 'none'}"
            )
        raise MetadataError(f"No inbound entries found under 'ib' in {config_path}")
    return targets


def output_path(client_dir: Path, target: Target) -> Path:
    """``clients/<client>/metadata/inbound/<PHARM>_<filetype>_<product>.yaml``."""
    return client_dir / "metadata" / "inbound" / f"{target.label}.yaml"


def existing_status(path: Path) -> str:
    """Return ``'complete'`` or ``'incomplete'`` for an existing metadata file (unreadable = incomplete)."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        log.warning("%s cannot be parsed (%s); treating it as incomplete", path, exc)
        return "incomplete"
    if isinstance(data, dict) and str(data.get("complete", "")).strip().upper() == "Y":
        return "complete"
    return "incomplete"


# --------------------------------------------------------------------------- excel
def read_sheet_grid(path: Path, sheet_name: str) -> tuple[str, list[GridRow]]:
    """Read a sheet as raw rows: no header detection, nothing dropped except fully empty rows.

    Args:
        path: Excel file (values, not formulas).
        sheet_name: Sheet to read; matched leniently like the other commands.

    Returns:
        ``(actual sheet name, rows)`` where each row is ``{"row": excel row number, "cells": {col letter: value}}``
        with empty cells omitted and strings stripped.

    Raises:
        MetadataError: If the file cannot be opened, the sheet is missing, or the sheet is empty.
    """
    log.info("Reading %s", path)
    t0 = time.perf_counter()
    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise MetadataError(f"Cannot open Excel file {path}: {exc}") from exc
    try:
        try:
            actual = _find_sheet(wb, sheet_name)
        except DiscoverError as exc:
            raise MetadataError(str(exc)) from exc
        raw = list(wb[actual].iter_rows(min_row=1, values_only=True))
    finally:
        wb.close()

    grid: list[GridRow] = []
    for n, values in enumerate(raw, start=1):
        cells: dict[str, Any] = {}
        for col, v in enumerate(values, start=1):
            if v is None or (isinstance(v, str) and not v.strip()):
                continue
            cells[get_column_letter(col)] = v.strip() if isinstance(v, str) else (v if isinstance(v, (int, float)) else str(v))
        if cells:
            grid.append({"row": n, "cells": cells})
    log.info("Sheet %r: %d sheet row(s), %d non-empty (%.2fs)", actual, len(raw), len(grid), time.perf_counter() - t0)
    if not grid:
        raise MetadataError(f"Sheet {actual!r} is empty")
    return actual, grid


# --------------------------------------------------------------------------- json helpers
def _load_json(text: str) -> Any:
    """Parse JSON, tolerating a stray Markdown fence. Raises ValueError if invalid."""
    body = text.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", body, re.DOTALL)
    if fence:
        log.warning("LLM wrapped JSON in a Markdown fence; stripping it")
        body = fence.group(1)
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise ValueError(f"not valid JSON ({exc})") from exc


def _dumps(value: Any) -> str:
    """Compact JSON text (non-ASCII kept, unknown types stringified) for prompts and logs."""
    return json.dumps(value, default=str, ensure_ascii=False)


# --------------------------------------------------------------------------- phase 1: layout review
LAYOUT_SYSTEM = (
    "You are a healthcare data-requirements analyst. You review the raw cells of an Excel sheet that "
    "describes the layout of an inbound data file, and explain how the sheet is organised. "
    "Use only the source cells. Never infer or fabricate. "
    "You only return JSON text; you do not read, write or modify any file. Return valid JSON only."
)


def build_layout_prompt(client: str, sheet: str, head_rows: list[GridRow]) -> str:
    """Prompt asking the LLM to describe the sheet structure from its first rows."""
    return f"""\
Client: {client}
Sheet: {sheet}

The first non-empty rows of the sheet (row = Excel row number, cells = column letter -> value):
{chr(10).join(_dumps(r) for r in head_rows)}

Describe how this sheet is organised. The sheet lists the fields of an inbound file, normally one field per
row, under a header row. The layout is not standardized, so look at it carefully.

Rules:
1. "header_row" is the Excel row number of the row holding the column titles.
2. "first_data_row" is the Excel row number of the first field row, below the header.
3. "columns" maps a column letter to its meaning, for every column that carries data. Meanings:
   "field_name", "description", "format_values" (data format / allowed values), "comments_conditional"
   (comments or conditional requirements), "required_flag" (ONE column of Y/N or R/O or Required/Optional
   that applies to the whole field, not per status; Y/R = required, N/O = optional, this needs no legend),
   "status_flag:<STATUS>" (per-status flags such as R/O, use the status named in the header), or
   "other:<header text>" for anything else.
4. Exactly one column must be the "field_name" column; report an ambiguity if it is unclear.
5. "legend" explains flag codes (e.g. {{"R": "Required", "O": "Optional"}}) only if the sheet states them,
   otherwise null. Do not guess what a code means. Y/N and R/O in a "required_flag" column need no legend.
6. "file_name_pattern" is the file name given in the sheet, or null. A missing file name is normal.
7. Set "confident" to false and list doubts in "ambiguities" ONLY if there is more than one plausible header
   row, the field-name column is unclear, a column's meaning cannot be told, or the sheet does not look like
   a field layout. These are NOT ambiguities: a title or banner row above the header; a missing file name;
   a field row with a blank description or flag (the first row below the header is the "first_data_row");
   a missing legend for a "required_flag" column. Otherwise "confident" is true and "ambiguities" is [].

Return exactly this JSON structure:
{{
  "file_name_pattern": "WSP_PRODUCT_DailyStatus_yyyymmddhhmmss.txt",
  "header_row": 3,
  "first_data_row": 4,
  "columns": {{"B": "field_name", "C": "description", "D": "format_values", "E": "comments_conditional", "F": "status_flag:PENDING"}},
  "legend": {{"R": "Required", "O": "Optional"}},
  "confident": true,
  "ambiguities": []
}}
Return JSON only. No Markdown or explanations.
"""


def parse_layout(text: str, row_numbers: set[int]) -> dict[str, Any]:
    """Parse and validate the layout review. Raises ValueError (=> retry) on a malformed answer.

    Whether the LLM is *confident* is not checked here; the caller stops on ambiguity.
    """
    data = _load_json(text)
    if not isinstance(data, dict):
        raise ValueError("top level must be an object")
    for key in ("header_row", "first_data_row"):
        v = data.get(key)
        if isinstance(v, bool) or not isinstance(v, int) or v not in row_numbers:
            raise ValueError(f"{key} must be the number of a non-empty sheet row, got {v!r}")
    if data["first_data_row"] <= data["header_row"]:
        raise ValueError("first_data_row must be below header_row")

    columns = data.get("columns")
    if not isinstance(columns, dict) or not columns:
        raise ValueError("columns must be a non-empty object of column letter -> meaning")
    clean: dict[str, str] = {}
    for col, meaning in columns.items():
        if not isinstance(col, str) or not _COL_RE.fullmatch(col.strip().upper()):
            raise ValueError(f"columns key {col!r} is not a column letter")
        if not isinstance(meaning, str) or not meaning.strip():
            raise ValueError(f"columns[{col}] must be a non-empty string")
        meaning = meaning.strip()
        if not (meaning in _COLUMN_MEANINGS or meaning.startswith(("status_flag:", "other:"))):
            raise ValueError(f"columns[{col}] has unknown meaning {meaning!r}")
        clean[col.strip().upper()] = meaning
    if sum(1 for m in clean.values() if m == "field_name") != 1:
        raise ValueError("exactly one column must have the meaning 'field_name'")

    ambiguities = data.get("ambiguities", [])
    if not isinstance(ambiguities, list) or not all(isinstance(a, str) for a in ambiguities):
        raise ValueError("ambiguities must be a list of strings")
    if not isinstance(data.get("confident"), bool):
        raise ValueError("confident must be true or false")
    legend = data.get("legend")
    if legend is not None and not isinstance(legend, dict):
        raise ValueError("legend must be an object or null")
    pattern = data.get("file_name_pattern")
    if pattern is not None and not isinstance(pattern, str):
        raise ValueError("file_name_pattern must be a string or null")
    return {
        "file_name_pattern": pattern,
        "header_row": data["header_row"],
        "first_data_row": data["first_data_row"],
        "columns": clean,
        "legend": legend,
        "confident": data["confident"],
        "ambiguities": ambiguities,
    }


# --------------------------------------------------------------------------- phase 2: extraction
EXTRACT_SYSTEM = (
    "You are a healthcare data-requirements analyst. You convert rows of an Excel layout sheet into field "
    "metadata. Use only the source rows. Never infer, calculate or fabricate values. "
    "You only return JSON text; you do not read, write or modify any file. Return valid JSON only."
)


def build_extract_prompt(
    client: str,
    layout: dict[str, Any],
    header: GridRow,
    rows: list[GridRow],
    batch_no: int,
    batch_total: int,
    field_names: list[str],
) -> str:
    """Prompt asking the LLM to turn one batch of sheet rows into field metadata.

    ``field_names`` lists every field name in the sheet so rules can refer to fields outside the batch.
    """
    layout_view = {k: layout[k] for k in ("file_name_pattern", "columns", "legend")}
    return f"""\
Client: {client}
Batch {batch_no} of {batch_total}.

Field list (all field names in the sheet, in order):
{_dumps(field_names)}

Sheet layout (reviewed):
{_dumps(layout_view)}

Header row:
{_dumps(header)}

Rows to convert (row = Excel row number, cells = column letter -> value):
{chr(10).join(_dumps(r) for r in rows)}

Return one entry per field. A field normally starts on a row whose field_name cell is filled; rows below it
without a field name usually continue that field (for example more allowed values or comment text), so
merge them into that field and list their row numbers in "source_rows".

Rules:
1. "name": the field name exactly as written in the source.
2. "source_rows": every Excel row number used for the field (at least one).
3. "datatype": one of integer, decimal, string. Dates, timestamps, codes and text are string. Use integer
   only for whole numbers and decimal only for numbers with a fractional part.
4. "datalength": for string the maximum length; for decimal "(precision,scale)"; for integer the number of
   digits. Only if the source states it, otherwise null.
5. "dataformat": the format given in the source (e.g. yyyymmddhhmmss), otherwise null.
6. "allowed_values": the list of permitted values stated in the source, otherwise [].
7. "description": what the field means, from the source description. Empty string if none is given.
8. "rules": a list of rule objects holding every field-level rule or dependency in the source: conditional
   requirements, dependencies on other fields, and any statuscode / substatus dependency.
   A rule is {{"then": C}} (always applies), {{"when": C, "then": C}} (applies only when the "when" condition
   holds), optionally with "note" (the source wording, shortened). C is a condition:
   - a leaf: {{"field": "<field name>", "op": "<op>", "value": <value>}}
   - a combination: {{"all": [C, C, ...]}} (AND), {{"any": [C, C, ...]}} (OR) or {{"not": C}}
   Allowed "op" values: not_null, is_null (no "value"); in, not_in ("value" is a non-empty list); eq, ne, lt,
   le, gt, ge, like ("value" is one string or number); between ("value" is a list of exactly 2);
   length_eq, length_le, length_ge ("value" is a number, the length of the field's text).
   - "field" must be an exact name from the field list above; the field itself is referred to by its own
     name. Never invent a field name or an op.
   - Per-status flags: R means the field is required, O means it is optional (an optional flag adds no rule).
     Write {{"when": {{"field": "<status field>", "op": "in", "value": ["<R statuses>"]}}, "then":
     {{"field": "<this field>", "op": "not_null"}}}}. If every status is R write just
     {{"then": {{"field": "<this field>", "op": "not_null"}}}}. Use the status names exactly as the column
     headers give them. The status field is the field in the field list that holds the record status; if you
     cannot identify exactly one, use a note-only rule (see next).
   - A "required_flag" column applies to the field itself: Y or R means required, write
     {{"then": {{"field": "<this field>", "op": "not_null"}}}}; N or O means optional, add no rule.
     A field with a blank description or flag is still a field.
   - A status flag you cannot interpret (e.g. RIA, CR) that applies to every status is ONE short note, e.g.
     {{"note": "flag RIA, all statuses; undefined in source"}}. Do not list the statuses. If it applies to only
     some statuses, name just those.
   - Allowed values and format are already captured in their own keys; do not repeat them as rules.
   - A requirement that cannot be written as a condition (free-text business logic, uniqueness across
     records, cross-file logic, a flag code you cannot interpret) is a note-only rule: {{"note": "<requirement
     text, shortened with its meaning intact>"}}.
   Use [] if there are none.
9. Rows that are not fields (notes, section titles, blank headings) go into "skipped_rows" with a reason.
10. Every row listed above must appear exactly once, in a field's "source_rows" or in "skipped_rows".

Return exactly this JSON structure:
{{
  "fields": [
    {{
      "name": "RecordGenerationDate",
      "source_rows": [4],
      "datatype": "string",
      "datalength": 14,
      "dataformat": "yyyymmddhhmmss",
      "allowed_values": [],
      "description": "Date and time record generated in SP system",
      "rules": [
        {{"then": {{"field": "RecordGenerationDate", "op": "not_null"}}}},
        {{"when": {{"field": "StatusCode", "op": "eq", "value": "ACTIVE"}},
         "then": {{"field": "RecordGenerationDate", "op": "length_eq", "value": 14}}}},
        {{"note": "Must be unique for each non-restatement record"}}
      ]
    }}
  ],
  "skipped_rows": [{{"row": 30, "reason": "footnote"}}]
}}
Return JSON only. No Markdown or explanations.
"""


def _str_list(value: Any, where: str) -> list[str]:
    """Normalize an LLM value to a list of strings (None -> []); ValueError if it is not a list."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list")
    out = []
    for v in value:
        if isinstance(v, (dict, list)) or v is None:
            raise ValueError(f"{where} must contain only plain values, got {v!r}")
        s = str(v).strip()
        if s:
            out.append(s)
    return out


RULE_OPS_NO_VALUE = ("is_null", "not_null")
RULE_OPS_LIST = ("in", "not_in")
RULE_OPS_SCALAR = ("eq", "ne", "lt", "le", "gt", "ge", "like", "length_eq", "length_le", "length_ge")
RULE_OPS = (*RULE_OPS_NO_VALUE, *RULE_OPS_LIST, "between", *RULE_OPS_SCALAR)
_MAX_COND_DEPTH = 4


def _scalar(value: Any, where: str) -> str | int | float:
    """Validate a string/number value (booleans rejected) and strip strings; ValueError otherwise."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"{where}: value must be a string or number, got {value!r}")
    return value.strip() if isinstance(value, str) else value


def parse_condition(cond: Any, known: dict[str, str] | None, where: str, depth: int = 0) -> dict[str, Any]:
    """Validate and normalise one rule condition. Raises ValueError (=> retry) if it is malformed.

    A condition is a leaf ``{field, op, value}`` or a combination ``{all: [...]}`` / ``{any: [...]}`` /
    ``{not: <condition>}``. ``op`` comes from ``RULE_OPS``. ``field`` must be a known field name
    (case-insensitive); it is rewritten to the exact name. ``known`` maps casefolded -> exact field names.
    """
    if depth > _MAX_COND_DEPTH:
        raise ValueError(f"{where}: condition is nested too deeply")
    if not isinstance(cond, dict) or not cond:
        raise ValueError(f"{where}: condition must be a non-empty object, got {cond!r}")
    keys = set(cond)
    if keys & {"all", "any", "not"}:
        if len(keys) != 1:
            raise ValueError(f"{where}: all/any/not must be the only key, got {sorted(keys)}")
        key = next(iter(keys))
        if key == "not":
            return {"not": parse_condition(cond["not"], known, where, depth + 1)}
        items = cond[key]
        if not isinstance(items, list) or len(items) < 2:
            raise ValueError(f"{where}: '{key}' needs a list of at least 2 conditions")
        return {key: [parse_condition(c, known, where, depth + 1) for c in items]}

    if not keys <= {"field", "op", "value"}:
        raise ValueError(f"{where}: unexpected key(s) {sorted(keys - {'field', 'op', 'value'})} in condition {cond!r}")
    name, op = cond.get("field"), cond.get("op")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{where}: condition needs a 'field' name, got {cond!r}")
    if known is not None:
        exact = known.get(name.strip().casefold())
        if exact is None:
            raise ValueError(f"{where}: unknown field {name!r}")
        name = exact
    if op not in RULE_OPS:
        raise ValueError(f"{where}: op must be one of {RULE_OPS}, got {op!r}")
    out: dict[str, Any] = {"field": name.strip(), "op": op}
    value = cond.get("value")
    if op in RULE_OPS_NO_VALUE:
        if value is not None:
            raise ValueError(f"{where}: op {op} takes no value")
    elif op in RULE_OPS_LIST:
        if not isinstance(value, list) or not value:
            raise ValueError(f"{where}: op {op} needs a non-empty list value")
        out["value"] = [_scalar(v, where) for v in value]
    elif op == "between":
        if not isinstance(value, list) or len(value) != 2:
            raise ValueError(f"{where}: op between needs a list of exactly 2 values")
        out["value"] = [_scalar(v, where) for v in value]
    else:
        if value is None:
            raise ValueError(f"{where}: op {op} needs a value")
        out["value"] = _scalar(value, where)
    return out


def parse_rules(raw: Any, known: dict[str, str] | None, where: str) -> list[dict[str, Any]]:
    """Validate a field's rules. Raises ValueError (=> retry) on any problem.

    Each rule is ``{then: <cond>}`` (always applies), ``{when: <cond>, then: <cond>}`` (applies when the
    ``when`` condition holds), optionally with ``note`` (source wording), or ``{note: "..."}`` alone for a
    requirement that cannot be written as a condition.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{where} must be a list")
    rules: list[dict[str, Any]] = []
    for i, r in enumerate(raw):
        here = f"{where}[{i}]"
        if not isinstance(r, dict) or not r or not set(r) <= {"when", "then", "note"}:
            raise ValueError(f"{here}: a rule is an object with keys when/then/note, got {r!r}")
        note = r.get("note")
        if note is not None and (not isinstance(note, str) or not note.strip()):
            raise ValueError(f"{here}: note must be a non-empty string")
        if "when" in r and "then" not in r:
            raise ValueError(f"{here}: 'when' needs a 'then'")
        if "then" not in r and note is None:
            raise ValueError(f"{here}: rule has neither then nor note")
        rule: dict[str, Any] = {}
        if "when" in r:
            rule["when"] = parse_condition(r["when"], known, f"{here}.when")
        if "then" in r:
            rule["then"] = parse_condition(r["then"], known, f"{here}.then")
        if note is not None:
            rule["note"] = " ".join(note.split())
        rules.append(rule)
    return rules



def _datalength(value: Any, where: str) -> int | str | None:
    """Validate a datalength: number, '(p,s)' string or blank (None); ValueError otherwise."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{where} must be a number, a '(p,s)' string or null, got {value!r}")
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        return int(s) if s.isdigit() else s
    raise ValueError(f"{where} must be a number, a '(p,s)' string or null, got {value!r}")


def parse_extraction(text: str, batch_rows: set[int], field_names: list[str] | None = None) -> list[dict[str, Any]]:
    """Parse and validate one extraction reply. Raises ValueError (=> retry) on any problem.

    Checks the structure of each field, that every row of the batch is accounted for exactly once (as a
    source row of a field or as a skipped row), and that each rule is a valid structured rule over ``field_names``. Fields are returned ordered by first source row, without ``position``
    (the caller assigns it).
    """
    known = {n.casefold(): n for n in field_names} if field_names is not None else None
    data = _load_json(text)
    if not isinstance(data, dict) or not isinstance(data.get("fields"), list):
        raise ValueError("top level must be an object with a 'fields' list")

    claimed: set[int] = set()

    def claim(row: Any, where: str) -> int:
        """Validate a source row number as part of this batch and not yet used by another field."""
        if isinstance(row, bool) or not isinstance(row, int):
            raise ValueError(f"{where}: row {row!r} is not a row number")
        if row not in batch_rows:
            raise ValueError(f"{where}: row {row} is not in this batch")
        if row in claimed:
            raise ValueError(f"{where}: row {row} is used more than once")
        claimed.add(row)
        return row

    fields: list[dict[str, Any]] = []
    for i, raw in enumerate(data["fields"]):
        where = f"fields[{i}]"
        if not isinstance(raw, dict):
            raise ValueError(f"{where} must be an object")
        name = raw.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{where}.name must be a non-empty string")
        name = name.strip()
        where = f"fields[{i}] ({name})"
        rows = raw.get("source_rows")
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"{where}.source_rows must be a non-empty list")
        source_rows = sorted(claim(r, where) for r in rows)
        datatype = raw.get("datatype")
        if not isinstance(datatype, str) or datatype.strip().lower() not in DATATYPES:
            raise ValueError(f"{where}.datatype must be one of {DATATYPES}, got {datatype!r}")
        dataformat = raw.get("dataformat")
        if dataformat is not None and not isinstance(dataformat, str):
            raise ValueError(f"{where}.dataformat must be a string or null")
        description = raw.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError(f"{where}.description must be a string")
        rules = parse_rules(raw.get("rules"), known, f"{where}.rules")
        for rule in rules:
            if "when" not in rule and "then" not in rule:
                log.warning("%s: rule kept as note (not expressible as a condition): %s", where, rule["note"])
        fields.append(
            {
                "name": name,
                "source_rows": source_rows,
                "datatype": datatype.strip().lower(),
                "datalength": _datalength(raw.get("datalength"), f"{where}.datalength"),
                "dataformat": (dataformat or "").strip() or None,
                "allowed_values": _str_list(raw.get("allowed_values"), f"{where}.allowed_values"),
                "description": " ".join((description or "").split()),
                "rules": rules,
            }
        )

    skipped = data.get("skipped_rows", [])
    if not isinstance(skipped, list):
        raise ValueError("skipped_rows must be a list")
    for i, s in enumerate(skipped):
        if not isinstance(s, dict):
            raise ValueError(f"skipped_rows[{i}] must be an object")
        row = claim(s.get("row"), f"skipped_rows[{i}]")
        log.warning("Row %d skipped by LLM: %s", row, s.get("reason", "no reason given"))

    missing = sorted(batch_rows - claimed)
    if missing:
        raise ValueError(f"rows not accounted for (neither in a field nor in skipped_rows): {missing}")
    fields.sort(key=lambda f: f["source_rows"][0])
    return fields


# --------------------------------------------------------------------------- batching
def make_batches(data_rows: list[GridRow], name_col: str) -> list[list[GridRow]]:
    """Split data rows into batches without cutting a field in two.

    A new field starts at a row whose field-name column is filled (per the reviewed layout); rows below it
    stay with it. Groups are packed into batches up to ``BATCH_MAX_ROWS`` rows / ``BATCH_MAX_CHARS`` chars.
    """
    groups: list[list[GridRow]] = []
    for row in data_rows:
        if name_col in row["cells"] or not groups:
            groups.append([row])
        else:
            groups[-1].append(row)

    batches: list[list[GridRow]] = []
    current: list[GridRow] = []
    size = 0
    for group in groups:
        g_size = sum(len(_dumps(r)) for r in group)
        if len(group) > BATCH_MAX_ROWS or g_size > BATCH_MAX_CHARS:
            log.warning("Field starting at row %d spans %d row(s)/%d chars; sent as its own batch", group[0]["row"], len(group), g_size)
        if current and (len(current) + len(group) > BATCH_MAX_ROWS or size + g_size > BATCH_MAX_CHARS):
            batches.append(current)
            current, size = [], 0
        current += group
        size += g_size
    if current:
        batches.append(current)
    return batches


# --------------------------------------------------------------------------- file writing
def _write_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a temp file; raises MetadataError if the write fails."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise MetadataError(f"Cannot write {path}: {exc}") from exc


def write_header(path: Path) -> None:
    """Start the file: UTC timestamp, ``complete: N`` and an open ``fields:`` mapping."""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_atomic(path, f'generated_at: "{stamp}"\ncomplete: N\nfields:\n')


class _FlowDict(dict):
    """A mapping dumped in one-line flow style (used for each rule)."""


class _FieldsDumper(yaml.SafeDumper):
    """YAML dumper that writes ``_FlowDict`` values in one-line flow style."""


_FieldsDumper.add_representer(
    _FlowDict, lambda d, data: d.represent_mapping("tag:yaml.org,2002:map", data, flow_style=True)
)
_OMIT_WHEN_EMPTY = ("datalength", "dataformat", "allowed_values")  # absent in the file means null / []


def _dump_fields(fields: dict[str, dict[str, Any]]) -> str:
    """Dump ``name -> attributes`` compactly: rules one per line, empty defaults left out."""
    out: dict[str, dict[str, Any]] = {}
    for name, attrs in fields.items():
        entry = {k: v for k, v in attrs.items() if not (k in _OMIT_WHEN_EMPTY and v in (None, "", []))}
        if "rules" in entry:
            entry["rules"] = [_FlowDict(r) for r in entry["rules"]]
        out[name] = entry
    return yaml.dump(out, Dumper=_FieldsDumper, sort_keys=False, allow_unicode=True, default_flow_style=False, width=10000)


def append_fields(path: Path, fields: list[dict[str, Any]]) -> None:
    """Append field entries (already carrying ``position``) under ``fields:``."""
    text = _dump_fields({f["name"]: {k: f[k] for k in _FIELD_ATTRS} for f in fields})
    try:
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(textwrap.indent(text, "  "))
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as exc:
        raise MetadataError(f"Cannot append to {path}: {exc}") from exc


def read_fields(path: Path) -> dict[str, dict[str, Any]]:
    """Load a metadata file and return its ``fields`` mapping (``name -> attributes``).

    Raises:
        MetadataError: If the file cannot be read or does not contain a valid ``fields`` mapping.
    """
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise MetadataError(f"Cannot read metadata file {path}: {exc}") from exc
    fields = data.get("fields") if isinstance(data, dict) else None
    if not isinstance(fields, dict) or not fields:
        raise MetadataError(f"{path}: no 'fields' found")
    for name, attrs in fields.items():
        if not isinstance(attrs, dict) or not isinstance(attrs.get("position"), int):
            raise MetadataError(f"{path}: field '{name}' has no integer 'position'")
    return fields


def mark_complete(path: Path, expected_fields: int) -> None:
    """Verify the written file, then flip ``complete: N`` to ``complete: Y``.

    Raises:
        MetadataError: If the file does not parse back to ``expected_fields`` fields with positions 1..N.
            The file is left as ``complete: N``.
    """
    text = path.read_text(encoding="utf-8")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise MetadataError(f"{path} is not valid YAML after writing: {exc}") from exc
    written = data.get("fields") if isinstance(data, dict) else None
    if not isinstance(written, dict) or len(written) != expected_fields:
        raise MetadataError(
            f"{path}: expected {expected_fields} field(s) but found {len(written) if isinstance(written, dict) else 0}"
        )
    positions = sorted(f["position"] for f in written.values())
    if positions != list(range(1, expected_fields + 1)):
        raise MetadataError(f"{path}: field positions are not 1..{expected_fields}")
    new_text, n = re.subn(r"^complete: N$", "complete: Y", text, count=1, flags=re.MULTILINE)
    if n != 1:
        raise MetadataError(f"{path}: 'complete: N' line not found")
    _write_atomic(path, new_text)


# --------------------------------------------------------------------------- orchestration
def _review_layout(llm: LLMClient, client: str, sheet: str, grid: list[GridRow]) -> dict[str, Any]:
    """Phase 1: ask the LLM to describe the sheet; stop on any doubt."""
    numbers = {r["row"] for r in grid}
    head = grid[:LAYOUT_HEAD_ROWS]
    log.info("Layout review: sending first %d of %d non-empty row(s)", len(head), len(grid))
    layout = llm.complete(LAYOUT_SYSTEM, build_layout_prompt(client, sheet, head), lambda t: parse_layout(t, numbers))
    log.info("Layout review result: %s", _dumps({k: v for k, v in layout.items() if k != "ambiguities"}))
    if not layout["confident"] or layout["ambiguities"]:
        detail = "; ".join(layout["ambiguities"]) or "the model is not confident about the layout"
        raise MetadataError(f"Sheet layout is ambiguous, not proceeding: {detail}")
    return layout


def _process_target(llm: LLMClient, client: str, requirement: Path, target: Target, out: Path) -> int:
    """Generate one metadata file. Returns the number of fields written.

    Raises:
        MetadataError: On any failure. If the file was already started it stays ``complete: N``.
    """
    t0 = time.perf_counter()
    sheet, grid = read_sheet_grid(requirement, target.sheet)
    layout = _review_layout(llm, client, sheet, grid)

    by_row = {r["row"]: r for r in grid}
    header = by_row[layout["header_row"]]
    name_col = next(c for c, m in layout["columns"].items() if m == "field_name")
    data_rows = [r for r in grid if r["row"] >= layout["first_data_row"]]
    batches = make_batches(data_rows, name_col)
    field_names = [str(r["cells"][name_col]) for r in data_rows if name_col in r["cells"]]
    log.info(
        "%s: %d data row(s) in %d batch(es); field-name column=%s",
        target.label, len(data_rows), len(batches), name_col,
    )

    out.parent.mkdir(parents=True, exist_ok=True)
    write_header(out)
    log.info("Started %s (complete: N until every batch is written)", out)

    seen: dict[str, int] = {}
    position = 0
    for n, batch in enumerate(batches, start=1):
        rows = {r["row"] for r in batch}
        span = f"rows {batch[0]['row']}-{batch[-1]['row']}"
        log.info("Batch %d/%d: %d row(s), %d chars, %s", n, len(batches), len(batch), sum(len(_dumps(r)) for r in batch), span)
        try:
            fields = llm.complete(
                EXTRACT_SYSTEM,
                build_extract_prompt(client, layout, header, batch, n, len(batches), field_names),
                lambda t, rows=rows: parse_extraction(t, rows, field_names),
            )
        except LLMError as exc:
            raise MetadataError(f"batch {n}/{len(batches)} ({span}) failed: {exc}") from exc
        for f in fields:
            if f["name"] in seen:
                raise MetadataError(
                    f"batch {n}/{len(batches)}: field '{f['name']}' (row {f['source_rows'][0]}) is already defined "
                    f"from row {seen[f['name']]}; field names must be unique"
                )
            position += 1
            f["position"] = position
            seen[f["name"]] = f["source_rows"][0]
        append_fields(out, fields)
        log.info("Batch %d/%d appended: %d field(s), %d total", n, len(batches), len(fields), position)

    if position == 0:
        raise MetadataError("no fields were extracted from the sheet")
    mark_complete(out, position)
    log.info("%s: complete, %d field(s) in %.2fs", out, position, time.perf_counter() - t0)
    return position


def run_metadata(
    client: str,
    client_dir: Path,
    product: str | None = None,
    filetype: str | None = None,
    pharmcode: str | None = None,
    force: bool = False,
) -> Summary:
    """Generate inbound metadata files for every target matching the filters.

    A target whose output exists is skipped unless ``force``; an existing ``complete: N`` file is skipped
    with a warning that ``--force`` is needed. A failing target is recorded and the others continue.

    Args:
        client: Client name.
        client_dir: ``clients/<client>`` folder.
        product: Limit to this product (default: all under ``ib``).
        filetype: Limit to this file type (default: all).
        pharmcode: Limit to this pharmacy code (default: all).
        force: Regenerate files that already exist.

    Returns:
        A ``Summary`` of generated, skipped, failed and incomplete files.

    Raises:
        MetadataError: For problems that stop the whole run (config, requirement file, bad arguments, LLM setup).
    """
    t0 = time.perf_counter()
    log.info(
        "metadata (inbound) start: client=%s product=%s filetype=%s pharmcode=%s force=%s",
        client, product, filetype, pharmcode, force,
    )
    config_path = client_dir / "config.yaml"
    try:
        config = load_config(client_dir)
        requirement = Path(require_config_str(config, "ib_requirement", client_dir).strip())
    except DiscoverError as exc:
        raise MetadataError(str(exc)) from exc
    if not requirement.is_file():
        raise MetadataError(f"Inbound requirement file not found: {requirement}")

    targets = resolve_targets(config, config_path, product, filetype, pharmcode)
    log.info("%d target(s): %s", len(targets), ", ".join(t.label for t in targets))
    log.info("Using inbound requirement file %s", requirement)

    summary = Summary()
    llm: LLMClient | None = None
    try:
        for target in targets:
            out = output_path(client_dir, target)
            log.info("--- %s -> %s (sheet %r)", target.label, out, target.sheet)
            if out.exists() and not force:
                if existing_status(out) == "complete":
                    log.info("Skipping %s: already exists (use --force to regenerate)", out)
                else:
                    log.warning("Skipping %s: it exists but is INCOMPLETE (complete: N). Use --force to regenerate it", out)
                    summary.incomplete.append(out)
                summary.skipped.append(out)
                continue
            if llm is None:
                try:
                    llm = LLMClient(LLMConfig.from_env())
                except (LLMError, ValueError) as exc:
                    raise MetadataError(f"LLM configuration problem: {exc}") from exc
            try:
                _process_target(llm, client, requirement, target, out)
            except (MetadataError, LLMError) as exc:
                log.error("%s failed: %s", target.label, exc)
                summary.failed.append((target.label, str(exc)))
                if out.exists():
                    log.error("%s is INCOMPLETE (complete: N): do not use it; re-run with --force", out)
                    summary.incomplete.append(out)
            else:
                summary.generated.append(out)
    finally:
        if llm is not None:
            llm.log_summary()

    log.info(
        "metadata finished in %.2fs: generated=%d skipped=%d failed=%d incomplete=%d",
        time.perf_counter() - t0, len(summary.generated), len(summary.skipped), len(summary.failed), len(summary.incomplete),
    )
    return summary
