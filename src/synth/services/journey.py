"""Patient journey generation: build scenarios from the status map sheet with the LLM into patient_journey.txt."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, replace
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
ROLES_FILE = "journey_roles.json"
JOURNEY_HEADER = "id|category|category_desc|status|substatus|statuscode|substatuscode|pharmcode"
_COLUMNS = JOURNEY_HEADER.split("|")

TERMINAL = ("CANCELLED", "DISCONTINUED")
TYPE_ORDER = ("C", "D", "A")  # file order, same as the master file
TYPE_FINAL_STATUS = {"C": "CANCELLED", "D": "DISCONTINUED", "A": "ACTIVE"}
SHIPMENT = ("ACTIVE", "SHIPMENT")
REQUIRED_SHIPMENTS = 10  # at least one journey must have exactly this many ACTIVE/SHIPMENT steps
MAX_ROUNDS = 20  # minimum cap on journey requests per run; larger sheets get two per batch of pairs
MAX_STALLED_ROUNDS = 2  # stop when this many requests in a row cover no new pair
BATCH_SIZE = 12  # pairs per request. The proxy's output cap (8192 tokens) is shared with the model's reasoning
BATCH_MAX_JOURNEYS = 12
MAX_PURPOSE_CHARS = 200
MAX_DESC_CHARS = 200
# Master scenarios shown to the LLM as format/style examples (only those whose steps exist in the status_map).
_EXAMPLE_CATEGORIES = ("C03", "D01", "D13", "A06", "A13")

Step = tuple[str, str]


class JourneyError(Exception):
    """User-facing failure; message is shown on the console and logged."""


@dataclass(frozen=True)
class Combo:
    """One valid (status, substatus) pair from the status_map sheet.

    Attributes:
        status: Status exactly as in the sheet, e.g. ``Active``.
        substatus: Substatus exactly as in the sheet, e.g. ``Shipped``.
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
        sp: Pharmacy the journey was made for.
        shipments: Number of steps that are that pharmacy's shipment pair.
    """

    type: str
    description: str
    steps: tuple[Step, ...]
    sp: str
    shipments: int


@dataclass(frozen=True)
class Roles:
    """The pair each pharmacy's journeys start with, and the pair that means "shipment" for it."""

    starts: dict[str, Step]
    shipments: dict[str, Step]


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


def _cell(value: Any, where: str) -> str:
    """The sheet value exactly as written (outer spaces aside); it must fit in one pipe-delimited cell."""
    text = "" if value is None else str(value).strip()
    if any(ch in text for ch in "|\r\n"):
        raise JourneyError(
            f"{where}: value {text!r} contains '|' or a line break, which patient_journey.txt cannot hold. "
            "Correct the sheet; client values are never changed automatically."
        )
    return text


def normalize_status_map(
    rows: list[dict[str, Any]], sp_codes: list[str], llm: LLMClient | None = None
) -> list[Combo]:
    """Turn the status_map sheet rows into a unique list of combinations, keeping every value as written.

    Columns are found by well-known header names; when that fails, the LLM is given the full sheet
    and maps the columns. A configured pharmacy code with no column in the sheet borrows the
    availability of the first availability column of the sheet (warned). Status and substatus are
    never trimmed, re-cased or dropped for their spelling: pairs differing only in case stay separate.
    Rows repeating an exact pair are merged (pharmacy flags combined). Pairs flagged for no pharmacy
    cannot be written and are skipped with a warning.

    Args:
        rows: Rows from ``read_sheet_rows``.
        sp_codes: Pharmacy codes from the config.
        llm: Used to map the columns when the header names are not recognised.

    Returns:
        Combos in sheet order.

    Raises:
        JourneyError: If the columns cannot be found, a value cannot be written, or no usable row remains.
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
        where = f"status_map row {n}"
        status, substatus = _cell(row.get(status_col), where), _cell(row.get(sub_col), where)
        if not status or not substatus:
            log.warning("%s skipped: blank status or substatus (%r, %r)", where, status, substatus)
            continue
        sps = frozenset(sp for sp, col in sp_cols.items() if _flag(row.get(col), f"{where} ({status}/{substatus})"))
        purpose = " ".join(str(row.get(purpose_col) or "").split())[:MAX_PURPOSE_CHARS] if purpose_col else ""
        status_code = _cell(row.get(cmap.status_code), where) if cmap.status_code else ""
        sub_code = _cell(row.get(cmap.substatus_code), where) if cmap.substatus_code else ""
        key = (status, substatus)
        if key in combos:
            first = combos[key]
            log.debug("%s repeats %s/%s; pharmacy flags combined", where, status, substatus)
            combos[key] = replace(first, sps=first.sps | sps)
            continue
        combos[key] = Combo(status, substatus, purpose, sps, status_code, sub_code)

    usable = []
    for combo in combos.values():
        if combo.sps:
            usable.append(combo)
        else:
            log.warning("%s/%s skipped: not flagged for any of %s", combo.status, combo.substatus, sp_codes)
    if not usable:
        raise JourneyError("status_map sheet has no usable status/substatus rows")
    log.info("status_map: %d row(s) -> %d combination(s)", len(rows), len(usable))
    return usable


# --------------------------------------------------------------------------- start / shipment pairs
def _is(combo: Combo, status: str, substatus: str | None = None) -> bool:
    """Case-insensitive test of a combo's status (and substatus)."""
    return combo.status.upper() == status and (substatus is None or combo.substatus.upper() == substatus)


