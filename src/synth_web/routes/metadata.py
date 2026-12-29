"""Metadata and field mapping review."""
from __future__ import annotations

import os
import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from synth.services.mapping import ENTITY_CATEGORY, INSTANCES, MappingError, load_master_fields
from synth.services.metadata import (
    MAPPING_COLUMNS,
    NON_STATUS_COLUMNS,
    STATUS_COLUMNS,
    STATUS_OUTPUT_KEYS,
    MetadataError,
    read_table,
    write_table,
)

from synth_web.auth import User, current_user
from synth_web.status import metadata_summary
from synth_web.workspace import check_version, client_dir, editing, version_of

router = APIRouter(prefix="/api")

# field_name, position, category and confidence are maintained by the program
EDITABLE = {
    "description", "datatype", "dataformat", "allowed_values", "required", "rules",
    "master_field", "instance", "mapping_note", *STATUS_OUTPUT_KEYS,
}
_FILE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,200}\.txt")


class Change(BaseModel):
    index: int
    values: dict[str, str]


class Changes(BaseModel):
    version: str
    changes: list[Change]


def _path(client: str, name: str) -> Path:
    path = client_dir(client) / "metadata" / "inbound" / name
    if not _FILE_NAME.fullmatch(name) or not path.is_file():
        raise HTTPException(404, "Metadata file not found")
    return path


def _read(path: Path) -> tuple[bool, list[dict[str, str]]]:
    try:
        return read_table(path)
    except MetadataError as exc:
        raise HTTPException(422, str(exc)) from exc


def _master_fields() -> list[str]:
    try:
        return load_master_fields()
    except MappingError as exc:
        raise HTTPException(500, str(exc)) from exc


@router.get("/master-fields")
def master_fields(_: User = Depends(current_user)) -> dict:
    return {"fields": _master_fields(), "instances": INSTANCES}


@router.get("/clients/{client}/metadata")
def list_metadata(client: str, _: User = Depends(current_user)) -> list[dict]:
    folder = client_dir(client) / "metadata" / "inbound"
    return [{"name": p.name, **metadata_summary(p)} for p in sorted(folder.glob("*.txt"))]


@router.get("/clients/{client}/metadata/{name}")
def get_metadata(client: str, name: str, _: User = Depends(current_user)) -> dict:
    path = _path(client, name)
    version = version_of(path)
    status_mode, rows = _read(path)
    columns = STATUS_COLUMNS if status_mode else NON_STATUS_COLUMNS
    return {
        "version": version,
        "status_mode": status_mode,
        "columns": list(columns),
        "editable": [c for c in columns if c in EDITABLE],
        "rows": rows,
    }


@router.put("/clients/{client}/metadata/{name}")
def put_metadata(client: str, name: str, body: Changes, request: Request, user: User = Depends(current_user)) -> dict:
    path = _path(client, name)
    known = set(_master_fields())
    with editing(request, client):
        check_version(path, body.version)
        status_mode, rows = _read(path)
        for change in body.changes:
            if not 0 <= change.index < len(rows):
                raise HTTPException(400, "Row does not exist")
            row = rows[change.index]
            values = {k: " ".join(v.replace("|", "/").split()) for k, v in change.values.items()}
            unknown = set(values) - EDITABLE
            if unknown:
                raise HTTPException(400, f"Not editable: {', '.join(sorted(unknown))}")
            for flag in ("required", *STATUS_OUTPUT_KEYS):
                if flag in values and values[flag] not in ("Y", "N"):
                    raise HTTPException(400, f"{flag} must be Y or N")
            remapped = any(k in values and values[k] != row[k] for k in ("master_field", "instance"))
            row.update({k: v for k, v in values.items() if k in row})
            _apply_mapping(row, known, remapped, "mapping_note" in values)
        # test cases do not use the mapping: a mapping-only save must not make current ones look out of date
        cases = path.parents[2] / "testcase" / f"{path.stem}_validation.txt"
        keep_current = (
            all(set(c.values) <= {"master_field", "instance", "mapping_note"} for c in body.changes)
            and cases.is_file() and cases.stat().st_mtime >= path.stat().st_mtime
        )
        write_table(path, status_mode, rows)
        if keep_current:
            os.utime(cases)
    request.app.state.db.record_edit(client, f"metadata/inbound/{name}", user.username)
    return {"version": version_of(path)}


def _apply_mapping(row: dict[str, str], known: set[str], remapped: bool, note_given: bool) -> None:
    """Keep the derived mapping columns consistent with ``master_field``."""
    master = row["master_field"]
    if not master:
        row.update({c: "" for c in MAPPING_COLUMNS})
        return
    entity = master.split(".")[0]
    if remapped:
        if master not in known or entity not in ENTITY_CATEGORY:
            raise HTTPException(400, f"Unknown master field '{master}'")
        row["category"] = ENTITY_CATEGORY[entity]
        row["confidence"] = "1"  # chosen by a person
        if not note_given:
            row["mapping_note"] = ""
        limit = INSTANCES.get(entity)
        if not limit:
            row["instance"] = ""
        elif row["instance"] and row["instance"] not in {str(i) for i in range(1, limit + 1)}:
            raise HTTPException(400, f"{entity} instance must be 1 to {limit}")
