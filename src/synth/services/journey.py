"""Patient journey generation: build scenarios from the status map sheet with the LLM into patient_journey.txt."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from synth.services.context import ROOT_MASTER_DIR
from synth.services.discover import (
    DiscoverError,
    load_config,
    read_sheet_rows,
    require_config_str,
)
from synth.utils.llm import LLMClient, LLMConfig, LLMError

log = logging.getLogger("synth.journey")

JOURNEY_FILE = "patient_journey.txt"
JOURNEY_HEADER = "id|category|category_desc|status|substatus|statuscode|substatuscode|pharmcode"
_COLUMNS = JOURNEY_HEADER.split("|")

STATUS_CODES = {"PENDING": "PD", "CANCELLED": "CA", "DENIED": "DN", "ACTIVE": "AC", "DISCONTINUED": "DS"}
TERMINAL = ("CANCELLED", "DISCONTINUED")
TYPE_ORDER = ("C", "D", "A")  # file order, same as the master file
TYPE_FINAL_STATUS = {"C": "CANCELLED", "D": "DISCONTINUED", "A": "ACTIVE"}
SHIPMENT = ("ACTIVE", "SHIPMENT")
NEW = ("PENDING", "NEW")
REQUIRED_SHIPMENTS = 10  # at least one journey must have exactly this many ACTIVE/SHIPMENT steps
MAX_ROUNDS = 20  # safety cap on LLM requests per run
MAX_STALLED_ROUNDS = 2  # stop when this many requests in a row cover no new pair
BATCH_SIZE = 12  # pairs per request. The proxy's output cap (8192 tokens) is shared with the model's reasoning
BATCH_MAX_JOURNEYS = 12
MAX_PURPOSE_CHARS = 200
MAX_DESC_CHARS = 200
_SUBSTATUS_RE = re.compile(r"[A-Z0-9_]+")
# Master scenarios shown to the LLM as format/style examples (only those whose steps exist in the status_map).
_EXAMPLE_CATEGORIES = ("C03", "D01", "D13", "A06", "A13")

Step = tuple[str, str]


class JourneyError(Exception):
    """User-facing failure; message is shown on the console and logged."""


@dataclass(frozen=True)
class Combo:
    """One valid (status, substatus) pair from the status_map sheet.

    Attributes:
        status: Upper-case status, e.g. ``ACTIVE``.
        substatus: Upper-case substatus, e.g. ``SHIPMENT``.
        purpose: Description from the sheet (may be empty).
        sps: Pharmacy codes for which the pair is valid.
        status_code: ``statuscode`` from the sheet (empty if the sheet has no such column).
        substatus_code: ``substatuscode`` from the sheet (empty if the sheet has no such column).
    """

    status: str
    substatus: str
    purpose: str
    sps: frozenset[str]
    status_code: str = ""
    substatus_code: str = ""

    @property
    def key(self) -> Step:
        """The (status, substatus) pair."""
        return self.status, self.substatus


@dataclass(frozen=True)
class Scenario:
    """One patient journey proposed by the LLM.

    Attributes:
        type: ``C`` (cancelled), ``D`` (discontinued) or ``A`` (active).
        description: Free-text description, becomes ``category_desc``.
        steps: Ordered (status, substatus) pairs.
    """

    type: str
    description: str
    steps: tuple[Step, ...]

    @property
    def shipments(self) -> int:
        """Number of ACTIVE/SHIPMENT steps."""
        return sum(1 for s in self.steps if s == SHIPMENT)


# --------------------------------------------------------------------------- status_map
_YES = {"1", "1.0", "Y", "YES", "TRUE", "T", "X"}
_NO = {"", "0", "0.0", "N", "NO", "FALSE", "F"}


def _flag(value: Any, where: str) -> int:
    """Return 1/0 for an SP availability cell (Y/YES/TRUE/1 = available; N/NO/FALSE/0/blank = not).

    Anything unparsable is 0 with a warning.
    """
    if value is None:
        return 0
    text = str(value).strip().upper()
    if text in _YES:
        return 1
    if text in _NO:
        return 0
    log.warning("%s: unparsable SP flag %r; treated as 0 (not available)", where, value)
    return 0


@dataclass(frozen=True)
class ColumnMap:
    """Which status_map sheet columns hold what (all names are stripped and case-folded).

    Attributes:
        status: Column with the status name (e.g. ``PENDING``).
        substatus: Column with the substatus name.
        status_code: Column with the status code, or ``None``.
        substatus_code: Column with the substatus code, or ``None``.
        purpose: Column with the description, or ``None``.
        sp_columns: Availability column per configured pharmcode that has one in the sheet.
        sheet_sp_columns: All availability columns of the sheet, in sheet order.
    """

    status: str
    substatus: str
    status_code: str | None
    substatus_code: str | None
    purpose: str | None
    sp_columns: dict[str, str]
    sheet_sp_columns: list[str]


def _fold(name: Any) -> str:
    return str(name).strip().casefold()


def _ordered_headers(rows: list[dict[str, Any]]) -> list[str]:
    """Headers of the sheet rows (original spelling) in first-seen order."""
    seen: dict[str, None] = {}
    for row in rows:
        for key in row:
            seen.setdefault(key, None)
    return list(seen)


def resolve_columns_by_name(headers: list[str], sp_codes: list[str]) -> ColumnMap | None:
    """Find the columns from well-known header names. Returns None when they cannot be found for sure.

    Names: ``status``/``substatus`` (codes in ``statuscode``/``substatuscode``), or the older
    ``status code``/``sub-status code`` (names, no codes). Availability columns are the headers equal to a
    configured pharmcode. At least one must exist.
    """
    folded = {_fold(h): h for h in headers}

    def has(*names: str) -> str | None:
        return next((n for n in names if n in folded), None)

    if "status" in folded and "substatus" in folded:
        status, sub = "status", "substatus"
        status_code = has("statuscode", "status_code")
        sub_code = has("substatuscode", "substatus_code", "sub-status code")
    elif "status code" in folded and "sub-status code" in folded:
        status, sub, status_code, sub_code = "status code", "sub-status code", None, None
    else:
        return None
    purpose = has("purpose", "description")
    sp_cols = {sp: _fold(sp) for sp in sp_codes if _fold(sp) in folded}
    if not sp_cols:
        return None
    sheet_sps = [c for c in folded if c in sp_cols.values()]
    return ColumnMap(status, sub, status_code, sub_code, purpose, sp_cols, sheet_sps)


_MAP_SYSTEM = (
    "You analyse spreadsheet layouts. You only return JSON text; you do not read, write or modify any file. "
    "Return valid JSON only."
)


def map_columns_with_llm(rows: list[dict[str, Any]], sp_codes: list[str], llm: LLMClient) -> ColumnMap:
    """Ask the LLM which sheet columns hold which status_map field, giving it the full sheet.

    Args:
        rows: All rows of the sheet from ``read_sheet_rows``.
        sp_codes: Pharmacy codes from the config.
        llm: Client used for the request (retries on invalid replies).

    Raises:
        JourneyError: If the LLM fails or never returns a usable mapping.
    """
    headers = _ordered_headers(rows)
    by_fold = {_fold(h): h for h in headers}
    prompt = f"""\
