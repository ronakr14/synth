"""Stage 2 of the metadata command: LLM mapping of inbound metadata fields to master fields.

The result is written into the mapping columns of the metadata file itself (category, master_field, instance,
confidence, mapping_note), batch by batch.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from synth.services.context_files import ROOT_MASTER_DIR, ContextError, _read_table
from synth.services.metadata import (
    MAPPING_COLUMNS,
    MetadataError,
    Target,
    _load_json,
    read_table,
    write_table,
)
from synth.utils.llm import LLMClient, LLMError

log = logging.getLogger("synth.mapping")

MASTER_FIELDS_FILE = ROOT_MASTER_DIR / "master_fields.txt"
FILETYPE = "sp_status"  # only filetype mapped for now
BATCH_SIZE = 10  # fields per LLM request (the file is updated after every batch)
REVIEW_BELOW = 0.8  # confidence under this is flagged REVIEW
SAMPLES_PER_FIELD = 3
SAMPLE_MAX_CHARS = 30
# master columns the audit pass never offers: keys and restriction flags have no inbound source
AUDIT_SKIP_COLUMNS = {"id", "uuid_id", "uuid_addrid", "zip_restrict", "state_restrict", "restrict"}
# entities that repeat per record: name -> highest instance (payer_id_1..3, dxcode_1..2)
INSTANCES = {"payer": 3, "dxcode": 2}
# only fields mapped to these entities are written to the file
ENTITY_CATEGORY = {
    "patients": "patient", "prescriber": "prescriber", "product": "product", "dxcode": "diagnosis",
    "accounts": "pharmacy", "payer": "payer", "patient_journey": "journey", "caregiver": "caregiver",
}
MAPPED_ENTITIES = set(ENTITY_CATEGORY)
AUDIT_NOTE = "added by audit pass"

SYSTEM = """You map the fields of an inbound specialty-pharmacy file layout to the fields of a synthetic master-data model.
You answer with JSON only, no commentary."""


class MappingError(Exception):
    """User-facing failure; message is shown on the console and logged."""


@dataclass
class MapResult:
    """Outcome of stage 2 for one metadata file.

    Attributes:
        review: ``(field, master_field)`` for each mapped field whose ``mapping_note`` starts with ``REVIEW``.
        failed_fields: Fields in batches the LLM could not answer (their mapping columns were left as they were).
    """

    review: list[tuple[str, str | None]] = field(default_factory=list)
    failed_fields: list[str] = field(default_factory=list)


@dataclass
class MappingContext:
    """What stage 2 needs once per run: the LLM client, the master field list and its sample values."""

    llm: LLMClient
    master_fields: list[str]
    samples: dict[str, list[str]]

    @classmethod
    def load(cls, llm: LLMClient | None) -> "MappingContext":
        """Read the master fields (MappingError if unusable); ``llm`` is the client already created by the caller."""
        if llm is None:
            raise MappingError("LLM client is not available")
        master_fields = load_master_fields()
        return cls(llm, master_fields, _samples(master_fields))



def load_master_fields(path: Path = MASTER_FIELDS_FILE) -> list[str]:
    """Read ``table.column`` names, one per line."""
    try:
        names = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except (OSError, UnicodeDecodeError) as exc:
        raise MappingError(f"Cannot read master fields file {path}: {exc}") from exc
    bad = [n for n in names if n.count(".") != 1 or not all(n.split("."))]
    if bad or not names:
        raise MappingError(f"{path} must list <table>.<column> names, one per line; bad entries: {bad or 'file is empty'}")
    return names


def _samples(master_fields: list[str], master_dir: Path = ROOT_MASTER_DIR) -> dict[str, list[str]]:
    """Up to ``SAMPLES_PER_FIELD`` distinct sample values per master field (from the root master data files)."""
    out: dict[str, list[str]] = {}
    tables: dict[str, list[dict[str, str]]] = {}
    for name in master_fields:
        table, column = name.split(".")
        if table not in tables:
            path = master_dir / f"{table}.txt"
            try:
                tables[table] = _read_table(path) if path.is_file() else []
            except ContextError as exc:
                log.warning("No samples for %s: %s", table, exc)
                tables[table] = []
        seen: list[str] = []
        for row in tables[table]:
            value = row.get(column, "").strip()[:SAMPLE_MAX_CHARS]
            if value and value not in seen and column != "id":
                seen.append(value)
            if len(seen) >= SAMPLES_PER_FIELD:
                break
        out[name] = seen
    return out


# --------------------------------------------------------------------------- prompt / parsing
def _field_summary(name: str, attrs: dict[str, Any]) -> dict[str, Any]:
    """Prompt view of one inbound field: only its name and description (omitted when blank)."""
    item: dict[str, Any] = {"name": name}
    if attrs.get("description"):
        item["description"] = str(attrs["description"])
    return item


def build_prompt(
    client: str, target: Target, master_fields: list[str], samples: dict[str, list[str]],
    batch: list[tuple[str, dict[str, Any]]], n: int, total: int,
) -> str:
    """Prompt for one batch of inbound fields."""
    master_lines = "\n".join(f"{m}  e.g. {', '.join(samples[m])}" if samples.get(m) else m for m in master_fields)
    fields_json = json.dumps([_field_summary(name, attrs) for name, attrs in batch], indent=1, ensure_ascii=False)
    return f"""Client {client}, file {target.label} (batch {n} of {total}).