def _pairs_json(combos: list[Combo], ids: dict[Step, int]) -> str:
    """One compact JSON object per line: id, status, substatus and purpose (if any)."""
    return "\n".join(
        json.dumps({"id": ids[c.key], "status": c.status, "substatus": c.substatus}
                   | ({"purpose": c.purpose} if c.purpose else {}))
        for c in combos
    )


_ROLE_MEANING = {
    "start": "the pair that best represents a brand-new referral or prescription arriving at the pharmacy "
             "(the first step of every patient journey)",
    "shipment": "the pair that best represents medication actually shipped / dispensed to the patient "
                "(not merely scheduled or ready)",
}


def pick_roles(combos: list[Combo], sp_codes: list[str], llm: LLMClient | None = None) -> Roles:
    """Decide each pharmacy's journey start pair and shipment pair.

    PENDING/NEW and ACTIVE/SHIPMENT (any case) are used where the pharmacy has them. Otherwise the LLM
    picks the best substitute among that pharmacy's own pairs. A pharmacy with no pair that could start
    a journey except its shipment pair starts with that; one with no ACTIVE pair has no shipment pair.

    Raises:
        JourneyError: If a pharmacy with pairs has nothing that can start a journey, or the LLM fails.
    """
    ids = {c.key: i for i, c in enumerate(combos, start=1)}
    by_id = {ids[c.key]: c for c in combos}
    roles = Roles({}, {})
    ask: dict[str, dict[str, list[Combo]]] = {}

    for sp in sp_codes:
        mine = [c for c in combos if sp in c.sps]
        if not mine:
            log.warning("Pharmacy %s has no status/substatus pair in the status_map; no journeys for it", sp)
            continue

        shipment = next((c for c in mine if _is(c, "ACTIVE", "SHIPMENT")), None)
        active = [c for c in mine if _is(c, "ACTIVE")]
        if shipment:
            roles.shipments[sp] = shipment.key
        elif len(active) == 1:
            roles.shipments[sp] = active[0].key
        elif active:
            ask.setdefault(sp, {})["shipment"] = active
        else:
            log.warning("Pharmacy %s has no ACTIVE pair; it gets only cancelled journeys", sp)

        start = next((c for c in mine if _is(c, "PENDING", "NEW")), None)
        candidates = [
            c for c in mine
            if c.status.upper() not in (*TERMINAL, "DENIED") and c.key != roles.shipments.get(sp)
        ]
        if start:
            roles.starts[sp] = start.key
        elif len(candidates) == 1:
            roles.starts[sp] = candidates[0].key
        elif candidates:
            ask.setdefault(sp, {})["start"] = candidates
        elif sp in roles.shipments:
            roles.starts[sp] = roles.shipments[sp]
            log.warning("Pharmacy %s has no other pair to start with; its journey starts with the shipment pair", sp)
        else:
            raise JourneyError(f"status_map sheet has no pair that can start a journey for pharmacy {sp}")

    if ask:
        if llm is None:
            raise JourneyError(f"status_map sheet lacks PENDING/NEW or ACTIVE/SHIPMENT for {', '.join(ask)}")
        _ask_roles(ask, roles, ids, by_id, llm)

    for sp, step in roles.starts.items():
        log.info("Pharmacy %s: journeys start with %s/%s", sp, *step)
    for sp, step in roles.shipments.items():
        log.info("Pharmacy %s: shipment pair is %s/%s", sp, *step)
    return roles