Below is a status map sheet for a specialty pharmacy: each row is one valid (status, substatus) pair.
Identify which column holds each field. Use column names EXACTLY as listed under "columns".

columns: {json.dumps(headers)}
configured pharmacy codes: {json.dumps(sp_codes)}

Fields:
- "status": column with the status NAME (e.g. PENDING, ACTIVE, CANCELLED).
- "substatus": column with the substatus NAME (e.g. NEW, SHIPMENT).
- "status_code": column with the short status CODE (e.g. PD, AC), or null if there is none.
- "substatus_code": column with the short substatus CODE (e.g. NE01), or null if there is none.
- "purpose": column with a description of the pair, or null.
- "sheet_sp_columns": ordered list of ALL columns that flag per-pharmacy availability (cells like Y/N or 1/0).
- "sp_columns": for each configured pharmacy code, the availability column for that pharmacy, or null if the sheet has none.

Return exactly: {{"status": "...", "substatus": "...", "status_code": null, "substatus_code": null, "purpose": null, "sheet_sp_columns": [], "sp_columns": {{}}}}

Sheet rows:
{json.dumps(rows, indent=0, default=str)}
"""

    def column(obj: dict[str, Any], key: str, required: bool) -> str | None:
        value = obj.get(key)
        if value is None:
            if required:
                raise ValueError(f"'{key}' is required")
            return None
        if not isinstance(value, str) or _fold(value) not in by_fold:
            raise ValueError(f"'{key}' = {value!r} is not a column of the sheet {headers}")
        return _fold(value)

    def parse(text: str) -> ColumnMap:
        obj = _load_json(text)
        if not isinstance(obj, dict):
            raise ValueError("top level must be an object")
        sheet_sps = obj.get("sheet_sp_columns")
        if not isinstance(sheet_sps, list) or not sheet_sps:
            raise ValueError("'sheet_sp_columns' must be a non-empty list of columns")
        sheet_sp_cols = []
        for c in sheet_sps:
            if not isinstance(c, str) or _fold(c) not in by_fold:
                raise ValueError(f"'sheet_sp_columns' entry {c!r} is not a column of the sheet {headers}")
            sheet_sp_cols.append(_fold(c))
        raw_sp = obj.get("sp_columns")
        if not isinstance(raw_sp, dict):
            raise ValueError("'sp_columns' must be an object")
        sp_cols: dict[str, str] = {}
        for sp in sp_codes:
            value = next((v for k, v in raw_sp.items() if _fold(k) == _fold(sp)), None)
            if value is None:
                continue
            if not isinstance(value, str) or _fold(value) not in by_fold:
                raise ValueError(f"'sp_columns'[{sp}] = {value!r} is not a column of the sheet {headers}")
            sp_cols[sp] = _fold(value)
        return ColumnMap(
            column(obj, "status", True), column(obj, "substatus", True),
            column(obj, "status_code", False), column(obj, "substatus_code", False),
            column(obj, "purpose", False), sp_cols, sheet_sp_cols,
        )  # type: ignore[arg-type]

    try:
        mapping = llm.complete(_MAP_SYSTEM, prompt, parse)
    except LLMError as exc:
        raise JourneyError(f"Could not map the status_map sheet columns with the LLM: {exc}") from exc
    log.info("status_map columns mapped by LLM: %s", mapping)
    return mapping


def _clean_substatus(raw: Any) -> str:
    """Reduce a possibly multi-name substatus cell to one upper-case name.

    Newline-separated aliases keep the first name. Space-separated ``<OLD> <NEW>`` keeps the last token
    (the sheet notes the old name was removed).
    """
    lines = [p.strip() for p in re.split(r"[\r\n]+", str(raw)) if p.strip()]
    if not lines:
        return ""
    tokens = lines[0].split()
    return (tokens[-1] if tokens else "").upper()


def normalize_status_map(
    rows: list[dict[str, Any]], sp_codes: list[str], llm: LLMClient | None = None
) -> list[Combo]:
    """Clean the status_map sheet rows into a unique list of valid combinations.

    Columns are found by well-known header names; when that fails, the LLM is given the full sheet
    and maps the columns. A configured pharmacy code with no column in the sheet borrows the
    availability of the first availability column of the sheet (warned). Status and substatus are
    upper-cased, multi-name substatus cells reduced to one name, duplicate pairs merged (first row
    wins), and rows that are not available for any SP dropped. Every change is logged as a warning.

    Args:
        rows: Rows from ``read_sheet_rows``.
        sp_codes: Pharmacy codes from the config.
        llm: Used to map the columns when the header names are not recognised.

    Returns:
        Combos in sheet order.

    Raises:
        JourneyError: If the columns cannot be found or no usable row remains.
    """
    headers = _ordered_headers(rows)
    cmap = resolve_columns_by_name(headers, sp_codes)
    if cmap is None:
        log.warning("status_map headers %s not recognised; asking the LLM to map the columns", headers)
        if llm is None:
            raise JourneyError(f"status_map sheet headers not recognised: {headers}")
        cmap = map_columns_with_llm(rows, sp_codes, llm)
    status_col, sub_col, purpose_col = cmap.status, cmap.substatus, cmap.purpose
    sp_cols = dict(cmap.sp_columns)
    for sp in sp_codes:
        if sp not in sp_cols:
            if not cmap.sheet_sp_columns:
                raise JourneyError(f"status_map sheet has no availability column to use for pharmacy {sp}")
            sp_cols[sp] = cmap.sheet_sp_columns[0]
            log.warning(
                "Pharmacy %s not found in the status_map sheet; using the availability of column %s instead",
                sp, next(h for h in headers if _fold(h) == cmap.sheet_sp_columns[0]),
            )

    prepared = [{_fold(k): v for k, v in row.items()} for row in rows]

    combos: dict[Step, Combo] = {}
    for n, row in enumerate(prepared, start=1):
        raw_status, raw_sub = row.get(status_col), row.get(sub_col)
        if raw_status is None or raw_sub is None:
            log.warning("status_map row %d skipped: blank status or substatus (%r, %r)", n, raw_status, raw_sub)
            continue
        status = str(raw_status).strip().upper()
        substatus = _clean_substatus(raw_sub)
        if str(raw_sub).strip().upper() != substatus:
            log.warning("status_map row %d: substatus %r reduced to %r", n, raw_sub, substatus)
        if status not in STATUS_CODES:
            log.warning("status_map row %d skipped: unknown status %r", n, raw_status)
            continue
        if not _SUBSTATUS_RE.fullmatch(substatus):
            log.warning("status_map row %d skipped: invalid substatus %r", n, raw_sub)
            continue

        where = f"status_map row {n} ({status}/{substatus})"
        sps = frozenset(sp for sp, col in sp_cols.items() if _flag(row.get(col), where))
        purpose = " ".join(str(row.get(purpose_col) or "").split())[:MAX_PURPOSE_CHARS] if purpose_col else ""
        status_code = str(row.get(cmap.status_code) or "").strip() if cmap.status_code else ""
        sub_code = str(row.get(cmap.substatus_code) or "").strip() if cmap.substatus_code else ""
        key = (status, substatus)
        if key in combos:
            if combos[key].sps != sps:
                log.warning("%s duplicates an earlier row with different SP flags; keeping the first", where)
            else:
                log.debug("%s duplicates an earlier row; ignored", where)
            continue
        combos[key] = Combo(status, substatus, purpose, sps, status_code, sub_code)

    usable = []
    for combo in combos.values():
        if not combo.sps:
            log.warning("%s/%s dropped: not available for any of %s", combo.status, combo.substatus, sp_codes)
        elif len(combo.sps) not in (1, len(sp_codes)):
            # pharmcode can only be ALL or one SP, so a pair valid for some-but-not-all SPs can never be written
            log.warning(
                "%s/%s dropped: valid for %s only; journeys can only be for ALL or exactly one of %s. "
                "Check the SP flags in the status_map sheet.",
                combo.status, combo.substatus, sorted(combo.sps), sp_codes,
            )
        else:
            usable.append(combo)
    if not usable:
        raise JourneyError("status_map sheet has no usable status/substatus rows")
    keys = {c.key for c in usable}
    for needed in (NEW, SHIPMENT):
        if needed not in keys:
            raise JourneyError(f"status_map sheet has no {needed[0]}/{needed[1]} row; cannot build journeys")
    log.info("status_map: %d row(s) -> %d usable combination(s)", len(rows), len(usable))
    return usable


# --------------------------------------------------------------------------- examples
def load_examples(combo_keys: set[Step], path: Path | None = None) -> list[dict[str, Any]]:
    """Read a few master scenarios to show the LLM the expected style.

    Only scenarios whose every step exists in ``combo_keys`` are returned. A missing or odd master
    file just means no examples (logged).
    """
    path = path or ROOT_MASTER_DIR / JOURNEY_FILE
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        log.warning("Cannot read master examples from %s: %s", path, exc)
        return []
    if not lines or lines[0].strip() != JOURNEY_HEADER:
        log.warning("Master file %s has an unexpected header; no examples used", path)
        return []

    grouped: dict[str, dict[str, Any]] = {}
    for line in lines[1:]:
        cells = line.split("|")
        if len(cells) != len(_COLUMNS):
            continue
        entry = grouped.setdefault(cells[1], {"type": cells[1][:1], "description": cells[2], "steps": []})
        entry["steps"].append(f"{cells[3]}/{cells[4]}")
    examples = []
    for cat in _EXAMPLE_CATEGORIES:
        entry = grouped.get(cat)
        if entry and all(tuple(x.split("/", 1)) in combo_keys for x in entry["steps"]):
            examples.append(entry)
    log.debug("Using %d master example scenario(s)", len(examples))
    return examples


# --------------------------------------------------------------------------- prompt
SYSTEM_PROMPT = (
    "You are a specialty-pharmacy patient-status data designer. "
    "You design realistic patient journeys as ordered lists of (status, substatus) pairs, "
    "using only the pairs you are given. Never invent pairs. "
    "You only return JSON text; you do not read, write or modify any file. "
    "Return valid JSON only."
)

_STATUS_MEANING = """\
Status meanings:
- PENDING: activity before or between dispenses (referral, benefits, prior auth, holds, outreach).
- ACTIVE: activity to identify or support dispensing. ACTIVE/SHIPMENT is a shipment made to the patient; ACTIVE/READY means the Rx is ready but not yet sent.
- DENIED: an insurance denial. It is NOT a termination, so something (appeal, other step) must follow it.
- CANCELLED: services terminated when NO dispense occurred (no ACTIVE/SHIPMENT before it).
- DISCONTINUED: services terminated when AT LEAST ONE dispense occurred (ACTIVE/SHIPMENT before it).\
"""


def _combos_json(combos: list[Combo]) -> str:
    """JSON list of status/substatus combinations (with purpose and valid pharmcodes) for the prompt."""
    return json.dumps(
        [{"status": c.status, "substatus": c.substatus, "purpose": c.purpose, "valid_for": sorted(c.sps)} for c in combos],
        indent=1,
    )


_OUTPUT_FORMAT = """\
Return exactly this JSON structure:
{
  "scenarios": [
    {
      "type": "A",
      "description": "Short description of the journey",
      "steps": ["PENDING/NEW", "PENDING/BENEFITS", "ACTIVE/READY", "ACTIVE/SHIPMENT"]
    }
  ]
}
Return JSON only. No Markdown or explanations.\
"""


def _rules(sp_label: str, with_ten: bool, max_journeys: int) -> str:
    """Rules section of the journey prompt; ``with_ten`` adds the required long-therapy journey."""
    ten = (
        f"- Include exactly one type A journey with EXACTLY {REQUIRED_SHIPMENTS} ACTIVE/SHIPMENT steps "
        "(long-term therapy, patient still active).\n"
        if with_ten
        else ""
    )
    return f"""\