MASTER FIELDS (<table>.<column>, with sample values):
{master_lines}

INBOUND FIELDS TO MAP:
{fields_json}

For EVERY inbound field above choose the single best master field, or null when no master field is the real source of the value
(for example transaction ids, sequence numbers, dates generated at run time, shipping, claim amounts, copay, or anything the master data does not hold).

Conventions:
- Patient fields -> patients.*; prescriber fields -> prescriber.*; the dispensing pharmacy -> accounts.*; product/drug/NDC/quantity/day supply -> product.*.
- Status and sub-status fields -> patient_journey.status / patient_journey.substatus (statuscode/substatuscode only for explicit code columns); a pharmacy code field -> patient_journey.pharmcode.
- Payer fields use payer.* with "instance": Primary_ = 1, Secondary_ = 2, Tertiary_ = 3. Diagnosis fields use dxcode.* with "instance": Dx1 = 1, Dx2 = 2.
  "instance" must be null for every other table.
- Use caregiver.* only for fields that are clearly about a caregiver.
- Map only to names from the MASTER FIELDS list, spelled exactly. Never invent one.
- confidence is 0 to 1: how sure you are that the master field is the right source (use a low value rather than guessing).

Answer with a JSON array containing exactly one object per inbound field, nothing else:
[{{"field": "<inbound field name>", "master_field": "<table.column>" or null, "instance": <integer> or null, "confidence": <0..1>, "reason": "<short>"}}]"""


def parse_mapping(text: str, batch_names: list[str], master_fields: set[str]) -> list[dict[str, Any]]:
    """Validate one LLM answer and return one entry per batch field (in batch order).

    Raises:
        ValueError: On anything unusable (invalid JSON, a field missing/duplicated/unknown, an unknown master field,
            a bad ``instance`` or ``confidence``). The caller retries the request.
    """
    data = _load_json(text)
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), None)
    if not isinstance(data, list):
        raise ValueError("expected a JSON array of objects")
    exact = {n.casefold(): n for n in batch_names}
    seen: dict[str, dict[str, Any]] = {}
    for i, item in enumerate(data):
        where = f"item {i}"
        if not isinstance(item, dict):
            raise ValueError(f"{where} is not an object")
        raw_name = item.get("field")
        name = exact.get(str(raw_name).strip().casefold())
        if name is None:
            raise ValueError(f"{where}: field {raw_name!r} is not in this batch")
        if name in seen:
            raise ValueError(f"field '{name}' answered twice")
        master = item.get("master_field")
        reason = str(item.get("reason") or "").strip()
        problem: str | None = None  # an unusable mapping is left unmapped (warned) instead of failing the batch
        if isinstance(master, str) and master.strip().casefold() in ("", "null", "none"):
            master = None
        if master is not None:
            if not isinstance(master, str) or master.strip() not in master_fields:
                problem = f"master_field {master!r} is not in the master field list"
            else:
                master = master.strip()
        instance = item.get("instance")
        if isinstance(instance, str) and instance.strip().isdigit():
            instance = int(instance)
        if isinstance(instance, bool) or not (instance is None or isinstance(instance, int)):
            instance = None
            problem = problem or "instance must be an integer or null"
        table = master.split(".")[0] if problem is None and master else None
        if table in INSTANCES:
            if instance is None or not 1 <= instance <= INSTANCES[table]:
                problem = f"{table}.* needs instance 1-{INSTANCES[table]}, got {instance!r}"
        elif instance is not None:
            if table is not None:
                problem = f"instance only applies to {', '.join(INSTANCES)}, got {instance!r} for {master}"
            instance = None
        conf = item.get("confidence")
        if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not 0 <= conf <= 1:
            if master is not None and problem is None:
                problem = f"confidence must be a number between 0 and 1, got {conf!r}"
            conf = 0
        if problem:
            log.warning("field '%s' left unmapped (LLM answered %s): %s", name, item.get("master_field"), problem)
            master, instance, conf = None, None, 0
            reason = f"unusable answer: {problem}"
        entry: dict[str, Any] = {"master_field": master}
        if instance is not None:
            entry["instance"] = instance
        entry["confidence"] = round(float(conf), 2)
        entry["reason"] = reason
        seen[name] = entry
    missing = [n for n in batch_names if n not in seen]
    if missing:
        raise ValueError(f"no answer for field(s): {', '.join(missing)}")
    return [{"name": n, **seen[n]} for n in batch_names]


def unclaimed_targets(master_fields: list[str], fields: dict[str, dict[str, Any]]) -> list[tuple[str, int | None]]:
    """Master ``(table.column, instance)`` pairs that no inbound field maps to yet (key/restriction columns excluded)."""
    claimed = {(e["master_field"], e.get("instance")) for e in fields.values() if e["master_field"]}
    out: list[tuple[str, int | None]] = []
    for master in master_fields:
        table, column = master.split(".")
        if column in AUDIT_SKIP_COLUMNS:
            continue
        for inst in range(1, INSTANCES[table] + 1) if table in INSTANCES else [None]:
            if (master, inst) not in claimed:
                out.append((master, inst))
    return out


def build_audit_prompt(
    client: str, target: Target, candidates: list[tuple[str, int | None]], samples: dict[str, list[str]],
    batch: list[tuple[str, dict[str, Any]]], n: int, total: int,
) -> str:
    """Prompt for one batch of unmapped inbound fields, checked against the still-unmapped master columns."""
    lines = []
    for master, inst in candidates:
        text = master + (f"  instance {inst}" if inst else "")
        if samples.get(master):
            text += f"  e.g. {', '.join(samples[master])}"
        lines.append(text)
    fields_json = json.dumps([_field_summary(name, attrs) for name, attrs in batch], indent=1, ensure_ascii=False)
    return f"""Client {client}, file {target.label} - audit of unmapped fields (batch {n} of {total}).

