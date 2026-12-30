"""Product discovery: read the product details sheet, extract rows with the LLM, append to product.txt."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import openpyxl
import yaml
from openpyxl.utils import get_column_letter

from synth.utils.llm import LLMClient, LLMConfig, LLMError

log = logging.getLogger("synth.discover")

PRODUCT_HEADER = "id|product|ndc|quantity|daysupply|unitmeasure|transtype|medication"
_COLUMNS = PRODUCT_HEADER.split("|")
_NDC_RE = re.compile(r"\d{11}")
_INT_FIELDS = ("quantity", "daysupply")
_STR_FIELDS = ("unitmeasure", "transtype", "medication")
_ROW_FIELDS = ("product", "ndc", *_INT_FIELDS, *_STR_FIELDS)
DEFAULT_TRANSTYPE = "COM"
DEFAULT_QUANTITY = 1
DEFAULT_DAYSUPPLY = 1
DEFAULT_UNITMEASURE = "tablet"
_PLACEHOLDER_PREFIXES = ("add ", "inbound excel requirement path", "outbound excel requirement path", "main excel requriement path")


class DiscoverError(Exception):
    """User-facing failure; message is shown on the console and logged."""


@dataclass(frozen=True)
class Inputs:
    """Resolved source of the product data.

    Attributes:
        main_requirements: Path to the requirements Excel file.
        product_sheet: Name of the sheet listing the products.
    """

    main_requirements: Path
    product_sheet: str


# --------------------------------------------------------------------------- inputs
def load_config(client_dir: Path) -> dict[str, Any]:
    """Load ``clients/<client>/config.yaml`` as a mapping.

    Raises:
        DiscoverError: If the file is missing, unreadable, or not a YAML mapping.
    """
    config_path = client_dir / "config.yaml"
    if not config_path.is_file():
        raise DiscoverError(f"Client config not found: {config_path}")
    try:
        config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError, UnicodeDecodeError) as exc:
        raise DiscoverError(f"Cannot read {config_path}: {exc}") from exc
    if not isinstance(config, dict):
        raise DiscoverError(f"{config_path} must contain a YAML mapping")
    return config


def require_config_str(config: dict[str, Any], key: str, client_dir: Path) -> str:
    """Return config[key] if it is a filled-in string (not blank, not an onboard placeholder).

    The value is returned unstripped; callers strip paths but keep sheet names as written.

    Raises:
        DiscoverError: If the key is missing, not a string, blank, or still a placeholder.
    """
    config_path = client_dir / "config.yaml"
    if key not in config:
        raise DiscoverError(f"Key '{key}' is missing in {config_path}")
    value = config[key]
    if not isinstance(value, str) or not value.strip() or value.strip().lower().startswith(_PLACEHOLDER_PREFIXES):
        raise DiscoverError(f"Key '{key}' in {config_path} is not filled in with a valid value (got {value!r})")
    log.debug("config %s = %r", key, value)
    return value


def resolve_inputs(client_dir: Path) -> Inputs:
    """Read the Excel file path and sheet name from the client's config.yaml.

    Args:
        client_dir: ``clients/<client>`` folder.

    Returns:
        The resolved ``Inputs``.

    Raises:
        DiscoverError: If the config is missing/invalid, a required key is absent,
            a value is blank or still a placeholder, or the Excel file does not exist.
    """
    config = load_config(client_dir)
    path = Path(require_config_str(config, "main_requirement", client_dir).strip())
    sheet = require_config_str(config, "product_details_sheet", client_dir)  # sheet names may have spaces
    if not path.is_file():
        raise DiscoverError(f"Requirements file not found: {path}")
    return Inputs(path, sheet)


# --------------------------------------------------------------------------- excel
def _find_sheet(wb: openpyxl.Workbook, name: str) -> str:
    """Return the workbook's actual sheet name for ``name``.

    Exact match first, then a unique case/whitespace-insensitive match (with a warning).

    Raises:
        DiscoverError: If no sheet, or more than one sheet, matches loosely.
    """
    if name in wb.sheetnames:
        return name
    wanted = name.strip().casefold()
    matches = [s for s in wb.sheetnames if s.strip().casefold() == wanted]
    if len(matches) == 1:
        log.warning("Sheet %r not found exactly; using %r", name, matches[0])
        return matches[0]
    raise DiscoverError(f"Sheet {name!r} not found. Available sheets: {wb.sheetnames}")


def read_sheet_rows(path: Path, sheet_name: str) -> list[dict[str, Any]]:
    """Return data rows as dicts keyed by header. Title rows above the header are skipped.

    Header row = first row with at least 3 non-empty cells. Empty cells are omitted.
    Columns without a header are keyed 'column_<letter>' so no source data is dropped.
    Duplicate headers get a '_2', '_3', ... suffix. String values are stripped.

    Args:
        path: Excel file to read (values, not formulas).
        sheet_name: Sheet to read; matched leniently (see ``_find_sheet``).

    Returns:
        One dict per non-empty data row, in sheet order.

    Raises:
        DiscoverError: If the file cannot be opened, the sheet is missing, or no
            header row / data rows are found.
    """
    log.info("Reading %s", path)
    t0 = time.perf_counter()
    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise DiscoverError(f"Cannot open Excel file {path}: {exc}") from exc
    try:
        actual = _find_sheet(wb, sheet_name)
        all_rows = list(wb[actual].iter_rows(values_only=True))
    finally:
        wb.close()

    def filled(row: tuple) -> list[bool]:
        """Flag which cells of the row are non-blank."""
        return [c is not None and str(c).strip() != "" for c in row]

    header_idx = next((i for i, r in enumerate(all_rows) if sum(filled(r)) >= 3), None)
    if header_idx is None:
        raise DiscoverError(f"No header row (a row with 3+ filled cells) found in sheet {actual!r}")

    headers: list[str] = []
    for col, cell in enumerate(all_rows[header_idx], start=1):
        h = str(cell).strip() if cell is not None and str(cell).strip() else f"column_{get_column_letter(col)}"
        base, n = h, 2
        while h in headers:
            h, n = f"{base}_{n}", n + 1
        headers.append(h)

    rows: list[dict[str, Any]] = []
    for r in all_rows[header_idx + 1:]:
        row = {
            headers[i]: (v.strip() if isinstance(v, str) else v)
            for i, v in enumerate(r[: len(headers)])
            if v is not None and str(v).strip() != ""
        }
        if row:
            rows.append(row)
    log.info(
        "Sheet %r: %d total rows, header at row %d, columns=%s, %d data rows (%.2fs)",
        actual, len(all_rows), header_idx + 1, headers, len(rows), time.perf_counter() - t0,
    )
    if not rows:
        raise DiscoverError(f"Sheet {actual!r} has no data rows below the header")
    return rows


# --------------------------------------------------------------------------- prompt
def build_prompt(client: str, raw_rows: list[dict[str, Any]]) -> tuple[str, str]:
    """Build the extraction prompt. Only the sheet rows are sent; no file content or paths.

    Args:
        client: Client name, included in the prompt.
        raw_rows: Sheet rows from ``read_sheet_rows``, embedded as JSON.

    Returns:
        ``(system, prompt)`` strings to pass to ``LLMClient.complete``.
    """
    system = (
        "You are a healthcare data extraction assistant. "
        "Extract unique products, their NDCs, and associated "
        "dispensing details from Excel sheet rows. "
        "Use only source data. Never infer or fabricate values. "
        "You only return JSON text; you do not read, write or modify any file. "
        "Return valid JSON only."
    )

    prompt = f"""
