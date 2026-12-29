"""Generate stages 2-4: plan from the mapping, resolve ids from the context row, populate master-mapped fields."""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from synth.services.context_files import (
    CLIENT_PREFIX,
    ROOT_MASTER_DIR,
    ROOT_PREFIX,
    ContextError,
    _read_table,
)
from synth.services.testcase_rules import parse_datatype

Row = dict[str, str]
Plan = list[tuple[str, dict[str, Any], "str | None", "str | None"]]

# master entity (the part before the dot in master_field) -> master file name
ENTITY_FILES = {
    "patients": "patients.txt",
    "prescriber": "prescriber.txt",
    "accounts": "accounts.txt",
    "product": "product.txt",
    "payer": "payer.txt",
    "dxcode": "dxcode.txt",
    "caregiver": "caregiver.txt",
}
# entity with a single context column
SINGLE_SLOT = {
    "patients": "patient_id",
    "prescriber": "prescriber_id",
    "accounts": "pharm_id",
    "product": "product_id",
    "caregiver": "caregiver_id",
}
PAYER_SLOTS ={"primary_": "payer_id_1", "secondary_": "payer_id_2", "tertiary_": "payer_id_3"}
DX_RE = re.compile(r"^dx([12])", re.IGNORECASE)
DATE_FORMATS = {"yyyymmdd": "%Y%m%d", "yyyymmddhhmmss": "%Y%m%d%H%M%S"}
_PARSE_FORMATS = ("%Y-%m-%d", "%Y%m%d", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S", "%Y%m%d%H%M%S")


class GenerateError(Exception):
    """User-facing failure; message is shown on the console and logged."""


class MasterLookup:
    """Resolves prefixed ids (``0-5`` client, ``1-5`` root) to master data rows; each file is read once."""

    def __init__(self, client_dir: Path) -> None:
        """Remember the client folder; master files are loaded lazily and cached."""
        self._client_dir = client_dir
        self._cache: dict[Path, dict[str, Row]] = {}

    def _table(self, prefix: str, filename: str) -> dict[str, Row]:
        """Rows of one master file keyed by id; ``prefix`` picks the client or root copy. Cached per file."""
        if prefix == CLIENT_PREFIX:
            path = self._client_dir / "master_data" / filename
        elif prefix == ROOT_PREFIX:
            path = ROOT_MASTER_DIR / filename
        else:
            raise GenerateError(f"Unknown id prefix '{prefix}' (expected '{CLIENT_PREFIX}' or '{ROOT_PREFIX}')")
        if path not in self._cache:
            if not path.is_file():
                raise GenerateError(f"Master file not found: {path}")
            try:
                rows = _read_table(path)
            except ContextError as exc:
                raise GenerateError(str(exc)) from exc
            self._cache[path] = {r["id"]: r for r in rows if r.get("id")}
        return self._cache[path]

    def column_values(self, entity: str, column: str) -> list[str]:
        """Distinct non-blank values of one column over the client and root master tables of an entity."""
        seen: dict[str, None] = {}
        for prefix in (CLIENT_PREFIX, ROOT_PREFIX):
            for row in self._table(prefix, ENTITY_FILES[entity]).values():
                value = row.get(column, "").strip()
                if value:
                    seen[value] = None
        return list(seen)

    def get(self, prefixed_id: str, entity: str) -> Row:
        """Row of ``entity`` for an id like ``0-5``; raises GenerateError if the id is malformed or not found."""
        prefix, sep, ident = prefixed_id.partition("-")
        if not sep or not ident:
            raise GenerateError(f"{entity}: id '{prefixed_id}' is not of the form <0|1>-<id>")
        row = self._table(prefix + "-", ENTITY_FILES[entity]).get(ident)
        if row is None:
            raise GenerateError(f"{entity}: id '{prefixed_id}' not found in {ENTITY_FILES[entity]}")
        return row


def plan_fields(fields: dict[str, dict[str, Any]], mapping: dict[str, dict[str, Any]]) -> Plan:
    """Stage 2. Per field in position order: (name, attrs, entity, column); entity None = leave blank / computed.

    ``master_field`` comes from the mapping file (see ``map``), not from the metadata.
    """
    plan: Plan = []
    for name, attrs in sorted(fields.items(), key=lambda kv: kv[1]["position"]):
        master = (mapping.get(name) or {}).get("master_field")
        if not master:
            plan.append((name, attrs, None, None))
            continue
        entity, dot, column = str(master).partition(".")
        if not dot or not column:
            raise GenerateError(f"Field '{name}': master_field '{master}' is not <file>.<column>")
        if entity not in ENTITY_FILES and entity != "patient_journey":
            raise GenerateError(f"Field '{name}': unknown master entity '{entity}'")
        plan.append((name, attrs, entity, column))
    return plan


def review_fields(mapping: dict[str, dict[str, Any]], fields: dict[str, Any]) -> list[str]:
    """Names of metadata fields whose mapping row has a ``note`` (``REVIEW: ...`` from map, or the user's own)."""
    return [n for n in fields if (mapping.get(n) or {}).get("note")]


def slot_for(entity: str, field_name: str, instance: int | None = None) -> str:
    """Stage 3. Context column holding the id for a field of a repeated entity (payer / dxcode).

    The mapping file's ``instance`` wins; without it the slot is derived from the field name prefix.
    """
    if instance is not None:
        return f"payer_id_{instance}" if entity == "payer" else f"dxcode_{instance}"
    if entity == "payer":
        for prefix, slot in PAYER_SLOTS.items():
            if field_name.casefold().startswith(prefix):
                return slot
        raise GenerateError(
            f"Field '{field_name}' maps to payer but its name does not start with Primary_/Secondary_/Tertiary_; "
            "cannot tell which payer id to use"
        )
    match = DX_RE.match(field_name)
    if not match:
        raise GenerateError(f"Field '{field_name}' maps to dxcode but its name does not start with Dx1/Dx2; cannot tell which dxcode id to use")
    return f"dxcode_{match.group(1)}"


class RowResolver:
    """Stage 3 for one context row: field -> master row, resolved once per context slot."""

    def __init__(self, lookup: MasterLookup, ctx: Row, instances: dict[str, Any], context_path: Path) -> None:
        """Bind the resolver to one context row; ``instances`` maps field name to payer/dxcode instance."""
        self._lookup, self._ctx, self._instances, self._context_path = lookup, ctx, instances, context_path
        self._cache: dict[str, Row | None] = {}

    def __call__(self, entity: str, name: str) -> Row | None:
        """Master row of ``entity`` for field ``name``; None when the context slot is blank."""
        slot = SINGLE_SLOT.get(entity) or slot_for(entity, name, self._instances.get(name))
        if slot not in self._ctx:
            raise GenerateError(f"Context file {self._context_path} has no column '{slot}'")
        ident = self._ctx[slot].strip()
        if not ident:
            return None
        if slot not in self._cache:
            self._cache[slot] = self._lookup.get(ident, entity)
        return self._cache[slot]


def format_value(value: str, field_name: str, attrs: dict[str, Any]) -> str:
    """Convert dates to the metadata dataformat and keep only digits for integer fields."""
    if not value:
        return ""
    fmt = str(attrs.get("dataformat") or "").strip().lower()
    if fmt in DATE_FORMATS:
        for candidate in _PARSE_FORMATS:
            try:
                return datetime.strptime(value, candidate).strftime(DATE_FORMATS[fmt])
            except ValueError:
                continue
        raise GenerateError(f"Field '{field_name}': cannot convert '{value}' to {fmt}")
    parsed = parse_datatype(attrs.get("datatype"))
    if parsed and parsed[0] == "integer":
        digits = re.sub(r"\D", "", value)
        if not digits:
            raise GenerateError(f"Field '{field_name}' is integer but value '{value}' has no digits")
        return digits
    return value


def populate_field(
    name: str,
    attrs: dict[str, Any],
    entity: str | None,
    column: str | None,
    resolve: RowResolver,
    ctx: Row,
    step: Row,
) -> str:
    """Stage 4. Value of one mapped field for one journey step; blank when unmapped / blank id."""
    if entity is None:
        return ""
    if entity == "patient_journey":
        if column == "pharmcode":
            raw = ctx.get("pharmcode", "")
        else:
            # The mapping decides which journey column is written (status vs statuscode, ...).
            if column not in step:
                raise GenerateError(f"Field '{name}': patient_journey has no column '{column}'")
            raw = step[column]
            if not raw.strip():
                raise GenerateError(
                    f"Field '{name}' is mapped to patient_journey.{column} but patient_journey.txt has no value "
                    f"in '{column}' for journey id {step.get('id')}; regenerate the journey with 'discover -stf"
                    f"{' -cd' if column.endswith('code') else ''}' or change the mapping in the metadata file"
                )
    else:
        row = resolve(entity, name)
        if row is None:
            return ""
        if column not in row:
            raise GenerateError(f"Field '{name}': {ENTITY_FILES[entity]} has no column '{column}'")
        raw = row[column]
    return format_value(raw, name, attrs)