Rules:
- "type" is C, D or A, decided by how the journey ends:
  C = ends CANCELLED, contains no ACTIVE/SHIPMENT step.
  D = ends DISCONTINUED, contains at least one ACTIVE/SHIPMENT step before it.
  A = still active: its last step has status ACTIVE, and it contains at least one ACTIVE/SHIPMENT step.
- Every journey starts with PENDING/NEW and PENDING/NEW appears nowhere else.
- Only use (status, substatus) pairs from the two lists. Spell them exactly as listed.
- CANCELLED / DISCONTINUED steps may only come at the end (one, or a short run of terminal steps such as INSURANCE_OON then TRANSFER_SP). Never put anything but terminal steps of the same status after one.
- Every pair in the "must use" list must appear in at least one journey. Use the "supporting" pairs for the other steps.
- Follow realistic order: benefits before prior auth, READY before the first shipment, appeal after a denial, holds resolved by later shipments, and so on.
- Be varied: different reasons and lengths (most 4 to 12 steps). Return at most {max_journeys} journeys, fewer if the "must use" pairs fit in fewer.
- Every description is one plain sentence under 100 characters, without the "|" character or line breaks.
{ten}- Pharmacy: {sp_label}\
"""


def build_prompt(
    batch: list[Combo],
    supporting: list[Combo],
    sp_codes: list[str],
    examples: list[dict[str, Any]] | None = None,
    with_ten: bool = False,
) -> str:
    """Build one generation prompt for a batch of pairs that share the same SP availability.

    Only status data is included. Keeping a batch to one SP group means the model never has to mix
    pharmacy rules, and keeping it small keeps each reply well under the output-token cap.

    Args:
        batch: Pairs that must be used (all valid for the same set of pharmacies).
        supporting: Other pairs valid for those pharmacies, usable as filler steps.
        sp_codes: Pharmacy codes from the config.
        examples: Master scenarios from ``load_examples`` (style/format only; may be empty).
        with_ten: Also ask for the journey with ``REQUIRED_SHIPMENTS`` shipments.
    """
    sps = batch[0].sps
    if len(sps) == len(sp_codes):
        sp_label = "all listed pairs are valid for every pharmacy, so these journeys apply to every pharmacy."
    else:
        sp_label = f"these pairs are valid only for {', '.join(sorted(sps))}; this journey applies to {', '.join(sorted(sps))} only."
    example_text = ""
    if examples:
        example_text = "Example journeys (style and format only):\n" + "\n".join(json.dumps(e) for e in examples) + "\n\n"
    return f"""\