def _ask_roles(
    ask: dict[str, dict[str, list[Combo]]], roles: Roles, ids: dict[Step, int], by_id: dict[int, Combo], llm: LLMClient
) -> None:
    """One LLM request choosing every missing start / shipment pair; fills ``roles``."""
    sections = []
    for sp, wanted in ask.items():
        for role, candidates in wanted.items():
            sections.append(
                f'Pharmacy {sp}, role "{role}": {_ROLE_MEANING[role]}. Choose one of:\n{_pairs_json(candidates, ids)}'
            )
    shape = json.dumps({"picks": {sp: dict.fromkeys(wanted, 0) for sp, wanted in ask.items()}})
    prompt = (
        "A specialty-pharmacy status list has no standard PENDING/NEW or ACTIVE/SHIPMENT pair for some pharmacies.\n"
        "Choose the best substitute for each role below, only from that role's list. Answer with the pair ids.\n\n"
        + "\n\n".join(sections)
        + f"\n\nReturn JSON only, exactly this structure with ids filled in:\n{shape}\n"
    )

    def parse(text: str) -> dict[str, dict[str, Step]]:
        obj = _load_json(text)
        picks = obj.get("picks") if isinstance(obj, dict) else None
        if not isinstance(picks, dict):
            raise ValueError("top level must be an object with a 'picks' object")
        out: dict[str, dict[str, Step]] = {}
        for sp, wanted in ask.items():
            for role, candidates in wanted.items():
                value = picks.get(sp, {}).get(role) if isinstance(picks.get(sp), dict) else None
                allowed = {ids[c.key] for c in candidates}
                if not isinstance(value, int) or value not in allowed:
                    raise ValueError(f"picks.{sp}.{role} = {value!r} is not an id from that list")
                out.setdefault(sp, {})[role] = by_id[value].key
            if out[sp].get("start") and out[sp]["start"] == out[sp].get("shipment", roles.shipments.get(sp)):
                raise ValueError(f"picks.{sp}: start and shipment must be different pairs")
        return out

    try:
        picks = llm.complete(SYSTEM_PROMPT, prompt, parse)
    except LLMError as exc:
        raise JourneyError(f"Could not choose start/shipment pairs with the LLM: {exc}") from exc
    for sp, chosen in picks.items():
        for role, step in chosen.items():
            (roles.starts if role == "start" else roles.shipments)[sp] = step
            log.warning("Pharmacy %s: no standard %s pair; the LLM chose %s/%s", sp, role, *step)


def save_roles(path: Path, roles: Roles, by_key: dict[Step, Combo]) -> None:
    """Write each pharmacy's start and shipment pair (names, and codes when present) for ``generate``."""
    def variants(step: Step | None) -> list[list[str]]:
        if step is None:
            return []
        combo = by_key[step]
        codes = [combo.status_code, combo.substatus_code]
        return [list(step), codes] if all(codes) else [list(step)]

    data = {sp: {"start": variants(step), "shipment": variants(roles.shipments.get(sp))} for sp, step in roles.starts.items()}
    try:
        path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    except OSError as exc:
        raise JourneyError(f"Cannot write {path}: {exc}") from exc
    log.info("Wrote start/shipment pairs to %s", path)


def load_shipments(client_dir: Path, pharmcode: str) -> set[Step]:
    """Upper-cased (status, substatus) values that mean "shipment" for ``pharmcode``.

    ACTIVE/SHIPMENT always counts; ``journey_roles.json`` (written by ``discover``) adds the pharmacy's pair.

    Raises:
        JourneyError: If the file exists but cannot be read.
    """
    shipments = {SHIPMENT}
    path = client_dir / "master_data" / ROLES_FILE
    if not path.is_file():
        return shipments
    try:
        entry = json.loads(path.read_text(encoding="utf-8")).get(pharmcode, {})
        shipments |= {(status.upper(), sub.upper()) for status, sub in entry.get("shipment", [])}
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        raise JourneyError(f"Cannot read {path}: {exc}. Regenerate it with 'discover -stf'.") from exc
    return shipments


