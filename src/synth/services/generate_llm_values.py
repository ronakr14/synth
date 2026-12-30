"""Make the built sp_status rows valid with the LLM.

Two steps, both driven by the field details in the metadata file:

1. Blank fields (no master mapping, not computed in code): the LLM gives a small pool of values per field and, from
   the field's rules, the statuses/substatuses it applies to. Code spreads the pool over the rows. ACTIVE/SHIPMENT
   rows get every blank field, whatever its required statuses and rules say.
2. Invalid values (see ``value_check``): each distinct bad value of a field gets one valid replacement.

Every value from the LLM is checked before it is used.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Collection

from synth.services.fieldnames import canon, field_key
from synth.services.generate_master import GenerateError
from synth.services.generate_sp_status import DEFAULT_SHIPMENTS
from synth.services.metadata import STATUS_KEYS, _load_json
from synth.services.value_check import violation
from synth.utils.llm import LazyLLM, LLMConfigError, LLMError

log = logging.getLogger("synth.generate")

__all__ = ["complete_rows", "COMPUTED_KEYS"]

# Fields code fills (generate_sp_status apply_*). Blank cells in them are intentional. Amounts are filled on every row.
COMPUTED_KEYS = frozenset({
    "statusdate", "recordgenerationdate", "hipaaauthdate", "referraldate", "programname", "transseq", "sppatientid",
    "sptransactionid", "materialssent", "shipdate", "productlot", "shipcarrier", "shiptrackingnum", "shiptolocation",
    "rxdate", "rxnumber", "rxrefills", "rxfill", "refillremaining", "daw",
})
# status columns take their values from patient_journey, not from the metadata's allowed_values
JOURNEY_KEYS = frozenset({"statuscode", "substatus", "substatuscode"})
SLOT_PREFIXES = ("secondary", "tertiary", "dx2")
FIELD_BATCH = 15  # blank fields per request
VALUE_BATCH = 30  # bad values per request
POOL_SIZE = 5
REPLACE_ROUNDS = 3  # times a rejected replacement is asked again
_META_KEYS = ("description", "datatype", "dataformat", "allowed_values", "rules", "required_for")

SYSTEM = (
    "You create realistic synthetic test data for specialty-pharmacy files. Never use real people's data. "
    "Every value must satisfy the field's datatype (string(n) = at most n characters, integer(n) = at most n digits, "
    "decimal(p,s) = at most p-s digits before and s after the point), dataformat and allowed_values (use the code "
    "before ' - ' when a value is written 'code - meaning'). Values never contain '|' or line breaks. "
    "You only return JSON; no commentary and no Markdown."
)


def _meta(name: str, attrs: dict[str, Any]) -> dict[str, Any]:
    return {"field": name} | {k: attrs[k] for k in _META_KEYS if attrs.get(k)}


def _clean(value: Any, attrs: dict[str, Any], where: str) -> str:
    """One LLM value as a checked string; ValueError (=> retry) when unusable."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"{where}: value must be a string, got {value!r}")
    text = str(value).strip()
    if not text or "|" in text or "\n" in text:
        raise ValueError(f"{where}: empty value or value with a delimiter")
    problem = violation(text, attrs)
    if problem:
        raise ValueError(f"{where}: {text!r} is {problem}")
    return text


# ---------------------------------------------------------------- blank fields
def _pool_prompt(batch: list[str], fields: dict[str, dict[str, Any]], pairs: list[tuple[str, str]], patients: int, now: datetime) -> str:
    return "\n\n".join([
        f"Today is {now:%Y-%m-%d}. The file has {patients} patients.",
        "Status/substatus combinations in the file: " + json.dumps(pairs),
        "ACTIVE/SHIPMENT rows receive every field below, so each needs realistic values even if it is optional.",
        "Fields:\n" + json.dumps([_meta(n, fields[n]) for n in batch], ensure_ascii=False, indent=1),
        f"For EVERY field return {POOL_SIZE} valid values (fewer only if fewer are allowed). If the field identifies a "
        f"patient or record (an id or number that must differ between patients), return {patients} distinct values. "
        "If its rules or description limit it to certain statuses or substatuses, list them in only_status / "
        "only_substatus using the names above; otherwise null.",
        'Answer with a JSON object: {"<field>": {"values": [...], "only_status": [...] or null, '
        '"only_substatus": [...] or null}}',
    ])