Design synthetic patient journeys for a specialty-pharmacy status feed.

{_STATUS_MEANING}

"must use" pairs:
{_combos_json(batch)}

"supporting" pairs:
{_combos_json(supporting)}

{_rules(sp_label, with_ten, BATCH_MAX_JOURNEYS)}

{example_text}{_OUTPUT_FORMAT}
"""


def next_batch(missing: list[Combo], all_combos: list[Combo]) -> tuple[list[Combo], list[Combo]]:
    """Pick the next batch of uncovered pairs and the supporting pairs for it.

    The batch holds up to ``BATCH_SIZE`` pairs that share the SP set of the first uncovered pair.
    Supporting pairs are all other pairs valid for at least those pharmacies.
    """
    sps = missing[0].sps
    batch = [c for c in missing if c.sps == sps][:BATCH_SIZE]
    supporting = [c for c in all_combos if c not in batch and c.sps >= sps]
    return batch, supporting


# --------------------------------------------------------------------------- validate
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


def common_sps(steps: tuple[Step, ...], by_key: dict[Step, Combo]) -> frozenset[str]:
    """Pharmacies for which every step of the journey is valid."""
    sets = [by_key[s].sps for s in steps]
    return frozenset.intersection(*sets)


def _validate_scenario(sc: Scenario, where: str, by_key: dict[Step, Combo], sp_codes: list[str]) -> None:
    """Raise ValueError if the journey breaks a structural rule."""
    unknown = [s for s in sc.steps if s not in by_key]
    if unknown:
        raise ValueError(f"{where}: pair(s) not in status_map: {unknown}")
    if sc.steps[0] != NEW:
        raise ValueError(f"{where}: must start with PENDING/NEW, starts with {sc.steps[0]}")
    if any(s == NEW for s in sc.steps[1:]):
        raise ValueError(f"{where}: PENDING/NEW may only be the first step")

    first_terminal = next((i for i, s in enumerate(sc.steps) if s[0] in TERMINAL), None)
    if first_terminal is not None:
        tail = sc.steps[first_terminal:]
        if any(s[0] != tail[0][0] for s in tail):
            raise ValueError(f"{where}: only {tail[0][0]} steps may follow a {tail[0][0]} step")

    final = TYPE_FINAL_STATUS[sc.type]
    if sc.steps[-1][0] != final:
        raise ValueError(f"{where}: type {sc.type} must end with status {final}, ends with {sc.steps[-1][0]}")
    if sc.type == "A" and first_terminal is not None:
        raise ValueError(f"{where}: type A must not contain CANCELLED/DISCONTINUED steps")
    if sc.type == "C" and sc.shipments:
        raise ValueError(f"{where}: type C (cancelled) must not contain ACTIVE/SHIPMENT")
    if sc.type in ("D", "A") and not sc.shipments:
        raise ValueError(f"{where}: type {sc.type} must contain at least one ACTIVE/SHIPMENT")
    if sc.type == "D":
        # a terminal step must come after a shipment, never before
        if first_terminal is None or SHIPMENT not in sc.steps[:first_terminal]:
            raise ValueError(f"{where}: type D needs an ACTIVE/SHIPMENT before the DISCONTINUED step")

    sps = common_sps(sc.steps, by_key)
    if len(sps) != len(sp_codes) and len(sps) != 1:
        raise ValueError(
            f"{where}: steps are valid for {sorted(sps) or 'no pharmacy'} in common; "
            f"must be all of {sp_codes} or exactly one"
        )


def parse_and_validate(
    text: str,
    by_key: dict[Step, Combo],
    sp_codes: list[str],
    require_ten: bool,
) -> list[Scenario]:
    """Parse LLM output into validated scenarios. Raises ValueError (=> retry) on any problem.

    Args:
        text: Raw model response (JSON, optionally in a Markdown fence).
        by_key: Valid combinations keyed by (status, substatus).
        sp_codes: Pharmacy codes from the config.
        require_ten: Also require a journey with exactly ``REQUIRED_SHIPMENTS`` shipments.

    Returns:
        Scenarios in the order given; exact duplicates (same type and steps) are dropped.
    """
    data = _load_json(text)
    if not isinstance(data, dict) or not isinstance(data.get("scenarios"), list):
        raise ValueError("top level must be an object with a 'scenarios' list")
    if not data["scenarios"]:
        raise ValueError("'scenarios' is empty")

    out: list[Scenario] = []
    seen: set[tuple[str, tuple[Step, ...]]] = set()
    for i, raw in enumerate(data["scenarios"]):
        where = f"scenarios[{i}]"
        if not isinstance(raw, dict):
            raise ValueError(f"{where} must be an object")
        stype = str(raw.get("type", "")).strip().upper()
        if stype not in TYPE_FINAL_STATUS:
            raise ValueError(f"{where}.type must be C, D or A, got {raw.get('type')!r}")
        desc = raw.get("description")
        if not isinstance(desc, str) or not desc.strip():
            raise ValueError(f"{where}.description must be a non-empty string")
        desc = " ".join(desc.split())
        if "|" in desc or len(desc) > MAX_DESC_CHARS:
            raise ValueError(f"{where}.description contains '|' or is longer than {MAX_DESC_CHARS} chars")
        raw_steps = raw.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise ValueError(f"{where}.steps must be a non-empty list")
        steps: list[Step] = []
        for j, s in enumerate(raw_steps):
            if isinstance(s, str):
                s = s.split("/", 1)
            if not (isinstance(s, (list, tuple)) and len(s) == 2 and all(isinstance(x, str) for x in s)):
                raise ValueError(f'{where}.steps[{j}] must be a "STATUS/SUBSTATUS" string, got {s!r}')
            steps.append((s[0].strip().upper(), s[1].strip().upper()))

        sc = Scenario(stype, desc, tuple(steps))
        _validate_scenario(sc, where, by_key, sp_codes)
        if (sc.type, sc.steps) in seen:
            log.warning("%s duplicates an earlier journey; dropped", where)
            continue
        seen.add((sc.type, sc.steps))
        out.append(sc)

    if require_ten and not any(sc.shipments == REQUIRED_SHIPMENTS for sc in out):
        raise ValueError(f"no journey has exactly {REQUIRED_SHIPMENTS} ACTIVE/SHIPMENT steps")
    return out


def uncovered(scenarios: list[Scenario], combos: list[Combo]) -> list[Combo]:
    """Combinations that no journey uses yet."""
    used = {s for sc in scenarios for s in sc.steps}
    return [c for c in combos if c.key not in used]


# --------------------------------------------------------------------------- render
def build_rows(
    scenarios: list[Scenario], by_key: dict[Step, Combo], sp_codes: list[str], use_codes: bool = False
) -> list[str]:
    """Render scenarios as pipe-delimited rows (without header) in master-file format.

    Order is all C journeys, then D, then A. Category ids are numbered per type (``C01``...),
    ``id`` is contiguous from 1, and ``pharmcode`` is ``ALL`` or the single pharmacy valid for every
    step. By default ``status``/``substatus`` hold the names and ``statuscode``/``substatuscode`` are
    blank; with ``use_codes`` the codes from the sheet are written and the name columns are blank.

    Raises:
        JourneyError: If ``use_codes`` and a used pair has no code in the sheet.
    """
    ordered = [sc for t in TYPE_ORDER for sc in scenarios if sc.type == t]
    lines: list[str] = []
    counters = dict.fromkeys(TYPE_ORDER, 0)
    for sc in ordered:
        counters[sc.type] += 1
        category = f"{sc.type}{counters[sc.type]:02d}"
        sps = common_sps(sc.steps, by_key)
        pharmcode = "ALL" if len(sps) == len(sp_codes) else next(iter(sps))
        for status, sub in sc.steps:
            combo = by_key[(status, sub)]
            if use_codes:
                if not combo.status_code or not combo.substatus_code:
                    raise JourneyError(f"status_map sheet has no statuscode/substatuscode for {status}/{sub}")
                cells = ["", "", combo.status_code, combo.substatus_code]
            else:
                cells = [status, sub, "", ""]
            lines.append("|".join([str(len(lines) + 1), category, sc.description, *cells, pharmcode]))
    return lines


# --------------------------------------------------------------------------- file
def has_data_rows(path: Path) -> bool:
    """Return True if the journey file has anything below the header.

    Raises:
        JourneyError: If the file cannot be read or its header is not ``JOURNEY_HEADER``.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise JourneyError(f"Cannot read {path}: {exc}") from exc
    if not lines or lines[0].strip() != JOURNEY_HEADER:
        raise JourneyError(f"Unexpected header in {path}; expected '{JOURNEY_HEADER}'. Nothing written.")
    return any(line.strip() for line in lines[1:])


