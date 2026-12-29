"""Metadata command: read the inbound requirement sheet and write a pipe-delimited field metadata file using the LLM."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.utils import get_column_letter

from synth.services.discover import DiscoverError, _find_sheet, load_config, require_config_str
from synth.utils.llm import LLMClient, LLMConfig, LLMError

log = logging.getLogger("synth.metadata")

DATATYPES = ("integer", "decimal", "string")
LAYOUT_HEAD_ROWS = 30  # first non-empty rows sent for the layout review
BATCH_MAX_ROWS = 15  # keeps each reply well under the proxy's output-token cap (see journey.py)
BATCH_MAX_CHARS = 6000

# Filetypes that carry a patient journey (statuscode / substatus / statusdate); every other filetype is non-status.
STATUS_FILETYPES = frozenset({"sp_status", "sp_dispense", "hub_status", "hub_dispense"})
# Status column header (upper case) -> output key. Aliases are accepted for the same status.
STATUS_KEYS = {
    "ACTIVE": "active",
    "DENIED": "denied",
    "PENDING": "pending",
    "CANCELLED": "cancelled",
    "CANCELED": "cancelled",
    "DISCONTINUED": "discontinue",
    "DISCONTINUE": "discontinue",
    "ONHOLD": "onhold",
    "ON HOLD": "onhold",
}
STATUS_OUTPUT_KEYS = ("active", "pending", "denied", "cancelled", "discontinue", "onhold")
# Output columns of the pipe-delimited metadata file, in order.
_LEGACY_BASE_COLUMNS = ("field_name", "position", "datatype", "dataformat", "allowed_values")
_BASE_COLUMNS = ("field_name", "description", *_LEGACY_BASE_COLUMNS[1:])
# Stage 2 (field -> master field mapping) columns, appended to every file; blank until mapped (and for filetypes that are not mapped).
MAPPING_COLUMNS = ("category", "master_field", "instance", "confidence", "mapping_note")
# Layouts written before the mapping columns existed; still readable, upgraded by stage 2.
STATUS_COLUMNS = (*_BASE_COLUMNS, *STATUS_OUTPUT_KEYS, "rules", *MAPPING_COLUMNS)
NON_STATUS_COLUMNS = (*_BASE_COLUMNS, "required", "rules", *MAPPING_COLUMNS)
_LEGACY_STATUS_COLUMNS = (*_LEGACY_BASE_COLUMNS, *STATUS_OUTPUT_KEYS, "rules")
_LEGACY_NON_STATUS_COLUMNS = (*_LEGACY_BASE_COLUMNS, "required", "rules")
# every layout a file may have been written with: (columns, is_status)
_LAYOUTS = (
    (STATUS_COLUMNS, True), (NON_STATUS_COLUMNS, False),
    ((*_LEGACY_STATUS_COLUMNS, *MAPPING_COLUMNS), True), ((*_LEGACY_NON_STATUS_COLUMNS, *MAPPING_COLUMNS), False),  # no description
    (_LEGACY_STATUS_COLUMNS, True), (_LEGACY_NON_STATUS_COLUMNS, False),  # no description, no mapping
)
_ALL_LAYOUTS = tuple(c for c, _ in _LAYOUTS)
ALLOWED_VALUES_SEP = ";"
# Flag cell text (upper case) -> required. Extend as new codes show up in requirement sheets.
TRUE_FLAGS = frozenset({"R", "CR", "Y", "YES", "REQUIRED"})
FALSE_FLAGS = frozenset({"NR", "RIA", "O", "N", "NO"})
DEFAULT_STRING_LEN = 25
DEFAULT_INTEGER_DIGITS = 3
DEFAULT_DECIMAL = (3, 2)
EXPECTED_HEADERS = (
    "Field (the field name)",
    "Description",
    "Data Format / Values",
    "Comments / Conditional Requirements (optional)",
)
EXPECTED_HEADERS_NON_STATUS = "Required (one column holding R/CR/Y/Yes/Required or NR/RIA/O/N/No)"
EXPECTED_HEADERS_STATUS = "one column per status: PENDING, DENIED, CANCELLED, ACTIVE, DISCONTINUED, ONHOLD (flags as above)"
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
        generated: Output files written.
        skipped: Output files left alone because they already exist.
        failed: ``(label, reason)`` for each target that failed.
        incomplete: Existing files skipped because they are unreadable or have an unexpected header.
        review: ``(label, field, master_field)`` for each mapped field flagged ``REVIEW`` in stage 2.
    """

    generated: list[Path] = field(default_factory=list)
    skipped: list[Path] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    incomplete: list[Path] = field(default_factory=list)
    review: list[tuple[str, str, str | None]] = field(default_factory=list)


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
    """``clients/<client>/metadata/inbound/<PHARM>_<filetype>_<product>.txt``."""
    return client_dir / "metadata" / "inbound" / f"{target.label}.txt"