def _parse_pools(text: str, batch: list[str], fields: dict[str, dict[str, Any]], pairs: list[tuple[str, str]]) -> dict[str, dict]:
    data = _load_json(text)
    if not isinstance(data, dict):
        raise ValueError("reply must be a JSON object keyed by field")
    known = {"only_status": {p[0] for p in pairs}, "only_substatus": {p[1] for p in pairs}}
    result: dict[str, dict] = {}
    for name in batch:
        entry = data.get(name)
        if not isinstance(entry, dict) or not isinstance(entry.get("values"), list) or not entry["values"]:
            raise ValueError(f"{name}: missing 'values'")
        good, problems = [], []
        for v in entry["values"]:
            try:
                good.append(_clean(v, fields[name], name))
            except ValueError as exc:
                problems.append(str(exc))
        if not good:
            raise ValueError(problems[0])
        pool: dict[str, Any] = {"values": list(dict.fromkeys(good))}
        for key, names in known.items():
            limit = entry.get(key)
            if not limit:
                continue
            found = {str(v).strip().upper() for v in limit} & names if isinstance(limit, list) else set()
            if not found:
                raise ValueError(f"{name}: {key} must list names from the file, got {limit!r}")
            pool[key] = found
        result[name] = pool
    return result


def _fill_blanks(
    header: list[str], rows: list[list[str]], fields: dict[str, dict[str, Any]], llm: LazyLLM, now: datetime,
    shipments: Collection[tuple[str, str]],
) -> None:
    keys = {field_key(n): i for i, n in enumerate(header)}
    st, sub, pid = keys.get("statuscode"), keys.get("substatus", keys.get("substatuscode")), keys.get("sppatientid")
    blank = [
        n for i, n in enumerate(header)
        if not fields[n].get("master_field") and field_key(n) not in COMPUTED_KEYS and not any(r[i] for r in rows)
    ]
    upper = lambda row, i: "" if i is None else row[i].upper()  # noqa: E731
    full = [(upper(r, st), upper(r, sub)) in shipments for r in rows]
    # Without an ACTIVE/SHIPMENT row, a field no status marks as required/optional-to-send stays blank.
    wanted = [n for n in blank if any(full) or fields[n].get("required_for", True)]
    if blank:
        log.info("Blank fields: %d, of which %d stay blank (not required for any status)", len(blank), len(blank) - len(wanted))
    if not wanted:
        return
    pairs = sorted({(upper(r, st), upper(r, sub)) for r in rows})
    patients = list(dict.fromkeys(upper(r, pid) for r in rows))
    pools: dict[str, dict] = {}
    batches = [wanted[i:i + FIELD_BATCH] for i in range(0, len(wanted), FIELD_BATCH)]
    for n, batch in enumerate(batches, start=1):
        pools.update(llm.get().complete(
            SYSTEM, _pool_prompt(batch, fields, pairs, len(patients), now),
            lambda t, b=batch: _parse_pools(t, b, fields, pairs),
        ))
        log.info("Value pools batch %d/%d: %d field(s)", n, len(batches), len(batch))

    order = {p: i for i, p in enumerate(patients)}
    for offset, name in enumerate(wanted):
        i, pool, required = header.index(name), pools[name], fields[name].get("required_for")
        prefix = next((p for p in SLOT_PREFIXES if canon(name).startswith(p)), None)
        slot = [
            j for j, other in enumerate(header)
            if prefix and canon(other).startswith(prefix)
            # only payer/dxcode columns show the slot exists (a PA status mapped to the journey is always filled)
            and str(fields[other].get("master_field")).startswith(("payer.", "dxcode."))
        ]
        for row, is_full in zip(rows, full):
            status = upper(row, st)
            if not is_full:
                if required is not None and (not required or (status in STATUS_KEYS and STATUS_KEYS[status] not in required)):
                    continue
                if "only_status" in pool and status not in pool["only_status"]:
                    continue
                if "only_substatus" in pool and upper(row, sub) not in pool["only_substatus"]:
                    continue
            if slot and not any(row[j] for j in slot):
                continue  # this patient has no secondary/tertiary payer or second diagnosis
            row[i] = pool["values"][(order[upper(row, pid)] + offset) % len(pool["values"])]
    log.info("Filled %d blank field(s)", sum(any(r[header.index(n)] for r in rows) for n in wanted))


# ---------------------------------------------------------------- invalid values
Bad = tuple[str, str, str]  # field, value, why it (or the last replacement for it) is rejected


def _same_ignoring_case(value: str, attrs: dict[str, Any]) -> str | None:
    """The allowed value (or code) that differs from ``value`` only in case, else None. Needs no LLM."""
    for allowed in (str(v).strip() for v in attrs.get("allowed_values") or []):
        for option in (allowed, allowed.split(" - ", 1)[0].strip()):
            if option.casefold() == value.casefold() and violation(option, attrs) is None:
                return option
    return None


