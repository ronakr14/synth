"""Client master data editors."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from synth.services.context import MASTER_FILES, ROOT_MASTER_DIR

from synth_web.auth import User, current_user
from synth_web.workspace import check_version, client_dir, editing, read_pipe, version_of, write_atomic

router = APIRouter(prefix="/api/clients/{client}/master")

NAMES = (*MASTER_FILES, "caregiver.txt")
# the context builder needs at least this many rows when a client file has any
MIN_ROWS = {"payer.txt": 3, "dxcode.txt": 2}


class Table(BaseModel):
    version: str | None
    rows: list[list[str]]


def _check(name: str) -> str:
    if name not in NAMES:
        raise HTTPException(404, "Unknown master data file")
    return name


def _root_header(name: str) -> list[str]:
    return read_pipe(ROOT_MASTER_DIR / name, 0)[0]


@router.get("")
def list_master(client: str, _: User = Depends(current_user)) -> list[dict]:
    folder = client_dir(client) / "master_data"
    result = []
    for name in NAMES:
        path = folder / name
        count = read_pipe(path, 0)[2] if path.is_file() else 0
        result.append({"name": name, "rows": count, "using_root": count == 0})
    return result


@router.get("/{name}")
def get_master(client: str, name: str, _: User = Depends(current_user)) -> dict:
    path = client_dir(client) / "master_data" / _check(name)
    version = version_of(path)
    header, rows, _total = read_pipe(path) if path.is_file() else (_root_header(name), [], 0)
    header = header or _root_header(name)
    root_header, root_rows, _count = read_pipe(ROOT_MASTER_DIR / name)
    return {
        "version": version,
        "header": header,
        "rows": [(r + [""] * len(header))[: len(header)] for r in rows],
        "root_rows": root_rows if root_header == header else [],
        "min_rows": MIN_ROWS.get(name, 0),
    }


@router.put("/{name}")
def put_master(client: str, name: str, body: Table, request: Request, user: User = Depends(current_user)) -> dict:
    path: Path = client_dir(client) / "master_data" / _check(name)
    with editing(request, client):
        check_version(path, body.version)
        header = (read_pipe(path, 0)[0] if path.is_file() else []) or _root_header(name)
        rows = [r for r in body.rows if any(c.strip() for c in r)]
        ids: set[str] = set()
        for n, row in enumerate(rows, start=1):
            if len(row) != len(header):
                raise HTTPException(400, f"Row {n} must have {len(header)} values")
            if any("|" in c or "\n" in c or "\r" in c for c in row):
                raise HTTPException(400, f"Row {n}: values cannot contain '|' or line breaks")
            if header[0] == "id":
                if not row[0].strip().isdigit() or row[0] in ids:
                    raise HTTPException(400, f"Row {n}: id must be a unique whole number")
                ids.add(row[0])
        if rows and len(rows) < MIN_ROWS.get(name, 0):
            raise HTTPException(400, f"{name} needs at least {MIN_ROWS[name]} rows, or none to use the shared data")
        write_atomic(path, "\n".join(["|".join(header), *("|".join(r) for r in rows)]) + "\n")
    request.app.state.db.record_edit(client, f"master_data/{name}", user.username)
    return {"version": version_of(path)}