Client: {client}

Input rows:
{json.dumps(raw_rows, default=str, indent=2)}

Extract product rows with their NDC data.

Rules:
1. Preserve source product names exactly and keep first-seen order.
2. Return one entry per unique combination of product + NDC + transtype.
3. Normalize NDCs to 11 digits without hyphens.
    Use correct segment-based NDC normalization; do not blindly
    prepend zeros when segment information is unavailable.
    Skip any entry whose NDC is unavailable or cannot be normalized to 11 digits.
4. If a product + NDC + transtype combination occurs multiple times, retain the first row's values.
5. Extract quantity, daysupply, unitmeasure, transtype and medication for each entry.
6. Use null for missing values. Never infer or calculate values, except as allowed in rule 8.
7. Do not invent products, NDCs, or metadata.
8. "quantity" and "daysupply" MUST be a single JSON integer (e.g. 4) or null. Never return strings, lists, ranges, or formulas.
    - If the source holds a list or rule (e.g. "2, 3, 5, 6, 7 OR Any multiple of 4"), use the FIRST plain integer that appears ("2").
    - If the source is a formula or expression with no literal number (e.g. "Quantity x 7"), calculate based on the formula, but it must be an integer.
    - If the source has a number with units or text (e.g. "28 days"), return only the integer (28).