# --------------------------------------------------------------------------- examples
def load_examples(combo_keys: set[Step], path: Path | None = None) -> list[dict[str, Any]]:
    """Read a few master scenarios to show the LLM the expected style.

    Only scenarios whose every step exists in ``combo_keys`` (ignoring case) are returned. A missing or
    odd master file just means no examples (logged).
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
    known = {_fold_step(k) for k in combo_keys}
    examples = []
    for cat in _EXAMPLE_CATEGORIES:
        entry = grouped.get(cat)
        if entry and all(_fold_step(x.split("/", 1)) in known for x in entry["steps"]):
            examples.append(entry)
    log.debug("Using %d master example scenario(s)", len(examples))
    return examples


def _fold_step(step: Any) -> Step:
    return _fold(step[0]), _fold(step[1])


# --------------------------------------------------------------------------- prompt
SYSTEM_PROMPT = (
    "You are a specialty-pharmacy patient-status data designer. "
    "You design realistic patient journeys as ordered lists of status/substatus pair ids, "
    "using only the pairs you are given. Never invent pairs. "
    "You only return JSON text; you do not read, write or modify any file. "
    "Return valid JSON only."
)

_STATUS_MEANING = """\
Status meanings (letter case does not matter):
- PENDING: activity before or between dispenses (referral, benefits, prior auth, holds, outreach).
- ACTIVE: activity to identify or support dispensing.
- DENIED: an insurance denial. It is NOT a termination, so something (appeal, other step) must follow it.
- CANCELLED: services terminated when NO dispense occurred (no shipment before it).
- DISCONTINUED: services terminated when AT LEAST ONE dispense occurred (shipment before it).
- Any other status is in-progress activity, like PENDING.\
"""


_OUTPUT_FORMAT = """\
Return exactly this JSON structure ("steps" are pair ids from the two lists):
{
  "scenarios": [
    {
      "type": "A",
      "description": "Short description of the journey",
      "steps": [1, 4, 9]
    }
  ]
}
Return JSON only. No Markdown or explanations.\
"""


def _rules(sp: str, start: int, shipment: int | None, with_ten: bool, max_journeys: int) -> str:
    """Rules section of the journey prompt; ``with_ten`` adds the required long-therapy journey."""
    if shipment is None:
        types = "  C = ends CANCELLED. This pharmacy has no shipment pair, so every journey is type C."
    else:
        types = (
            f"  C = ends CANCELLED, does not contain the shipment pair (id {shipment}).\n"
            f"  D = ends DISCONTINUED, contains the shipment pair (id {shipment}) before it.\n"
            f"  A = still active: its last step has status ACTIVE, and it contains the shipment pair (id {shipment})."
        )
    once = "" if start == shipment else f" and id {start} appears nowhere else"
    ten = (
        f"- Include exactly one type A journey with the shipment pair EXACTLY {REQUIRED_SHIPMENTS} times "
        "(long-term therapy, patient still active).\n"
        if with_ten
        else ""
    )
    return f"""\
Rules:
- "type" is C, D or A, decided by how the journey ends:
{types}
- Every journey starts with id {start}{once}.
- Only use ids from the two lists.
- CANCELLED / DISCONTINUED steps may only come at the end (one, or a short run of terminal steps of the same status). Never put anything else after one.
- Every id in the "must use" list must appear in at least one journey. Use the "supporting" pairs for the other steps.
- Follow realistic order: benefits before prior auth, ready before the first shipment, appeal after a denial, holds resolved by later shipments, and so on.
- Be varied: different reasons and lengths (most 4 to 12 steps). Return at most {max_journeys} journeys, fewer if the "must use" pairs fit in fewer.
- Every description is one plain sentence under 100 characters, without the "|" character or line breaks.
{ten}- Pharmacy: all pairs below are valid for {sp}.\
"""


def build_prompt(
    batch: list[Combo],
    supporting: list[Combo],
    sp: str,
    ids: dict[Step, int],
    roles: Roles,
    examples: list[dict[str, Any]] | None = None,
    with_ten: bool = False,
) -> str:
    """Build one generation prompt for a batch of pairs of one pharmacy.

    Pairs are referred to by id, so the model cannot alter a client value. Only status data is included.

    Args:
        batch: Pairs that must be used.
        supporting: The pharmacy's other pairs, usable as filler steps.
        sp: Pharmacy the journeys are for.
        ids: Prompt id of every pair.
        roles: Start and shipment pairs.
        examples: Master scenarios from ``load_examples`` (style/format only; may be empty).
        with_ten: Also ask for the journey with ``REQUIRED_SHIPMENTS`` shipments.
    """
    start = ids[roles.starts[sp]]
    shipment = ids[roles.shipments[sp]] if sp in roles.shipments else None
    usable = {_fold_step(c.key): ids[c.key] for c in (*supporting, *batch)}
    shown = []
    for example in examples or []:
        steps = [usable.get(_fold_step(x.split("/", 1))) for x in example["steps"]]
        if None not in steps and steps[0] == start:
            shown.append(json.dumps({**example, "steps": steps}))
    example_text = "Example journeys (style and format only):\n" + "\n".join(shown) + "\n\n" if shown else ""
    return f"""\
