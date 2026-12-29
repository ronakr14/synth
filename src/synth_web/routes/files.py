"""Browse, edit and download client files; rebuild context files."""
from __future__ import annotations

import io
import os
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from synth.services.context_files import ContextError, run_context_files
from synth.services.discover import DiscoverError, load_config
from synth.services.store import REQUIREMENT_KEYS

from synth_web.auth import User, current_user
from synth_web.editing import (
    PipeFile,
    check_context,
    check_testcases,
    context_options,
    kind_of,
    map_path,
    parse_config,
    remap,
    testcase_options,
)
from synth_web.workspace import (
    BROWSABLE,
    browsable_file,
    check_requirement_path,
    check_version,
    client_dir,
    editing,
    read_pipe,
    version_of,
    write_atomic,
    write_bytes_atomic,
)

router = APIRouter(prefix="/api/clients/{client}")

MAX_EDIT_ROWS = 20_000
EDITABLE = ("config", "output", "testcase", "context")


def _entry(path: Path, relative: str) -> dict:
    stat = path.stat()
    return {
        "name": path.name,
        "path": relative,
        "size": stat.st_size,
        "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
    }


@router.get("/files")
def list_files(client: str, _: User = Depends(current_user)) -> dict:
    base = client_dir(client)
    config = base / "config.yaml"
    result = {"config": [_entry(config, "config.yaml")] if config.is_file() else []}
    for folder in BROWSABLE:
        entries = [_entry(p, f"{folder}/{p.name}") for p in (base / folder).glob("*.txt")]
        result[folder] = sorted(entries, key=lambda e: (e["modified"], e["name"]), reverse=True)
    return result


@router.get("/file")
def read_file(client: str, path: str, _: User = Depends(current_user)) -> dict:
    target = browsable_file(client, path)
    folder = client_dir(client)
    relative = target.relative_to(folder.resolve()).as_posix()
    kind = kind_of(relative)
    version = version_of(target)
    raw = target.read_bytes()
    base = {"path": relative, "kind": kind, "version": version, "reason": None}
    try:
        text = raw.decode("utf-8")
        parsed = PipeFile.parse(raw)
    except UnicodeDecodeError:
        return {**base, "header": [], "rows": [], "total": 0, "editable": False,
                "reason": "This file is not UTF-8 text. Download it instead."}
    if kind == "config":
        return {**base, "text": text.replace("\r\n", "\n"), "editable": True}

    rows = parsed.rows()
    result = {
        **base, "header": parsed.header, "rows": rows[:MAX_EDIT_ROWS], "total": len(rows),
        "editable": kind in EDITABLE, "options": {}, "sequences": {}, "map": None,
    }
    if len(rows) > MAX_EDIT_ROWS:
        result.update(editable=False, reason=f"Only the first {MAX_EDIT_ROWS} rows are shown. Download the file to change it.")
    if kind == "testcase":
        result["options"] = testcase_options(folder, target)
    elif kind == "context":
        result["options"], result["sequences"] = context_options(folder, target)
    mapping = map_path(target)
    if mapping and mapping.is_file():
        header, mapped, _total = read_pipe(mapping, MAX_EDIT_ROWS)
        result["map"] = {"header": header, "rows": mapped}
    return result


class Append(BaseModel):
    values: list[str]
    source: int | None = None  # row this one was duplicated from


class FileEdit(BaseModel):
    path: str
    version: str
    mode: Literal["overwrite", "copy"] = "overwrite"
    updates: dict[int, dict[int, str]] = {}
    deletes: list[int] = []
    appends: list[Append] = []
    text: str | None = None  # config.yaml only


def _copy_path(path: Path) -> Path:
    stem = re.sub(r"_edited_\d{14}(_\d+)?$", "", path.stem)
    name = f"{stem}_edited_{datetime.now():%Y%m%d%H%M%S}"
    target, n = path.with_name(f"{name}{path.suffix}"), 1
    while target.exists():
        n += 1
        target = path.with_name(f"{name}_{n}{path.suffix}")
    return target


def _save_config(folder: Path, path: Path, text: str) -> None:
    config = parse_config(text)
    try:
        current = load_config(folder)
    except DiscoverError:
        current = {}
    for key in REQUIREMENT_KEYS:
        value, old = config.get(key), current.get(key)
        if value == old or value is None:
            continue
        if not isinstance(value, str):
            raise HTTPException(400, f"{key} must be a file path")
        # the onboard placeholders are not paths
        if value.strip().startswith(("inbound excel", "outbound excel", "main excel")):
            continue
        check_requirement_path(folder, key, value.strip(), str(old or "").strip())
    write_atomic(path, text.replace("\r\n", "\n"))


