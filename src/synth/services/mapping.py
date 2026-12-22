"""Map command: LLM mapping of inbound metadata fields to master fields."""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from synth.services.context_files import ROOT_MASTER_DIR, ContextError, _read_table
from synth.services.discover import DiscoverError, load_config
from synth.services.metadata import (
    MetadataError,
    Summary,
    Target,
    _load_json,
    _write_atomic,
    existing_status,
    output_path,
    read_fields,
    resolve_targets,
)
from synth.utils.llm import LLMClient, LLMConfig, LLMError

log = logging.getLogger("synth.mapping")

MASTER_FIELDS_FILE = ROOT_MASTER_DIR / "master_fields.txt"
BATCH_SIZE = 15  # fields per LLM request
REVIEW_BELOW = 0.8  # confidence under this is flagged review: true
SAMPLES_PER_FIELD = 3
SAMPLE_MAX_CHARS = 30
NOTE_MAX_CHARS = 200
# entities that repeat per record: name -> highest instance (payer_id_1..3, dxcode_1..2)
INSTANCES = {"payer": 3, "dxcode": 2}

SYSTEM = """You map the fields of an inbound specialty-pharmacy file layout to the fields of a synthetic master-data model.
You answer with JSON only, no commentary."""


class MappingError(Exception):
    """User-facing failure; message is shown on the console and logged."""


@dataclass
class MapSummary(Summary):
    """``Summary`` plus the fields flagged ``review: true`` as ``(label, field, master_field)``."""

    review: list[tuple[str, str, str | None]] = field(default_factory=list)


# --------------------------------------------------------------------------- paths / reading
def mapping_path(client_dir: Path, target: Target) -> Path:
    """``clients/<client>/metadata/mapping/<PHARM>_<filetype>_<product>.yaml``."""
    return client_dir / "metadata" / "mapping" / f"{target.label}.yaml"


def read_mapping(path: Path) -> dict[str, dict[str, Any]]:
    """Load a mapping file and return ``field name -> {master_field, instance, ...}``.

    Raises:
        MappingError: If the file cannot be read or has no ``fields`` mapping.
    """
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise MappingError(f"Cannot read mapping file {path}: {exc}") from exc
    fields = data.get("fields") if isinstance(data, dict) else None
    if not isinstance(fields, dict) or not fields:
        raise MappingError(f"{path}: no 'fields' found")
    return fields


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
    """Compact prompt view of one inbound field: description, type, format, allowed values and rule notes."""
    notes = [
        str(r["note"])[:NOTE_MAX_CHARS]
        for r in attrs.get("rules") or []
        if isinstance(r, dict) and r.get("note")
    ]
    item: dict[str, Any] = {"name": name, "description": attrs.get("description"), "datatype": attrs.get("datatype")}
    for key in ("dataformat", "allowed_values"):
        if attrs.get(key):
            item[key] = attrs[key]
    if notes:
        item["notes"] = notes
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
        if isinstance(master, str) and master.strip().casefold() in ("", "null", "none"):
            master = None
        if master is not None:
            if not isinstance(master, str) or master.strip() not in master_fields:
                raise ValueError(f"field '{name}': master_field {master!r} is not in the master field list")
            master = master.strip()
        instance = item.get("instance")
        if isinstance(instance, str) and instance.strip().isdigit():
            instance = int(instance)
        if isinstance(instance, bool) or not (instance is None or isinstance(instance, int)):
            raise ValueError(f"field '{name}': instance must be an integer or null")
        table = master.split(".")[0] if master else None
        if table in INSTANCES:
            if instance is None or not 1 <= instance <= INSTANCES[table]:
                raise ValueError(f"field '{name}': {table}.* needs instance 1-{INSTANCES[table]}, got {instance!r}")
        elif instance is not None:
            if master is not None:
                raise ValueError(f"field '{name}': instance only applies to {', '.join(INSTANCES)}, got {instance!r} for {master}")
            instance = None
        conf = item.get("confidence")
        if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not 0 <= conf <= 1:
            raise ValueError(f"field '{name}': confidence must be a number between 0 and 1, got {conf!r}")
        reason = str(item.get("reason") or "").strip()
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


def flag_review(fields: dict[str, dict[str, Any]]) -> None:
    """Set ``review: true`` (in place) on low-confidence entries and on entries sharing a master target."""
    targets: dict[tuple[str, int | None], list[str]] = {}
    for name, entry in fields.items():
        if entry["master_field"] is not None:
            targets.setdefault((entry["master_field"], entry.get("instance")), []).append(name)
    for name, entry in fields.items():
        shared = entry["master_field"] is not None and len(targets[(entry["master_field"], entry.get("instance"))]) > 1
        if entry["confidence"] < REVIEW_BELOW or shared:
            entry["review"] = True


def render(fields: dict[str, dict[str, Any]]) -> str:
    """Complete file text: header, ``complete: Y`` and the fields block."""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = yaml.safe_dump({"fields": fields}, sort_keys=False, allow_unicode=True, default_flow_style=False, width=10000)
    return f'generated_at: "{stamp}"\ncomplete: Y\n{body}'