def existing_status(path: Path) -> str:
    """Return ``'complete'`` or ``'incomplete'`` for an existing metadata file.

    The file is written once, atomically, after every field is extracted, so a readable file whose first line is
    one of the two known headers is complete. Anything else (unreadable, other header) is incomplete.
    """
    try:
        with path.open(encoding="utf-8") as fh:
            first = fh.readline().rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as exc:
        log.warning("%s cannot be read (%s); treating it as incomplete", path, exc)
        return "incomplete"
    if first in ("|".join(c) for c in _ALL_LAYOUTS):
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


def expected_headers_text(status_mode: bool) -> str:
    """The header titles a requirement sheet is expected to have, for prompts and error messages."""
    flag = EXPECTED_HEADERS_STATUS if status_mode else EXPECTED_HEADERS_NON_STATUS
    return "".join(f"\n  - {h}" for h in (*EXPECTED_HEADERS, flag))


def build_layout_prompt(client: str, sheet: str, head_rows: list[GridRow], status_mode: bool) -> str:
    """Prompt asking the LLM to describe the sheet structure from its first rows."""
    kind = (
        "status file: expect one flag column per status (STATUS_FLAG columns), NO single required column"
        if status_mode
        else "non-status file: expect ONE required_flag column (Y/N, R/O ...), NO per-status columns"
    )
    return f"""\
Client: {client}
Sheet: {sheet}

The first non-empty rows of the sheet (row = Excel row number, cells = column letter -> value):
{chr(10).join(_dumps(r) for r in head_rows)}

This is a {kind}.
The expected header titles are:{expected_headers_text(status_mode)}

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


def _flag_columns(layout: dict[str, Any]) -> list[str]:
    """Upper-case status names of the ``status_flag:<STATUS>`` columns of a reviewed layout, in column order."""
    return [m.split(":", 1)[1].strip().upper() for m in layout["columns"].values() if m.startswith("status_flag:")]


def build_extract_prompt(
    client: str,
    layout: dict[str, Any],
    header: GridRow,
    rows: list[GridRow],
    batch_no: int,
    batch_total: int,
    field_names: list[str],
    status_mode: bool,
) -> str:
    """Prompt asking the LLM to turn one batch of sheet rows into field metadata.

    ``field_names`` lists every field name in the sheet so rules can refer to fields outside the batch.
    ``status_mode`` selects the status layout (per-status flag columns) over the single required flag.
    """
    layout_view = {k: layout[k] for k in ("file_name_pattern", "columns", "legend")}
    if status_mode:
        flag_rule = (
            f'"flags": an object with exactly these keys {_dumps(_flag_columns(layout))}, one per status column. '
            "Each value is the raw cell text of that status column on the field's first row, copied exactly "
            "(e.g. \"R\", \"O\", \"CR\"), or null if the cell is blank. Do not interpret it."
        )
        flag_example = '{"PENDING": "R", "ACTIVE": "O"}'
        rules_extra = (
            "Dependencies on StatusCode and SubStatus (for example 'only when substatus is SHIPMENT') belong in "
            '"rules". Do not restate the per-status flags in "rules".'
        )
    else:
        flag_rule = (
            '"flags": an object with the single key "required": the raw cell text of the required_flag column on '
            "the field's first row, copied exactly (e.g. \"Y\", \"R\", \"No\"), or null if the cell is blank. "
            "Do not interpret it."
        )
        flag_example = '{"required": "Y"}'
        rules_extra = 'Do not restate the required flag in "rules".'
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
   digits. Only if the source states it, otherwise null (the program applies the defaults).
5. "dataformat": the format given in the source (e.g. yyyymmddhhmmss), otherwise null.
6. "allowed_values": the list of permitted values stated in the source, otherwise [].
7. "description": what the field means, from the source description. null if none is given.
8. "rules": ONE plain, concise English string (or null if the source has none) holding every field-level
   rule or dependency in the source: conditional requirements, dependencies on other fields (use exact names
   from the field list), and format or business constraints that are not already captured by the other keys.
   Another reviewer will use it to check data, so keep the source meaning intact and add nothing that the
   source does not say. {rules_extra} Do not repeat allowed values or the format.
9. {flag_rule}
10. Rows that are not fields (notes, section titles, blank headings) go into "skipped_rows" with a reason.
11. Every row listed above must appear exactly once, in a field's "source_rows" or in "skipped_rows".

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
      "rules": "Must be unique for each non-restatement record.",
      "flags": {flag_example}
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


_DEC_RE = re.compile(r"^\(?\s*(\d+)\s*,\s*(\d+)\s*\)?$")
DATATYPE_RE = re.compile(r"^(string\(\d+\)|integer\(\d+\)|decimal\(\d+,\d+\))$")


def compose_datatype(datatype: str, length: int | str | None) -> str:
    """Join a base type and its length: ``string(25)``, ``integer(3)``, ``decimal(3,2)``.

    A length the source did not state (or one that does not fit the type) gets the default: string 25,
    integer 3 digits, decimal 3,2.
    """
    if datatype == "decimal":
        m = _DEC_RE.match(str(length)) if length is not None else None
        p, s = (int(m.group(1)), int(m.group(2))) if m else DEFAULT_DECIMAL
        return f"decimal({p},{s})"
    n = length if isinstance(length, int) and length > 0 else (DEFAULT_STRING_LEN if datatype == "string" else DEFAULT_INTEGER_DIGITS)
    return f"{datatype}({n})"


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


def parse_extraction(
    text: str, batch_rows: set[int], flag_keys: list[str], field_names: list[str] | None = None
) -> list[dict[str, Any]]:
    """Parse and validate one extraction reply. Raises ValueError (=> retry) on any problem.

    Checks the structure of each field, that every row of the batch is accounted for exactly once (as a
    source row of a field or as a skipped row) and that ``flags`` holds exactly ``flag_keys``. Flags are kept
    raw (``raw_flags``); the caller converts them. Fields are returned ordered by first source row, without
    ``position`` (the caller assigns it).
    """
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
        datatype = datatype.strip().lower()
        dataformat = raw.get("dataformat")
        if dataformat is not None and not isinstance(dataformat, str):
            raise ValueError(f"{where}.dataformat must be a string or null")
        description = raw.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError(f"{where}.description must be a string or null")
        rules = raw.get("rules")
        if rules is not None and not isinstance(rules, str):
            raise ValueError(f"{where}.rules must be a single string or null")
        flags = raw.get("flags")
        if not isinstance(flags, dict) or {str(k).strip().upper() for k in flags} != {k.upper() for k in flag_keys}:
            raise ValueError(f"{where}.flags must be an object with exactly the keys {flag_keys}")
        raw_flags: dict[str, str | None] = {}
        for k, v in flags.items():
            if v is not None and (isinstance(v, (dict, list, bool)) or not str(v).strip()):
                raise ValueError(f"{where}.flags[{k}] must be the raw cell text or null, got {v!r}")
            raw_flags[str(k).strip().upper()] = None if v is None else str(v).strip()
        fields.append(
            {
                "name": name,
                "source_rows": source_rows,
                "datatype": compose_datatype(datatype, _datalength(raw.get("datalength"), f"{where}.datalength")),
                "dataformat": (dataformat or "").strip() or None,
                "allowed_values": _str_list(raw.get("allowed_values"), f"{where}.allowed_values"),
                "description": " ".join((description or "").split()) or None,
                "rules": " ".join((rules or "").split()),
                "raw_flags": raw_flags,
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


# --------------------------------------------------------------------------- flags and field entries
def flag_value(raw: str | None, field_name: str, column: str) -> bool:
    """Convert a raw flag cell to True (required) / False using ``TRUE_FLAGS`` / ``FALSE_FLAGS``.

    A blank cell is False (with a warning). Raises MetadataError for a flag in neither list, so the list
    can be extended deliberately instead of guessing.
    """
    if raw is None:
        log.warning("Field '%s': blank flag in column %s; treated as false", field_name, column)
        return False
    token = raw.strip().upper()
    if token in TRUE_FLAGS:
        return True
    if token in FALSE_FLAGS:
        return False
    raise MetadataError(
        f"Field '{field_name}', column {column}: flag {raw!r} is not a known flag. Known true: "
        f"{', '.join(sorted(TRUE_FLAGS))}; known false: {', '.join(sorted(FALSE_FLAGS))}. "
        "Add it to TRUE_FLAGS / FALSE_FLAGS in metadata.py or correct the sheet."
    )


def build_entry(f: dict[str, Any], status_mode: bool) -> dict[str, Any]:
    """Final attribute mapping for one field (position already set). Flags are the strings ``Y`` / ``N``."""

    def yn(value: bool) -> str:
        return "Y" if value else "N"

    entry: dict[str, Any] = {
        "position": f["position"],
        "description": f.get("description") or "",
        "datatype": f["datatype"],
        "dataformat": f["dataformat"],
        "allowed_values": f["allowed_values"],
        "rules": f["rules"],
    }
    raw = f["raw_flags"]
    if status_mode:
        given = {STATUS_KEYS[status]: flag_value(v, f["name"], status) for status, v in raw.items()}
        for key in STATUS_OUTPUT_KEYS:
            entry[key] = yn(given.get(key, False))
    else:
        entry["required"] = yn(flag_value(raw["REQUIRED"], f["name"], "required"))
    return entry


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


def _cell(value: Any, where: str) -> str:
    """Text for one pipe-delimited cell: whitespace (newlines, tabs) collapsed, a literal ``|`` replaced by ``/``."""
    text = " ".join(str(value if value is not None else "").split())
    if "|" in text:
        log.warning("%s: '|' in %r replaced by '/' (it is the column delimiter)", where, text)
        text = text.replace("|", "/")
    return text


def render_txt(fields: list[dict[str, Any]], status_mode: bool) -> str:
    """Pipe-delimited metadata text: a header line, then one line per field (each with ``name`` and ``entry``).

    ``allowed_values`` are joined with ``;``; status flags / ``required`` are the strings ``Y`` / ``N``.
    """
    columns = STATUS_COLUMNS if status_mode else NON_STATUS_COLUMNS
    lines = ["|".join(columns)]
    for f in fields:
        values = {c: "" for c in MAPPING_COLUMNS} | {"field_name": f["name"], **f["entry"]}
        values["allowed_values"] = ALLOWED_VALUES_SEP.join(values["allowed_values"])
        lines.append("|".join(_cell(values[c], f["name"]) for c in columns))
    return "\n".join(lines) + "\n"


def read_table(path: Path) -> tuple[bool, list[dict[str, str]]]:
    """Load a pipe-delimited metadata file as ``(status_mode, rows)``; each row maps every column to its text.

    A file written before the mapping columns existed is accepted; its rows get blank mapping columns.

    Raises:
        MetadataError: If the file cannot be read, the header is not a known layout, or a row has the wrong column count.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise MetadataError(f"Cannot read metadata file {path}: {exc}") from exc
    header = tuple(h.strip() for h in lines[0].split("|")) if lines else ()
    if header not in _ALL_LAYOUTS:
        raise MetadataError(f"{path}: unexpected header; regenerate it with 'metadata --force'")
    status_mode = dict(_LAYOUTS)[header]
    rows: list[dict[str, str]] = []
    for n, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != len(header):
            raise MetadataError(f"{path} line {n}: expected {len(header)} pipe-separated columns, got {len(parts)}")
        row = dict(zip(header, parts))
        for col in ("description", *MAPPING_COLUMNS):
            row.setdefault(col, "")
        rows.append(row)
    if not rows:
        raise MetadataError(f"{path}: no fields found")
    return status_mode, rows