Design synthetic patient journeys for a specialty-pharmacy status feed.

{_STATUS_MEANING}

"must use" pairs:
{_pairs_json(batch, ids)}

"supporting" pairs:
{_pairs_json(supporting, ids)}

{_rules(sp, start, shipment, with_ten, BATCH_MAX_JOURNEYS)}

{example_text}{_OUTPUT_FORMAT}
"""


def next_batch(missing: list[Combo], all_combos: list[Combo], sp_codes: list[str]) -> tuple[str, list[Combo], list[Combo]]:
    """Pick the pharmacy, the next batch of uncovered pairs and the supporting pairs for it.

    The pharmacy is the first configured one that has the first uncovered pair; the batch holds up to
    ``BATCH_SIZE`` of its uncovered pairs, and supporting pairs are all its other pairs.
    """
    sp = next(s for s in sp_codes if s in missing[0].sps)
    batch = [c for c in missing if sp in c.sps][:BATCH_SIZE]
    supporting = [c for c in all_combos if c not in batch and sp in c.sps]
    return sp, batch, supporting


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


def _validate_scenario(sc: Scenario, where: str, roles: Roles) -> None:
    """Raise ValueError if the journey breaks a structural rule."""
    start, shipment = roles.starts[sc.sp], roles.shipments.get(sc.sp)
    if sc.steps[0] != start:
        raise ValueError(f"{where}: must start with {'/'.join(start)}, starts with {'/'.join(sc.steps[0])}")
    if start != shipment and start in sc.steps[1:]:
        raise ValueError(f"{where}: {'/'.join(start)} may only be the first step")

    statuses = [s[0].upper() for s in sc.steps]
    first_terminal = next((i for i, s in enumerate(statuses) if s in TERMINAL), None)
    if first_terminal is not None and any(s != statuses[first_terminal] for s in statuses[first_terminal:]):
        raise ValueError(f"{where}: only {statuses[first_terminal]} steps may follow a {statuses[first_terminal]} step")

    final = TYPE_FINAL_STATUS[sc.type]
    if statuses[-1] != final:
        raise ValueError(f"{where}: type {sc.type} must end with status {final}, ends with {sc.steps[-1][0]}")
    if sc.type == "A" and first_terminal is not None:
        raise ValueError(f"{where}: type A must not contain CANCELLED/DISCONTINUED steps")
    if sc.type == "C" and sc.shipments:
        raise ValueError(f"{where}: type C (cancelled) must not contain the shipment pair")
    if sc.type in ("D", "A") and not sc.shipments:
        raise ValueError(f"{where}: type {sc.type} must contain the shipment pair")
    if sc.type == "D" and shipment not in sc.steps[:first_terminal]:
        raise ValueError(f"{where}: type D needs a shipment before the DISCONTINUED step")


def parse_and_validate(
    text: str,
    by_id: dict[int, Combo],
    sp: str,
    roles: Roles,
    require_ten: bool,
) -> list[Scenario]:
    """Parse LLM output into validated scenarios. Raises ValueError (=> retry) on any problem.

    Args:
        text: Raw model response (JSON, optionally in a Markdown fence).
        by_id: The pharmacy's pairs keyed by prompt id.
        sp: Pharmacy the journeys are for.
        roles: Start and shipment pairs.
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
        bad = [s for s in raw_steps if not isinstance(s, int) or s not in by_id]
        if bad:
            raise ValueError(f"{where}.steps: not pair ids from the lists: {bad[:5]}")
        steps = tuple(by_id[s].key for s in raw_steps)

        sc = Scenario(stype, desc, steps, sp, steps.count(roles.shipments.get(sp)))
        _validate_scenario(sc, where, roles)
        if (sc.type, sc.steps) in seen:
            log.warning("%s duplicates an earlier journey; dropped", where)
            continue
        seen.add((sc.type, sc.steps))
        out.append(sc)

    if require_ten and not any(sc.shipments == REQUIRED_SHIPMENTS for sc in out):
        raise ValueError(f"no journey has exactly {REQUIRED_SHIPMENTS} shipments")
    return out