def _save_table(folder: Path, path: Path, kind: str, body: FileEdit) -> Path:
    parsed = PipeFile.parse(path.read_bytes())
    if len(parsed.data) > MAX_EDIT_ROWS:
        raise HTTPException(400, "This file is too large to edit here")
    deletes = set(body.deletes)
    updates = {row: values for row, values in body.updates.items() if row not in deletes}
    content = parsed.edited(updates, deletes, [a.values for a in body.appends])

    # the rows a person touched, as they will be saved
    after = PipeFile.parse(content).rows()
    survivors = [n for n in range(len(parsed.data)) if n not in deletes]
    changed = [after[i] for i, n in enumerate(survivors) if n in updates] + after[len(survivors):]
    if kind == "testcase":
        check_testcases(folder, path, content, changed)
    elif kind == "context":
        check_context(folder, path, content, changed)

    target = _copy_path(path) if body.mode == "copy" else path
    mapping = map_path(path)
    new_map = None
    if mapping and mapping.is_file() and (body.mode == "copy" or deletes or body.appends):
        new_map = remap(PipeFile.parse(mapping.read_bytes()), survivors, [a.source for a in body.appends])

    # test cases that are already out of date must not look current because someone edited one
    stale_since = None
    if kind == "testcase":
        metadata = folder / "metadata" / "inbound" / f"{path.stem.removesuffix('_validation')}.txt"
        if metadata.is_file() and metadata.stat().st_mtime > path.stat().st_mtime:
            stale_since = path.stat().st_mtime
    write_bytes_atomic(target, content)
    if stale_since:
        os.utime(target, (stale_since, stale_since))
    if new_map is not None:
        write_bytes_atomic(map_path(target), new_map)
    return target


@router.put("/file")
def write_file(client: str, body: FileEdit, request: Request, user: User = Depends(current_user)) -> dict:
    folder = client_dir(client)
    with editing(request, client):
        path = browsable_file(client, body.path)
        relative = path.relative_to(folder.resolve()).as_posix()
        kind = kind_of(relative)
        if kind not in EDITABLE:
            raise HTTPException(400, "This file cannot be edited here")
        if body.mode == "copy" and kind != "output":
            raise HTTPException(400, "Only generated files can be saved as a copy")
        check_version(path, body.version)
        if kind == "config":
            if body.text is None:
                raise HTTPException(400, "No text to save")
            _save_config(folder, path, body.text)
            target = path
        else:
            try:
                target = _save_table(folder, path, kind, body)
            except UnicodeDecodeError as exc:
                raise HTTPException(400, "This file is not UTF-8 text") from exc
    saved = target.name if relative == "config.yaml" else f"{relative.rpartition('/')[0]}/{target.name}"
    request.app.state.db.record_edit(client, saved, user.username)
    return {"path": saved}


@router.get("/download")
def download(client: str, path: str, _: User = Depends(current_user)) -> FileResponse:
    target = browsable_file(client, path)
    return FileResponse(target, filename=target.name, media_type="text/plain")


@router.get("/zip")
def download_zip(client: str, folder: str, _: User = Depends(current_user)) -> Response:
    base = client_dir(client)
    if folder not in BROWSABLE:
        raise HTTPException(400, "Unknown folder")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted((base / folder).glob("*.txt")):
            archive.write(path, path.name)
    name = f"{client}_{folder.replace('/', '_')}.zip"
    return Response(
        buffer.getvalue(), media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.post("/context/rebuild")
def rebuild_context(client: str, request: Request, user: User = Depends(current_user)) -> dict:
    folder = client_dir(client)
    # only the files that exist: generate creates them per pharmacy it actually builds, and a
    # configured code without any account (for example a hub) would fail the whole rebuild
    codes = sorted(p.name.removesuffix("_context.txt") for p in (folder / "context").glob("*_context.txt"))
    if not codes:
        raise HTTPException(422, "There are no context files yet; generate creates them.")
    with editing(request, client):
        try:
            written = run_context_files(client, folder, force=True, codes=codes)
        except ContextError as exc:
            raise HTTPException(422, str(exc)) from exc
    request.app.state.db.record_edit(client, "context", user.username)
    return {"written": [p.name for p in written]}