def load_fields(path: Path) -> dict[str, dict[str, Any]]:
    """Read a pipe-delimited metadata file as ``{field_name: attributes}``.

    Attributes: ``position`` (int), ``description``, ``datatype``, ``dataformat``, ``rules``, ``master_field``,
    ``instance`` (int), ``mapping_note`` (blank ones omitted), ``allowed_values`` (list, split on ``;``) and, for status
    files, ``required_for`` (the status columns marked ``Y``) or, for other files, ``required`` (bool).

    Raises:
        MetadataError: If the file cannot be read or has no fields.
    """
    status_mode, rows = read_table(path)
    fields: dict[str, dict[str, Any]] = {}
    for n, row in enumerate(rows, start=1):
        name = row["field_name"]
        attrs: dict[str, Any] = {"position": int(row["position"]) if row.get("position", "").isdigit() else n}
        for key in ("description", "datatype", "dataformat", "rules", "master_field", "mapping_note"):
            if row.get(key):
                attrs[key] = row[key]
        if row.get("instance", "").isdigit():
            attrs["instance"] = int(row["instance"])
        values = [v.strip() for v in row.get("allowed_values", "").split(ALLOWED_VALUES_SEP) if v.strip()]
        if values:
            attrs["allowed_values"] = values
        if status_mode:
            attrs["required_for"] = [s for s in STATUS_OUTPUT_KEYS if row.get(s, "").upper() == "Y"]
        else:
            attrs["required"] = row.get("required", "").upper() == "Y"
        fields[name] = attrs
    return fields