# --------------------------------------------------------------------------- orchestration
def _process_target(
    llm: LLMClient, client: str, target: Target, meta_path: Path, out: Path,
    master_fields: list[str], samples: dict[str, list[str]],
) -> dict[str, dict[str, Any]]:
    """Map one metadata file and write the mapping file. Returns the written ``fields``."""
    if not meta_path.is_file():
        raise MappingError(f"Metadata file not found: {meta_path}. Run 'metadata' first.")
    if existing_status(meta_path) != "complete":
        raise MappingError(f"Metadata file {meta_path} is not complete (complete: N). Regenerate it with 'metadata --force'.")
    try:
        meta = read_fields(meta_path)
    except MetadataError as exc:
        raise MappingError(str(exc)) from exc
    items = sorted(meta.items(), key=lambda kv: kv[1]["position"])
    batches = [items[i : i + BATCH_SIZE] for i in range(0, len(items), BATCH_SIZE)]
    log.info("%s: %d field(s) in %d batch(es)", target.label, len(items), len(batches))

    known = set(master_fields)
    fields: dict[str, dict[str, Any]] = {}
    for n, batch in enumerate(batches, start=1):
        names = [name for name, _ in batch]
        log.info("Batch %d/%d: %s .. %s", n, len(batches), names[0], names[-1])
        try:
            answers = llm.complete(
                SYSTEM,
                build_prompt(client, target, master_fields, samples, batch, n, len(batches)),
                lambda t, names=names: parse_mapping(t, names, known),
            )
        except LLMError as exc:
            raise MappingError(f"batch {n}/{len(batches)} ({names[0]} .. {names[-1]}) failed: {exc}") from exc
        for a in answers:
            fields[a["name"]] = {k: v for k, v in a.items() if k != "name"}
    flag_review(fields)
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        _write_atomic(out, render(fields))
    except MetadataError as exc:
        raise MappingError(str(exc)) from exc
    return fields


def run_mapping(
    client: str,
    client_dir: Path,
    product: str | None = None,
    filetype: str | None = None,
    pharmcode: str | None = None,
    force: bool = False,
) -> MapSummary:
    """Create mapping files (inbound field -> master field) for every target matching the filters.

    A target whose mapping file exists is skipped unless ``force`` (an existing ``complete: N`` file is skipped
    with a warning). The file is written only when every batch succeeded, so a failure never leaves a partial
    file; with ``force`` the previous file stays untouched on failure. A failing target is recorded and the
    others continue.

    Raises:
        MappingError: For problems that stop the whole run (config, bad arguments, master fields file, LLM setup).
    """
    t0 = time.perf_counter()
    log.info("map (inbound) start: client=%s product=%s filetype=%s pharmcode=%s force=%s", client, product, filetype, pharmcode, force)
    try:
        config = load_config(client_dir)
        targets = resolve_targets(config, client_dir / "config.yaml", product, filetype, pharmcode)
    except (DiscoverError, MetadataError) as exc:
        raise MappingError(str(exc)) from exc
    log.info("%d target(s): %s", len(targets), ", ".join(t.label for t in targets))

    summary = MapSummary()
    llm: LLMClient | None = None
    master_fields: list[str] | None = None
    samples: dict[str, list[str]] = {}
    try:
        for target in targets:
            out = mapping_path(client_dir, target)
            log.info("--- %s -> %s", target.label, out)
            if out.exists() and not force:
                if existing_status(out) == "complete":
                    log.info("Skipping %s: already exists (use --force to regenerate; manual edits would be lost)", out)
                else:
                    log.warning("Skipping %s: it exists but is INCOMPLETE (complete: N). Use --force to regenerate it", out)
                    summary.incomplete.append(out)
                summary.skipped.append(out)
                continue
            if out.exists():
                log.warning("--force: %s will be overwritten; manual edits are lost", out)
            if llm is None:
                master_fields = load_master_fields()
                samples = _samples(master_fields)
                try:
                    llm = LLMClient(LLMConfig.from_env())
                except (LLMError, ValueError) as exc:
                    raise MappingError(f"LLM configuration problem: {exc}") from exc
            try:
                fields = _process_target(llm, client, target, output_path(client_dir, target), out, master_fields, samples)
            except MappingError as exc:
                log.error("%s failed: %s", target.label, exc)
                summary.failed.append((target.label, str(exc)))
            else:
                summary.generated.append(out)
                for name, entry in fields.items():
                    if entry.get("review"):
                        summary.review.append((target.label, name, entry["master_field"]))
                log.info(
                    "%s: %d field(s) mapped, %d unmapped (null), %d flagged for review",
                    target.label, len(fields), sum(1 for e in fields.values() if e["master_field"] is None),
                    sum(1 for e in fields.values() if e.get("review")),
                )
    finally:
        if llm is not None:
            llm.log_summary()
    log.info(
        "map finished in %.2fs: generated=%d skipped=%d failed=%d",
        time.perf_counter() - t0, len(summary.generated), len(summary.skipped), len(summary.failed),
    )
    return summary