9. "unitmeasure", "transtype" and "medication" are strings or null. If the source holds multiple options, use the first one.
10. "transtype" is the transaction/program type (e.g. COM, PAP, BRG, Non-Com). Only fill it if the source states it, otherwise null.
11. "medication" is the medication name only if the source states it, otherwise null.
12. Values must not contain the "|" character or line breaks.

Return exactly this JSON structure:
{{
  "rows": [
    {{
      "product": "Arcalyst",
      "ndc": "73604091404",
      "quantity": 4,
      "daysupply": 28,
      "unitmeasure": "EA",
      "transtype": "COM",
      "medication": "Arcalyst"
    }}
  ]
}}

Return JSON only. No Markdown or explanations.
"""
    return system, prompt


# --------------------------------------------------------------------------- response handling
def _check_text(value: Any, where: str) -> None:
    """Raise ValueError if a text value would corrupt the pipe-delimited file."""
    if "|" in value or "\n" in value or "\r" in value:
        raise ValueError(f"{where} contains '|' or a line break: {value!r}")


def parse_and_validate(text: str) -> list[dict[str, Any]]:
    """Parse LLM output and validate it. Raises ValueError (=> retry) on any problem.

    Accepts JSON optionally wrapped in a Markdown fence. Checks: non-empty product,
    11-digit NDC, quantity/daysupply integer-or-null, other fields string-or-null,
    and no '|' / line breaks in text. Defaults are applied here, in code: quantity
    -> 1, daysupply -> 1, unitmeasure -> 'tablet', transtype -> 'COM', medication
    -> product name. Duplicate (product, ndc, transtype) rows keep the first
    occurrence; unexpected keys are dropped with a warning.

    Args:
        text: Raw model response.

    Returns:
        Cleaned list of row dicts with every key in ``_ROW_FIELDS``.

    Raises:
        ValueError: If the text is not valid JSON or violates any check above.
    """
    body = text.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", body, re.DOTALL)
    if fence:  # tolerate a stray Markdown fence even though the prompt forbids it
        log.warning("LLM wrapped JSON in a Markdown fence; stripping it")
        body = fence.group(1)
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ValueError(f"not valid JSON ({exc})") from exc

    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        raise ValueError("top level must be an object with a 'rows' list")
    if not data["rows"]:
        raise ValueError("'rows' is empty")

    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for i, r in enumerate(data["rows"]):
        where = f"rows[{i}]"
        if not isinstance(r, dict):
            raise ValueError(f"{where} must be an object")
        extra = set(r) - set(_ROW_FIELDS)
        if extra:
            log.warning("%s: dropping unexpected keys %s", where, sorted(extra))

        product = r.get("product")
        if not isinstance(product, str) or not product.strip():
            raise ValueError(f"{where}.product must be a non-empty string")
        product = product.strip()
        _check_text(product, f"{where}.product")

        ndc = r.get("ndc")
        if not isinstance(ndc, str) or not _NDC_RE.fullmatch(ndc):
            raise ValueError(f"{where} ({product}): ndc {ndc!r} is not 11 digits")

        row: dict[str, Any] = {"product": product, "ndc": ndc}
        for f in _INT_FIELDS:
            v = r.get(f)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
                raise ValueError(f"{where} ({product}/{ndc}).{f} must be an integer or null, got {v!r}")
            row[f] = v
        for f in _STR_FIELDS:
            v = r.get(f)
            if v is not None and not isinstance(v, str):
                raise ValueError(f"{where} ({product}/{ndc}).{f} must be a string or null, got {v!r}")
            v = v.strip() if v is not None else None
            if v:
                _check_text(v, f"{where}.{f}")
            row[f] = v or None

        for f, default in (("quantity", DEFAULT_QUANTITY), ("daysupply", DEFAULT_DAYSUPPLY),
                           ("unitmeasure", DEFAULT_UNITMEASURE)):
            if row[f] is None:  # not a falsiness check: a 0 from the source is kept
                log.debug("%s/%s: %s not in source; defaulting to %s", product, ndc, f, default)
                row[f] = default

        if not row["transtype"]:
            log.debug("%s/%s: transtype not in source; defaulting to %s", product, ndc, DEFAULT_TRANSTYPE)
        if not row["medication"]:
            log.debug("%s/%s: medication not in source; defaulting to product name", product, ndc)
        row["transtype"] = row["transtype"] or DEFAULT_TRANSTYPE
        row["medication"] = row["medication"] or product

        key = (product, ndc, row["transtype"].casefold())
        if key in seen:
            log.warning("Duplicate row %s ignored (first occurrence kept)", key)
            continue
        seen.add(key)
        out.append(row)
    return out


# --------------------------------------------------------------------------- output
def _row_key(product: str, ndc: str, transtype: str) -> tuple[str, str, str]:
    """Identity of a product row: exact product and NDC, case-insensitive transtype."""
    return product, ndc, transtype.casefold()


def _format_line(row_id: int, row: dict[str, Any]) -> str:
    """Render one row in the product.txt column order; None becomes empty."""
    cells = [row_id, row["product"], row["ndc"], row["quantity"], row["daysupply"],
             row["unitmeasure"], row["transtype"], row["medication"]]
    return "|".join("" if c is None else str(c) for c in cells)


def merge_into_product_file(path: Path, rows: list[dict[str, Any]]) -> int:
    """Append new rows to product.txt. This is the ONLY code that writes the file.

    Existing content is never altered: the header must match ``PRODUCT_HEADER``,
    existing rows must be well formed, and only rows whose (product, ndc, transtype)
    are not already present are appended, with ids continuing from the highest
    existing id. The result is written to a temp file and swapped in; afterwards the
    original bytes must still be an exact prefix, otherwise the original is restored.

    Args:
        path: ``clients/<client>/master_data/product.txt``.
        rows: Validated rows from ``parse_and_validate``.

    Returns:
        Number of rows appended (0 means the file was not touched).

    Raises:
        DiscoverError: If the file is missing/malformed or writing/verification fails.
    """
    try:
        snapshot = path.read_bytes()
        text = snapshot.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DiscoverError(f"Cannot read {path}: {exc}") from exc

    lines = text.splitlines()
    if not lines or lines[0].strip() != PRODUCT_HEADER:
        raise DiscoverError(f"Unexpected header in {path}; expected '{PRODUCT_HEADER}'. Nothing written.")

    existing: set[tuple[str, str, str]] = set()
    max_id = 0
    for n, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        cells = line.split("|")
        if len(cells) != len(_COLUMNS) or not cells[0].strip().isdigit():
            raise DiscoverError(f"Malformed line {n} in {path}: {line!r}. Fix it manually; nothing written.")
        max_id = max(max_id, int(cells[0]))
        existing.add(_row_key(cells[1], cells[2], cells[6]))
    log.debug("%s: %d existing row(s), max id=%d, %d incoming row(s)", path, len(existing), max_id, len(rows))

    new_lines: list[str] = []
    for row in rows:
        key = _row_key(row["product"], row["ndc"], row["transtype"])
        if key in existing:
            log.debug("Skipping %s: already present in %s", key, path)
            continue
        existing.add(key)
        max_id += 1
        new_lines.append(_format_line(max_id, row))

    if not new_lines:
        log.info("No new product rows to add to %s; file left untouched", path)
        return 0

    prefix = snapshot if (not snapshot or snapshot.endswith(b"\n")) else snapshot + b"\n"
    new_bytes = prefix + ("\n".join(new_lines) + "\n").encode("utf-8")

    tmp = path.with_name(path.name + ".tmp")
    try:
        log.debug("Writing %d byte(s) via %s (original %d byte(s))", len(new_bytes), tmp, len(snapshot))
        tmp.write_bytes(new_bytes)
        os.replace(tmp, path)
        after = path.read_bytes()
        if after != new_bytes or not after.startswith(snapshot):
            raise DiscoverError("verification failed: existing content changed")
        log.debug("Verified %s: original content intact, %d line(s) appended", path, len(new_lines))
    except Exception as exc:  # noqa: BLE001 - restore, then report
        log.debug("Write/verify failed (%s); restoring %s from in-memory backup", exc, path)
        try:
            path.write_bytes(snapshot)
            tmp.unlink(missing_ok=True)
        except OSError:
            log.exception("Could not restore %s from backup", path)
            raise DiscoverError(f"Write to {path} failed AND restore failed; check the file manually: {exc}") from exc
        raise DiscoverError(f"Write to {path} failed; original restored: {exc}") from exc

    log.info("Appended %d row(s) to %s", len(new_lines), path)
    return len(new_lines)


# --------------------------------------------------------------------------- orchestration
def has_data_rows(path: Path) -> bool:
    """Return True if product.txt has anything below the header.

    Raises:
        DiscoverError: If the file cannot be read or its header is not ``PRODUCT_HEADER``.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise DiscoverError(f"Cannot read {path}: {exc}") from exc
    if not lines or lines[0].strip() != PRODUCT_HEADER:
        raise DiscoverError(f"Unexpected header in {path}; expected '{PRODUCT_HEADER}'. Nothing written.")
    return any(line.strip() for line in lines[1:])