def write_table(path: Path, status_mode: bool, rows: list[dict[str, str]]) -> None:
    """Write ``rows`` (as returned by ``read_table``) back with the current header, atomically."""
    columns = STATUS_COLUMNS if status_mode else NON_STATUS_COLUMNS
    lines = ["|".join(columns)] + ["|".join(_cell(r.get(c, ""), r.get("field_name", "")) for c in columns) for r in rows]
    _write_atomic(path, "\n".join(lines) + "\n")


def write_fields(path: Path, fields: list[dict[str, Any]], status_mode: bool) -> None:
    """Render ``fields`` to pipe-delimited text, verify it parses back, and write it atomically.

    Nothing is written (an existing file is left untouched) if verification fails.

    Raises:
        MetadataError: If the text does not have one line per field with the header's column count and
            positions 1..N, or the file cannot be written.
    """
    text = render_txt(fields, status_mode)
    columns = STATUS_COLUMNS if status_mode else NON_STATUS_COLUMNS
    rows = [line.split("|") for line in text.splitlines()[1:]]
    if len(rows) != len(fields) or any(len(r) != len(columns) for r in rows):
        raise MetadataError(f"{path}: rendered text does not have {len(fields)} line(s) of {len(columns)} column(s)")
    pos = columns.index("position")
    if [r[pos] for r in rows] != [str(i) for i in range(1, len(fields) + 1)]:
        raise MetadataError(f"{path}: field positions are not 1..{len(fields)}")
    _write_atomic(path, text)


