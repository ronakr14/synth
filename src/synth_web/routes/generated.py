"""Generated files of a client: list, soft delete, restore and download.

A soft delete renames ``output/x.txt`` to ``output/x.txt.deleted``. Everything that looks for ``*.txt`` then skips
it, and the Confluence sync carries the rename over like any other change.
"""
from __future__ import annotations

import io
import re
import zipfile
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from synth_web.auth import User, current_user
from synth_web.editing import map_path
from synth_web.routes.files import _entry
from synth_web.status import GENERATED
from synth_web.workspace import browsable_file, client_dir, editing

router = APIRouter(prefix="/api/clients/{client}/generated")

DELETED = ".deleted"
MAP_SUFFIX = "_testcase_map.txt"

_NAME = re.compile(
    rf"^(?P<pharmcode>.+?)_(?P<filetype>{'|'.join(GENERATED)})_(?P<product>.+?)"
    r"(?:_(?P<kind>validation|schema_(?P<variant>[a-z_]+)))?"
    r"_(?P<stamp>\d{14})(?P<edited>_edited_(?P<edit_stamp>\d{14})(?:_\d+)?)?"
    r"(?:_testcase_map)?\.txt$",
    re.IGNORECASE,
)


def _describe(name: str) -> dict:
    """What a generated file's name says about it; ``type`` is "other" for a name generate did not make."""
    match = _NAME.match(name)
    if not match:
        return {"pharmcode": "", "filetype": "", "product": "", "type": "other", "variant": "", "edited": False,
                "generated": None}
    kind = (match["kind"] or "normal").lower()
    try:
        made = datetime.strptime(match["edit_stamp"] or match["stamp"], "%Y%m%d%H%M%S").isoformat()
    except ValueError:
        made = None
    return {
        "pharmcode": match["pharmcode"],
        "filetype": match["filetype"].lower(),
        "product": match["product"],
        "type": "schema" if kind.startswith("schema_") else kind,
        "variant": match["variant"] or "",
        "edited": bool(match["edited"]),
        "generated": made,
    }


@router.get("")
def list_generated(client: str, deleted: bool = False, _: User = Depends(current_user)) -> list[dict]:
    folder = client_dir(client) / "output"
    suffix = DELETED if deleted else ""
    found = {p.name.removesuffix(suffix): p for p in folder.glob(f"*.txt{suffix}")}
    result = []
    for name, path in found.items():
        # a test case map is shown as part of its data file
        if name.endswith(MAP_SUFFIX) and name.removesuffix(MAP_SUFFIX) + ".txt" in found:
            continue
        entry = {**_entry(path, f"output/{path.name}"), "name": name, **_describe(name)}
        entry["generated"] = entry["generated"] or entry["modified"]
        entry["has_map"] = name.removesuffix(".txt") + MAP_SUFFIX in found
        result.append(entry)
    return sorted(result, key=lambda e: (e["generated"], e["name"]), reverse=True)


class Selection(BaseModel):
    paths: list[str]


def _selected(client: str, paths: list[str], deleted: bool | None) -> list[Path]:
    """The chosen files and their test case maps, all checked before anything is changed.

    ``deleted`` says which state the files must be in; None accepts both.
    """
    if not paths:
        raise HTTPException(400, "No files selected")
    output = (client_dir(client) / "output").resolve()
    found: dict[Path, None] = {}  # ordered, without repeats
    for relative in paths:
        path = browsable_file(client, relative)
        is_deleted = path.name.endswith(DELETED)
        name = path.name.removesuffix(DELETED)
        if path.parent != output or not name.endswith(".txt") or (deleted is not None and is_deleted != deleted):
            raise HTTPException(400, f"Not a {'deleted' if deleted else 'generated'} file: {relative}")
        found[path] = None
        mapping = map_path(path.with_name(name))
        if mapping:
            companion = mapping.with_name(mapping.name + (DELETED if is_deleted else ""))
            if companion.is_file():
                found[companion] = None
    return list(found)


def _rename(client: str, body: Selection, request: Request, user: User, restore: bool) -> dict:
    with editing(request, client):
        paths = _selected(client, body.paths, deleted=restore)
        moves = [(p, p.with_name(p.name.removesuffix(DELETED) if restore else p.name + DELETED)) for p in paths]
        taken = [target.name for _, target in moves if target.exists()]
        if taken:
            raise HTTPException(409, f"A file with this name already exists: {', '.join(taken)}")
        for path, target in moves:
            path.rename(target)
            request.app.state.db.record_edit(client, f"output/{target.name}", user.username)
    return {"count": len(body.paths)}


@router.post("/delete")
def delete_generated(client: str, body: Selection, request: Request, user: User = Depends(current_user)) -> dict:
    return _rename(client, body, request, user, restore=False)


@router.post("/restore")
def restore_generated(client: str, body: Selection, request: Request, user: User = Depends(current_user)) -> dict:
    return _rename(client, body, request, user, restore=True)


@router.post("/zip")
def zip_generated(client: str, body: Selection, _: User = Depends(current_user)) -> Response:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in _selected(client, body.paths, deleted=None):
            archive.write(path, path.name.removesuffix(DELETED))
    return Response(
        buffer.getvalue(), media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{client}_generated.zip"'},
    )