def run_discover(client: str, client_dir: Path, force: bool = False) -> int:
    """Read the product sheet, ask the LLM for rows, and append them to product.txt.

    Skips (returns 0, no LLM call) when product.txt already has data rows, unless ``force``.

    Args:
        client: Client name (used in the prompt and logs).
        client_dir: ``clients/<client>`` folder.
        force: Run the extraction even when product.txt already has data rows.

    Returns:
        Number of rows appended to product.txt.

    Raises:
        DiscoverError: On any input, LLM, validation or file failure.
    """
    t0 = time.perf_counter()
    log.info("product discovery start: client=%s force=%s", client, force)
    product_file = client_dir / "master_data" / "product.txt"
    if not product_file.is_file():
        raise DiscoverError(f"{product_file} not found; cannot add product data.")

    if has_data_rows(product_file) and not force:
        log.info("%s already has data rows; skipped (use -pf to re-run)", product_file)
        return 0

    inputs = resolve_inputs(client_dir)
    log.info("Using file=%s sheet=%r", inputs.main_requirements, inputs.product_sheet)
    sheet_rows = read_sheet_rows(inputs.main_requirements, inputs.product_sheet)

    try:
        llm = LLMClient(LLMConfig.from_env())
    except (LLMError, ValueError) as exc:
        raise DiscoverError(f"LLM configuration problem: {exc}") from exc

    system, prompt = build_prompt(client, sheet_rows)
    try:
        rows = llm.complete(system, prompt, parse_and_validate)
    except LLMError as exc:
        raise DiscoverError(str(exc)) from exc
    finally:
        llm.log_summary()
    log.info("LLM extracted %d row(s)", len(rows))

    added = merge_into_product_file(product_file, rows)
    log.info("product discovery done: %d row(s) added in %.2fs", added, time.perf_counter() - t0)
    return added