# --------------------------------------------------------------------------- orchestration
def is_status_filetype(filetype: str) -> bool:
    """True when the filetype follows the status (patient journey) layout."""
    return filetype.strip().casefold() in STATUS_FILETYPES


def _header_error(sheet: str, problem: str, status_mode: bool) -> MetadataError:
    """User-facing error asking for a header fix, with the expected header list."""
    return MetadataError(
        f"Cannot determine the header of sheet {sheet!r}: {problem}. Update the header row of the sheet so it "
        f"has these columns, then run again:{expected_headers_text(status_mode)}"
    )


def check_layout(layout: dict[str, Any], sheet: str, status_mode: bool) -> None:
    """Verify the reviewed layout has the columns this filetype needs.

    Raises:
        MetadataError: (with the expected header list) if the model was not confident, listed ambiguities, or a
            needed column is missing / unknown / duplicated.
    """
    if not layout["confident"] or layout["ambiguities"]:
        detail = "; ".join(layout["ambiguities"]) or "the model is not confident about the layout"
        raise _header_error(sheet, detail, status_mode)
    meanings = list(layout["columns"].values())
    missing = [m for m in ("field_name", "description", "format_values") if m not in meanings]
    if missing:
        raise _header_error(sheet, f"no column found for: {', '.join(missing)}", status_mode)
    statuses = [m.split(":", 1)[1].strip().upper() for m in meanings if m.startswith("status_flag:")]
    if status_mode:
        if "required_flag" in meanings:
            raise _header_error(sheet, "a single Required column found, but this filetype needs one column per status", True)
        if not statuses:
            raise _header_error(sheet, "no status columns found", True)
        unknown = [s for s in statuses if s not in STATUS_KEYS]
        if unknown:
            raise _header_error(sheet, f"unknown status column(s): {', '.join(unknown)}", True)
        keys = [STATUS_KEYS[s] for s in statuses]
        if len(set(keys)) != len(keys):
            raise _header_error(sheet, "the same status appears in more than one column", True)
    else:
        if statuses:
            raise _header_error(sheet, "per-status columns found, but this filetype needs a single Required column", False)
        if "required_flag" not in meanings:
            raise _header_error(sheet, "no Required column found", False)


