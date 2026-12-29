"""config.yaml as a form, and requirement workbook uploads."""
from __future__ import annotations

import io
import re
from pathlib import Path

import openpyxl
import yaml
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from pydantic import BaseModel

from synth.services.discover import DiscoverError, load_config, require_config_str

from synth_web.auth import User, current_user
from synth_web.status import pharmcodes_of, targets_of
from synth_web.workspace import check_requirement_path, check_version, client_dir, editing, version_of, write_atomic

router = APIRouter(prefix="/api/clients/{client}")

# upload kind -> config key
KINDS = {"main": "main_requirement", "ib": "ib_requirement", "ob": "ob_requirement"}
SHEET_KEYS = ("product_details_sheet", "status_map_sheet")
MAX_UPLOAD = 25 * 1024 * 1024
_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


class IbEntry(BaseModel):
    product: str
    filetype: str
    pharmcode: str
    sheet: str


class ConfigForm(BaseModel):
    version: str | None
    main_requirement: str = ""
    ib_requirement: str = ""
    ob_requirement: str = ""
    product_details_sheet: str = ""
    status_map_sheet: str = ""
    sp_pharmcodes: list[str] = []
    ib: list[IbEntry] = []


def _sheet_names(source: Path | io.BytesIO) -> list[str]:
    wb = openpyxl.load_workbook(source, read_only=True)
    try:
        return list(wb.sheetnames)
    finally:
        wb.close()


def _value(config: dict, key: str, folder: Path) -> str:
    try:
        return require_config_str(config, key, folder)
    except DiscoverError:
        return ""


def _sheets_of(path: str) -> list[str]:
    if not path or not Path(path).is_file():
        return []
    try:
        return _sheet_names(Path(path))
    except Exception:  # noqa: BLE001 - an unreadable workbook just has no sheet list
        return []


@router.get("/config")
def get_config(client: str, _: User = Depends(current_user)) -> dict:
    folder = client_dir(client)
    path = folder / "config.yaml"
    try:
        config = load_config(folder)
    except DiscoverError as exc:
        raise HTTPException(422, f"{exc}. Fix the file on the server, then reload.") from exc
    values = {key: _value(config, key, folder) for key in (*KINDS.values(), *SHEET_KEYS)}
    # everything attached in Confluence or uploaded here, so one can be picked without uploading it again
    workbooks = [
        {"path": p.as_posix(), "sheets": _sheets_of(p.as_posix())}
        for p in sorted((folder / "requirements").glob("*.xlsx"))
    ]
    return {
        "workbooks": workbooks,
        "version": version_of(path),
        **values,
        "sp_pharmcodes": pharmcodes_of(config),
        "ib": [
            {"product": t.product, "filetype": t.filetype, "pharmcode": t.pharmcode, "sheet": t.sheet}
            for t in targets_of(config, folder)
        ],
        "sheets": {kind: _sheets_of(values[key].strip()) for kind, key in KINDS.items()},
    }


@router.post("/requirements/{kind}")
def upload_requirement(
    client: str, kind: str, file: UploadFile, request: Request, user: User = Depends(current_user)
) -> dict:
    folder = client_dir(client)
    if kind not in KINDS:
        raise HTTPException(404, "Unknown requirement kind")
    original = Path((file.filename or "").replace("\\", "/")).name
    if Path(original).suffix.lower() != ".xlsx":
        raise HTTPException(400, "Only .xlsx files are accepted")
    data = file.file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "File is larger than 25 MB")
    try:
        sheets = _sheet_names(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, "This file cannot be opened as an Excel workbook") from exc
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(original).stem).strip("._")[:80] or "requirement"
    target = folder / "requirements" / f"{kind}_{stem}.xlsx"
    with editing(request, client):
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(data)
    request.app.state.db.record_edit(client, f"requirements/{target.name}", user.username)
    return {"path": target.as_posix(), "sheets": sheets}


@router.put("/config")
def put_config(client: str, body: ConfigForm, request: Request, user: User = Depends(current_user)) -> dict:
    folder = client_dir(client)
    path = folder / "config.yaml"
    codes = list(dict.fromkeys(c.strip().upper() for c in body.sp_pharmcodes if c.strip()))
    for code in codes:
        if not _NAME.fullmatch(code):
            raise HTTPException(400, f"Pharmacy code '{code}' may use letters, digits, '-' and '_' only")

    ib: dict = {}
    for entry in body.ib:
        product, filetype, code = entry.product.strip(), entry.filetype.strip(), entry.pharmcode.strip().upper()
        if not all(_NAME.fullmatch(v) for v in (product, filetype, code)):
            raise HTTPException(400, "Product, file type and pharmacy code may use letters, digits, '-' and '_' only")
        if not entry.sheet.strip():
            raise HTTPException(400, f"Choose a sheet for {product} / {filetype} / {code}")
        by_code = ib.setdefault(product, {}).setdefault(filetype, {})
        if code in by_code:
            raise HTTPException(400, f"{product} / {filetype} / {code} is listed twice")
        by_code[code] = entry.sheet

    with editing(request, client):
        check_version(path, body.version)
        try:
            config = load_config(folder)
        except DiscoverError as exc:
            raise HTTPException(422, str(exc)) from exc
        for key in KINDS.values():
            check_requirement_path(folder, key, getattr(body, key).strip(), _value(config, key, folder).strip())
        config["client"] = client
        for key in (*KINDS.values(), *SHEET_KEYS):
            value = getattr(body, key)
            if value.strip():
                config[key] = value
            else:
                config.pop(key, None)
        config["sp_pharmcodes"] = codes
        config["ib"] = ib
        if "<" in str(config.get("ob", "")):  # untouched onboard placeholder
            config.pop("ob")
        write_atomic(path, yaml.safe_dump(config, sort_keys=False, allow_unicode=True))
    request.app.state.db.record_edit(client, "config.yaml", user.username)
    return {"version": version_of(path)}