def uncovered(scenarios: list[Scenario], combos: list[Combo]) -> list[Combo]:
    """Combinations that no journey uses yet."""
    used = {s for sc in scenarios for s in sc.steps}
    return [c for c in combos if c.key not in used]


# --------------------------------------------------------------------------- render
def _pharmcode(sc: Scenario, by_key: dict[Step, Combo], sp_codes: list[str], roles: Roles) -> str:
    """``ALL`` when the journey is equally valid for every pharmacy, else the pharmacy it was made for."""
    for sp in sp_codes:
        if (
            any(sp not in by_key[s].sps for s in sc.steps)
            or roles.starts.get(sp) != sc.steps[0]
            or sc.steps.count(roles.shipments.get(sp)) != sc.shipments
        ):
            return sc.sp
    return "ALL"


def build_rows(
    scenarios: list[Scenario], by_key: dict[Step, Combo], sp_codes: list[str], roles: Roles, use_codes: bool = False
) -> list[str]:
    """Render scenarios as pipe-delimited rows (without header) in master-file format.

    Order is all C journeys, then D, then A. Category ids are numbered per type (``C01``...),
    ``id`` is contiguous from 1, and ``pharmcode`` is ``ALL`` or one pharmacy. By default
    ``status``/``substatus`` hold the sheet values and ``statuscode``/``substatuscode`` are blank; with
    ``use_codes`` the codes from the sheet are written and the name columns are blank.

    Raises:
        JourneyError: If ``use_codes`` and a used pair has no code in the sheet.
    """
    ordered = [sc for t in TYPE_ORDER for sc in scenarios if sc.type == t]
    lines: list[str] = []
    counters = dict.fromkeys(TYPE_ORDER, 0)
    for sc in ordered:
        counters[sc.type] += 1
        category = f"{sc.type}{counters[sc.type]:02d}"
        pharmcode = _pharmcode(sc, by_key, sp_codes, roles)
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
    roles = pick_roles(combos, sp_codes, llm)
    ids = {c.key: i for i, c in enumerate(combos, start=1)}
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
        need_ten = bool(roles.shipments)
        max_rounds = max(MAX_ROUNDS, 2 * math.ceil(len(combos) / BATCH_SIZE))
        for round_no in range(1, max_rounds + 1):
            missing = uncovered(scenarios, combos)
            if not missing:
                break
            sp, batch, supporting = next_batch(missing, combos, sp_codes)
            with_ten = need_ten and sp in roles.shipments and roles.starts[sp] != roles.shipments[sp]
            log.info(
                "Request %d of at most %d: %d pair(s) uncovered, asking for %d (%s): %s",
                round_no, max_rounds, len(missing), len(batch), sp,
                ", ".join(f"{c.status}/{c.substatus}" for c in batch),
            )
            by_id = {ids[c.key]: c for c in (*batch, *supporting)}
            extra = llm.complete(
                SYSTEM_PROMPT,
                build_prompt(batch, supporting, sp, ids, roles, examples, with_ten=with_ten),
                lambda t, by_id=by_id, sp=sp, with_ten=with_ten: parse_and_validate(t, by_id, sp, roles, with_ten),
            )
            need_ten = need_ten and not with_ten
            known = {(s.type, s.steps, s.sp) for s in scenarios}
            scenarios += [s for s in extra if (s.type, s.steps, s.sp) not in known]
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

    lines = build_rows(scenarios, by_key, sp_codes, roles, use_codes)
    write_journey_file(path, lines)
    save_roles(path.with_name(ROLES_FILE), roles, by_key)
    log.info(
        "patient journey generation done: %d journey(s), %d row(s) in %.2fs",
        len(scenarios), len(lines), time.perf_counter() - t0,
    )
    return len(lines)