def write_journey_file(path: Path, lines: list[str]) -> None:
    """Replace the file with header + lines using a temp file and an atomic swap."""
    content = (JOURNEY_HEADER + "\n" + "\n".join(lines) + "\n").encode("utf-8")
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(content)
        os.replace(tmp, path)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise JourneyError(f"Cannot write {path}: {exc}") from exc
    log.info("Wrote %d row(s) to %s", len(lines), path)


# --------------------------------------------------------------------------- orchestration
def run_journey(client: str, client_dir: Path, force: bool = False, use_codes: bool = False) -> int:
    """Generate patient journeys from the status_map sheet and write patient_journey.txt.

    Skips (returns 0, no LLM call) when the file already has data rows, unless ``force``.

    Args:
        client: Client name (used in logs).
        client_dir: ``clients/<client>`` folder.
        force: Regenerate even when the file already has data rows.
        use_codes: Write statuscode/substatuscode from the sheet instead of status/substatus names.

    Returns:
        Number of rows written (0 if skipped).

    Raises:
        JourneyError: On any input, LLM, validation or file failure.
    """
    t0 = time.perf_counter()
    log.info("patient journey generation start: client=%s force=%s", client, force)

    path = client_dir / "master_data" / JOURNEY_FILE
    if not path.is_file():
        raise JourneyError(f"{path} not found; cannot add patient journeys.")
    if has_data_rows(path) and not force:
        log.info("%s already has data rows; skipped (use -stf to regenerate)", path)
        return 0

    try:
        config = load_config(client_dir)
        main_req = Path(require_config_str(config, "main_requirement", client_dir).strip())
        sheet = require_config_str(config, "status_map_sheet", client_dir)
    except DiscoverError as exc:
        raise JourneyError(str(exc)) from exc
    sp_codes = config.get("sp_pharmcodes")
    if not isinstance(sp_codes, list) or not sp_codes or not all(isinstance(s, str) and s.strip() for s in sp_codes):
        raise JourneyError(f"'sp_pharmcodes' in {client_dir / 'config.yaml'} must be a non-empty list of codes")
    sp_codes = [s.strip().upper() for s in sp_codes]
    if not main_req.is_file():
        raise JourneyError(f"Requirements file not found: {main_req}")

    try:
        rows = read_sheet_rows(main_req, sheet)
    except DiscoverError as exc:
        raise JourneyError(str(exc)) from exc
    try:
        llm = LLMClient(LLMConfig.from_env())
    except (LLMError, ValueError) as exc:
        raise JourneyError(f"LLM configuration problem: {exc}") from exc

    combos = normalize_status_map(rows, sp_codes, llm)
    by_key = {c.key: c for c in combos}
    if use_codes:
        no_code = [c for c in combos if not c.status_code or not c.substatus_code]
        if no_code:
            raise JourneyError(
                "-cd/--code needs statuscode/substatuscode in the status_map sheet, missing for: "
                + ", ".join(f"{c.status}/{c.substatus}" for c in no_code[:10])
                + ". Nothing written."
            )

    try:
        examples = load_examples(set(by_key))
        scenarios: list[Scenario] = []
        stalled = 0
        for round_no in range(1, MAX_ROUNDS + 1):
            missing = uncovered(scenarios, combos)
            if not missing:
                break
            batch, supporting = next_batch(missing, combos)
            first = not scenarios  # the first request must also deliver the long (10-shipment) journey
            log.info(
                "Request %d: %d pair(s) uncovered, asking for %d (%s): %s",
                round_no, len(missing), len(batch), "/".join(sorted(batch[0].sps)),
                ", ".join(f"{c.status}/{c.substatus}" for c in batch),
            )
            extra = llm.complete(
                SYSTEM_PROMPT,
                build_prompt(batch, supporting, sp_codes, examples if first else None, with_ten=first),
                lambda t, first=first: parse_and_validate(t, by_key, sp_codes, require_ten=first),
            )
            known = {(s.type, s.steps) for s in scenarios}
            scenarios += [s for s in extra if (s.type, s.steps) not in known]
            now_missing = uncovered(scenarios, combos)
            stalled = stalled + 1 if len(now_missing) >= len(missing) else 0
            log.info("Request %d: %d journey(s) in total, %d pair(s) still uncovered", round_no, len(scenarios), len(now_missing))
            if stalled >= MAX_STALLED_ROUNDS:
                log.error("No progress after %d request(s) in a row; stopping", stalled)
                break
    except LLMError as exc:
        raise JourneyError(str(exc)) from exc
    finally:
        llm.log_summary()

    missing = uncovered(scenarios, combos)
    if missing:
        raise JourneyError(
            "Journeys do not cover these status_map pair(s) after all LLM requests: "
            + ", ".join(f"{c.status}/{c.substatus}" for c in missing)
            + ". Nothing written."
        )

    lines = build_rows(scenarios, by_key, sp_codes, use_codes)
    write_journey_file(path, lines)
    log.info(
        "patient journey generation done: %d journey(s), %d row(s) in %.2fs",
        len(scenarios), len(lines), time.perf_counter() - t0,
    )
    return len(lines)