A first pass mapped this file's inbound fields to master fields. The inbound fields below were left unmapped.
Check whether any of them IS the source of one of the master columns that NO field maps to yet.

UNMAPPED MASTER COLUMNS (<table>.<column>, with "instance" where the table repeats):
{chr(10).join(lines)}

UNMAPPED INBOUND FIELDS:
{fields_json}

For EVERY inbound field above answer with one of those master columns, or null when it is not clearly the source of any of them.
- Only choose a column from the list above, spelled exactly; never any other column.
- Be strict: the field must hold the same data as the column (units and wording in the description count).
  Run-time values (ids, dates, sequence numbers), shipping, claim, copay, lab and treatment data stay null.
- "instance" is required for payer.* (Primary_ = 1, Secondary_ = 2, Tertiary_ = 3) and dxcode.* (Dx1 = 1, Dx2 = 2); null for every other table.
- confidence is 0 to 1: how sure you are that the column is the right source.

Answer with a JSON array containing exactly one object per inbound field, nothing else:
[{{"field": "<inbound field name>", "master_field": "<table.column>" or null, "instance": <integer> or null, "confidence": <0..1>, "reason": "<short>"}}]"""


def audit_unmapped(
    llm: LLMClient, client: str, target: Target, items: list[tuple[str, dict[str, Any]]],
    fields: dict[str, dict[str, Any]], master_fields: list[str], samples: dict[str, list[str]],
    on_batch: Callable[[], None] | None = None,
) -> int:
    """Second LLM pass: offer the unmapped inbound fields the master columns nothing maps to yet.

    Accepted answers update ``fields`` in place (marked ``audited`` so ``flag_review`` lists them for review) and
    ``on_batch`` is called after every batch that added something (the caller saves the file). Answers outside the
    offered columns are dropped. A failing batch is logged and skipped: the audit only adds mappings, so the
    first-pass result stays valid. Returns the number of fields added.
    """
    unmapped = [(name, attrs) for name, attrs in items if fields[name]["master_field"] is None]
    candidates = unclaimed_targets(master_fields, fields)
    if not unmapped or not candidates:
        log.info("%s audit: nothing to check (%d unmapped field(s), %d unmapped master column(s))", target.label, len(unmapped), len(candidates))
        return 0
    allowed = set(candidates)
    known = set(master_fields)
    batches = [unmapped[i : i + BATCH_SIZE] for i in range(0, len(unmapped), BATCH_SIZE)]
    log.info("%s audit: %d unmapped field(s) vs %d unmapped master column(s) in %d batch(es)", target.label, len(unmapped), len(candidates), len(batches))
    added = 0
    for n, batch in enumerate(batches, start=1):
        names = [name for name, _ in batch]
        try:
            answers = llm.complete(
                SYSTEM,
                build_audit_prompt(client, target, candidates, samples, batch, n, len(batches)),
                lambda t, names=names: parse_mapping(t, names, known),
            )
        except LLMError as exc:
            log.warning("%s audit batch %d/%d (%s .. %s) failed, skipped: %s", target.label, n, len(batches), names[0], names[-1], exc)
            continue
        added_here = 0
        for a in answers:
            if a["master_field"] is None:
                continue
            if (a["master_field"], a.get("instance")) not in allowed or a["master_field"].split(".")[0] not in MAPPED_ENTITIES:
                log.warning("%s audit: dropped %s -> %s (instance %s) - not an offered column", target.label, a["name"], a["master_field"], a.get("instance"))
                continue
            fields[a["name"]] = {k: v for k, v in a.items() if k != "name"} | {"audited": True}
            added_here += 1
            log.info("%s audit: added %s -> %s%s (confidence %s): %s", target.label, a["name"], a["master_field"],
                     f" instance {a['instance']}" if a.get("instance") else "", a["confidence"], a.get("reason", ""))
        added += added_here
        if added_here and on_batch is not None:
            on_batch()
    log.info("%s audit: %d field(s) added", target.label, added)
    return added


def flag_review(fields: dict[str, dict[str, Any]]) -> None:
    """Set ``note`` (in place) to a ``REVIEW: ...`` text on low-confidence entries, entries sharing a master target
    and entries added by the audit pass. A stale ``REVIEW`` note without a reason any more is cleared; any other
    (manual) note is kept."""
    targets: dict[tuple[str, int | None], list[str]] = {}
    for name, entry in fields.items():
        if entry["master_field"] is not None:
            targets.setdefault((entry["master_field"], entry.get("instance")), []).append(name)
    for name, entry in fields.items():
        if entry["master_field"] is None:
            continue
        reasons = []
        if entry.get("audited"):
            reasons.append(AUDIT_NOTE)
        if entry["confidence"] < REVIEW_BELOW:
            reasons.append("low confidence")
        others = [n for n in targets[(entry["master_field"], entry.get("instance"))] if n != name]
        if others:
            reasons.append("same master field as " + ", ".join(others))
        if reasons:
            llm_reason = entry.get("reason")
            entry["note"] = "REVIEW: " + "; ".join(reasons) + (f" ({llm_reason})" if llm_reason else "")
        elif str(entry.get("note", "")).startswith("REVIEW"):
            entry["note"] = ""


# --------------------------------------------------------------------------- file rows <-> entries
_REVIEW_REASON = re.compile(r"^REVIEW: [^()]*(?: \((.*)\))?$")


def _clean(text: Any) -> str:
    """Single-line, pipe-free text for one file cell."""
    return " ".join(str(text or "").replace("|", "/").split())


def _is_blank(row: dict[str, str]) -> bool:
    return not any(row.get(c, "").strip() for c in MAPPING_COLUMNS)


def _entry_from_row(row: dict[str, str]) -> dict[str, Any]:
    """Mapping entry (as built by ``parse_mapping``) from the mapping columns of one file row."""
    master = row.get("master_field", "").strip()
    if not master:
        return {"master_field": None, "confidence": 0}
    note = row.get("mapping_note", "")
    try:
        conf = float(row.get("confidence", "") or 0)
    except ValueError:
        conf = 0.0
    entry: dict[str, Any] = {"master_field": master, "confidence": conf, "note": note, "audited": AUDIT_NOTE in note}
    inst = row.get("instance", "").strip()
    if inst.isdigit():
        entry["instance"] = int(inst)
    m = _REVIEW_REASON.match(note)
    if m and m.group(1):
        entry["reason"] = m.group(1)
    return entry


def _write_row(row: dict[str, str], entry: dict[str, Any]) -> None:
    """Store ``entry`` in the mapping columns of ``row`` (all blank for an unmapped field)."""
    master = entry.get("master_field")
    if not master:
        row.update({c: "" for c in MAPPING_COLUMNS})
        return
    row.update(
        category=ENTITY_CATEGORY[master.split(".")[0]],
        master_field=master,
        instance=str(entry["instance"]) if entry.get("instance") else "",
        confidence=f"{entry['confidence']:g}",
        mapping_note=_clean(entry.get("note", "")),
    )


# --------------------------------------------------------------------------- orchestration
def map_target(ctx: MappingContext, client: str, target: Target, path: Path, remap_all: bool) -> MapResult:
    """Stage 2 for one metadata file: fill its mapping columns, saving the file after every batch.

    Only ``sp_status`` files are mapped; for other filetypes the mapping columns stay blank. ``remap_all`` maps
    every field (overwriting its mapping columns, including manual edits); otherwise only fields whose mapping
    columns are all blank. A batch the LLM cannot answer is skipped: its fields keep what they had (blank, or the
    previous mapping) and are returned in ``MapResult.failed_fields``.

    Raises:
        MappingError: If the metadata file is missing, unreadable or cannot be written.
    """
    if not path.is_file():
        raise MappingError(f"Metadata file not found: {path}. Run 'metadata' first.")
    try:
        status_mode, rows = read_table(path)
    except MetadataError as exc:
        raise MappingError(str(exc)) from exc

    def save() -> None:
        try:
            write_table(path, status_mode, rows)
        except MetadataError as exc:
            raise MappingError(str(exc)) from exc

    result = MapResult()
    if target.filetype.strip().casefold() != FILETYPE:
        log.info("%s: stage 2 maps only %s; mapping columns left blank", target.label, FILETYPE)
        save()  # also upgrades a file written before the mapping columns existed
        return result
    by_name = {r["field_name"]: r for r in rows}
    if len(by_name) != len(rows):
        raise MappingError(f"{path}: field names must be unique")
    attrs_of = {n: {"description": r.get("description", "")} for n, r in by_name.items()}
    fields = {n: _entry_from_row(r) for n, r in by_name.items()}
    pending = [n for n, r in by_name.items() if remap_all or _is_blank(r)]
    log.info("%s: stage 2 maps %d of %d field(s)%s", target.label, len(pending), len(rows), " (all)" if remap_all else " (blank mapping columns only)")
    for n in pending:
        fields[n] = {"master_field": None, "confidence": 0}  # old value is replaced once the batch is answered
    if not pending:
        save()
        return result

    done: set[str] = set()

    def persist() -> None:
        flag_review(fields)
        for name in done:
            _write_row(by_name[name], fields[name])
        save()

    items = [(n, attrs_of[n]) for n in pending]
    batches = [items[i : i + BATCH_SIZE] for i in range(0, len(items), BATCH_SIZE)]
    known = set(ctx.master_fields)
    for n, batch in enumerate(batches, start=1):
        names = [name for name, _ in batch]
        log.info("%s map batch %d/%d: %s .. %s", target.label, n, len(batches), names[0], names[-1])
        try:
            answers = ctx.llm.complete(
                SYSTEM,
                build_prompt(client, target, ctx.master_fields, ctx.samples, batch, n, len(batches)),
                lambda t, names=names: parse_mapping(t, names, known),
            )
        except LLMError as exc:
            log.warning("%s: map batch %d/%d (%s .. %s) failed, skipped: %s", target.label, n, len(batches), names[0], names[-1], exc)
            result.failed_fields += names
            continue
        for a in answers:
            entry = {k: v for k, v in a.items() if k != "name"}
            if entry["master_field"] and entry["master_field"].split(".")[0] not in MAPPED_ENTITIES:
                log.info("%s: %s -> %s is not a mapped entity; left unmapped", target.label, a["name"], entry["master_field"])
                entry = {"master_field": None, "confidence": 0}
            fields[a["name"]] = entry
            done.add(a["name"])
        persist()
    audit_items = [(n, attrs_of[n]) for n in pending if n in done]
    audit_unmapped(ctx.llm, client, target, audit_items, fields, ctx.master_fields, ctx.samples, on_batch=persist)

    result.review = [
        (name, fields[name]["master_field"]) for name in by_name if str(by_name[name].get("mapping_note", "")).startswith("REVIEW")
    ]
    mapped = sum(1 for r in rows if r["master_field"])
    log.info(
        "%s: %d field(s) mapped, %d without master source, %d failed, %d flagged for review",
        target.label, mapped, len(rows) - mapped - len(result.failed_fields), len(result.failed_fields), len(result.review),
    )
    return result