def _replace_prompt(batch: list[Bad], fields: dict[str, dict[str, Any]]) -> str:
    items = [{"id": str(i), "field": n, "value": v, "problem": why} for i, (n, v, why) in enumerate(batch)]
    names = dict.fromkeys(n for n, _, _ in batch)
    return "\n\n".join([
        "Fields:\n" + json.dumps([_meta(n, fields[n]) for n in names], ensure_ascii=False, indent=1),
        "Invalid values:\n" + json.dumps(items, ensure_ascii=False, indent=1),
        "For EVERY id return one valid replacement for that field, keeping the meaning (shorten an address or name). "
        "When the field has allowed_values the replacement is exactly ONE of them, never a combination; pick the "
        "closest. Different original ids or numbers of the same field need different replacements. "
        'Answer with a JSON object: {"<id>": "<replacement>"}',
    ])


def _parse_replacements(
    text: str, batch: list[Bad], fields: dict[str, dict[str, Any]], done: dict[tuple[str, str], str],
) -> tuple[dict[tuple[str, str], str], list[Bad]]:
    """``(accepted replacements, items to ask again with the reason)``. ValueError only for unreadable replies."""
    data = _load_json(text)
    if not isinstance(data, dict):
        raise ValueError("reply must be a JSON object keyed by id")
    good: dict[tuple[str, str], str] = {}
    again: list[Bad] = []
    taken = {(n, v) for (n, _), v in done.items()}
    for i, (name, old, _) in enumerate(batch):
        try:
            new = _clean(data.get(str(i)), fields[name], name)
            # identifiers must stay distinct; fields with a fixed value set may share
            if field_key(name).endswith(("number", "num", "id")) and not fields[name].get("allowed_values"):
                if (name, new) in taken:
                    raise ValueError(f"{name}: {new!r} is already used for another value")
        except ValueError as exc:
            again.append((name, old, str(exc)))
            continue
        taken.add((name, new))
        good[(name, old)] = new
    return good, again


def _replace_invalid(header: list[str], rows: list[list[str]], fields: dict[str, dict[str, Any]], llm: LazyLLM) -> None:
    new: dict[tuple[str, str], str] = {}
    pending: list[Bad] = []
    counts: dict[str, int] = {}
    for i, name in enumerate(header):
        # client status values are never replaced, even when they break the metadata (e.g. its length)
        journey = field_key(name) in JOURNEY_KEYS or str(fields[name].get("master_field")).startswith("patient_journey.")
        for value in dict.fromkeys(r[i] for r in rows):
            why = violation(value, fields[name], not journey)
            if not why:
                continue
            if journey:
                log.warning("%s: client value %r is %s; kept as is", name, value, why)
                continue
            counts[name] = counts.get(name, 0) + 1
            fixed = _same_ignoring_case(value, fields[name])
            if fixed:
                new[(name, value)] = fixed
            else:
                pending.append((name, value, why))
    if not counts:
        return
    log.info("Invalid values: %d fixed in code (letter case), %d sent to the LLM", len(new), len(pending))
    for attempt in range(1, REPLACE_ROUNDS + 1):
        if not pending:
            break
        batches = [pending[i:i + VALUE_BATCH] for i in range(0, len(pending), VALUE_BATCH)]
        pending = []
        for n, batch in enumerate(batches, start=1):
            good, again = llm.get().complete(
                SYSTEM, _replace_prompt(batch, fields),
                lambda t, b=batch: _parse_replacements(t, b, fields, new),
            )
            new.update(good)
            pending += again
            log.info("Replacement round %d, batch %d/%d: %d accepted, %d rejected", attempt, n, len(batches), len(good), len(again))
    if pending:
        raise GenerateError(
            f"The LLM could not give valid values, nothing was written: {len(pending)} value(s) still invalid, "
            f"e.g. {pending[0][2]}"
        )
    for i, name in enumerate(header):
        for row in rows:
            row[i] = new.get((name, row[i]), row[i])
    log.warning(
        "Replaced values that broke the metadata (check the mapping if a field looks wrong): %s",
        ", ".join(f"{n} ({c})" for n, c in counts.items()),
    )


def complete_rows(
    header: list[str], rows: list[list[str]], fields: dict[str, dict[str, Any]], llm: LazyLLM, now: datetime,
    shipments: Collection[tuple[str, str]] = DEFAULT_SHIPMENTS,
) -> None:
    """Fill the blank fields and replace invalid values in ``rows`` (in place).

    Raises:
        GenerateError: If the LLM is needed but not configured, or cannot give valid values.
    """
    try:
        _fill_blanks(header, rows, fields, llm, now, shipments)
        _replace_invalid(header, rows, fields, llm)
    except LLMConfigError as exc:
        raise GenerateError(str(exc)) from exc
    except LLMError as exc:
        raise GenerateError(f"The LLM could not give valid values, nothing was written: {exc}") from exc