def _review_layout(llm: LLMClient, client: str, sheet: str, grid: list[GridRow], status_mode: bool) -> dict[str, Any]:
    """Phase 1: ask the LLM to describe the sheet; stop (asking for a header fix) on any doubt."""
    numbers = {r["row"] for r in grid}
    head = grid[:LAYOUT_HEAD_ROWS]
    log.info("Layout review: sending first %d of %d non-empty row(s)", len(head), len(grid))
    try:
        layout = llm.complete(
            LAYOUT_SYSTEM, build_layout_prompt(client, sheet, head, status_mode), lambda t: parse_layout(t, numbers)
        )
    except LLMError as exc:
        raise _header_error(sheet, f"the model could not describe the layout ({exc})", status_mode) from exc
    log.info("Layout review result: %s", _dumps({k: v for k, v in layout.items() if k != "ambiguities"}))
    check_layout(layout, sheet, status_mode)
    return layout


def _process_target(llm: LLMClient, client: str, requirement: Path, target: Target, out: Path) -> int:
    """Generate one metadata file. Returns the number of fields written.

    The file is written once, after every batch succeeded; on failure nothing is written and an existing file
    is left as it was.

    Raises:
        MetadataError: On any failure.
    """
    t0 = time.perf_counter()
    status_mode = is_status_filetype(target.filetype)
    log.info("%s: %s layout", target.label, "status" if status_mode else "non-status")
    sheet, grid = read_sheet_grid(requirement, target.sheet)
    layout = _review_layout(llm, client, sheet, grid, status_mode)

    by_row = {r["row"]: r for r in grid}
    header = by_row[layout["header_row"]]
    name_col = next(c for c, m in layout["columns"].items() if m == "field_name")
    flag_keys = _flag_columns(layout) if status_mode else ["required"]
    if status_mode:
        absent = [k for k in STATUS_OUTPUT_KEYS if k not in {STATUS_KEYS[s] for s in flag_keys}]
        if absent:
            log.warning("%s: no column for status(es) %s; written as false", target.label, ", ".join(absent))
    data_rows = [r for r in grid if r["row"] >= layout["first_data_row"]]
    batches = make_batches(data_rows, name_col)
    field_names = [str(r["cells"][name_col]) for r in data_rows if name_col in r["cells"]]
    log.info(
        "%s: %d data row(s) in %d batch(es); field-name column=%s",
        target.label, len(data_rows), len(batches), name_col,
    )

    seen: dict[str, int] = {}
    all_fields: list[dict[str, Any]] = []
    position = 0
    for n, batch in enumerate(batches, start=1):
        rows = {r["row"] for r in batch}
        span = f"rows {batch[0]['row']}-{batch[-1]['row']}"
        log.info("Batch %d/%d: %d row(s), %d chars, %s", n, len(batches), len(batch), sum(len(_dumps(r)) for r in batch), span)
        try:
            fields = llm.complete(
                EXTRACT_SYSTEM,
                build_extract_prompt(client, layout, header, batch, n, len(batches), field_names, status_mode),
                lambda t, rows=rows: parse_extraction(t, rows, flag_keys, field_names),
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
            f["entry"] = build_entry(f, status_mode)
        all_fields += fields
        log.info("Batch %d/%d done: %d field(s), %d total", n, len(batches), len(fields), position)

    if position == 0:
        raise MetadataError("no fields were extracted from the sheet")
    out.parent.mkdir(parents=True, exist_ok=True)
    write_fields(out, all_fields, status_mode)
    log.info("%s: complete, %d field(s) in %.2fs", out, position, time.perf_counter() - t0)
    return position


def run_metadata(
    client: str,
    client_dir: Path,
    product: str | None = None,
    filetype: str | None = None,
    pharmcode: str | None = None,
    force: bool = False,
    map_only: bool = False,
) -> Summary:
    """Generate inbound metadata files (stage 1) and map their fields to master fields (stage 2).

    A target whose output exists is skipped unless ``force``; an existing file with an unexpected header is
    skipped with a warning that ``--force`` is needed. A failing target is recorded and the others continue.
    Stage 2 only maps ``sp_status`` files (other filetypes keep blank mapping columns). With ``map_only`` just
    stage 2 runs on the existing files: only fields with blank mapping columns, or every field with ``force``.

    Args:
        client: Client name.
        client_dir: ``clients/<client>`` folder.
        product: Limit to this product (default: all under ``ib``).
        filetype: Limit to this file type (default: all).
        pharmcode: Limit to this pharmacy code (default: all).
        force: Regenerate files that already exist (``map_only``: remap every field).
        map_only: Run stage 2 only, on existing metadata files.

    Returns:
        A ``Summary`` of generated, skipped, failed and incomplete files.

    Raises:
        MetadataError: For problems that stop the whole run (config, requirement file, bad arguments, LLM setup).
    """
    from synth.services.mapping import MappingContext, MappingError, map_target

    t0 = time.perf_counter()
    log.info(
        "metadata (inbound) start: client=%s product=%s filetype=%s pharmcode=%s force=%s map_only=%s",
        client, product, filetype, pharmcode, force, map_only,
    )
    config_path = client_dir / "config.yaml"
    try:
        config = load_config(client_dir)
        requirement = None if map_only else Path(require_config_str(config, "ib_requirement", client_dir).strip())
    except DiscoverError as exc:
        raise MetadataError(str(exc)) from exc
    if requirement is not None and not requirement.is_file():
        raise MetadataError(f"Inbound requirement file not found: {requirement}")

    targets = resolve_targets(config, config_path, product, filetype, pharmcode)
    log.info("%d target(s): %s", len(targets), ", ".join(t.label for t in targets))
    if requirement is not None:
        log.info("Using inbound requirement file %s", requirement)

    summary = Summary()
    llm: LLMClient | None = None
    mapping_ctx: MappingContext | None = None
    try:
        for target in targets:
            out = output_path(client_dir, target)
            log.info("--- %s -> %s%s", target.label, out, "" if map_only else f" (sheet {target.sheet!r})")
            if map_only:
                if not out.is_file():
                    msg = f"Metadata file not found: {out}. Run 'metadata' without --map first."
                    log.error("%s failed: %s", target.label, msg)
                    summary.failed.append((target.label, msg))
                    continue
            elif out.exists() and not force:
                if existing_status(out) == "complete":
                    log.info("Skipping %s: already exists (use --force to regenerate, --map to remap)", out)
                else:
                    log.warning("Skipping %s: it exists but is unreadable or has an unexpected header. Use --force to regenerate it", out)
                    summary.incomplete.append(out)
                summary.skipped.append(out)
                continue
            if llm is None:
                try:
                    llm = LLMClient(LLMConfig.from_env())
                except (LLMError, ValueError) as exc:
                    raise MetadataError(f"LLM configuration problem: {exc}") from exc
            if not map_only:
                try:
                    _process_target(llm, client, requirement, target, out)
                except (MetadataError, LLMError) as exc:
                    log.error("%s failed: %s", target.label, exc)
                    summary.failed.append((target.label, str(exc)))
                    continue
                summary.generated.append(out)
            # ---- Stage 2: field -> master field mapping ----
            try:
                mapping_ctx = mapping_ctx or MappingContext.load(llm)
                result = map_target(mapping_ctx, client, target, out, remap_all=force or not map_only)
            except (MappingError, MetadataError, LLMError) as exc:
                log.error("%s mapping failed: %s", target.label, exc)
                summary.failed.append((target.label, f"mapping: {exc}"))
                continue
            if map_only:
                summary.generated.append(out)
            summary.review += [(target.label, name, master) for name, master in result.review]
            if result.failed_fields:
                summary.failed.append((
                    target.label,
                    f"mapping: {len(result.failed_fields)} field(s) not mapped after retries: {', '.join(result.failed_fields)}",
                ))
    finally:
        if llm is not None:
            llm.log_summary()

    log.info(
        "metadata finished in %.2fs: generated=%d skipped=%d failed=%d incomplete=%d",
        time.perf_counter() - t0, len(summary.generated), len(summary.skipped), len(summary.failed), len(summary.incomplete),
    )
    return summary
