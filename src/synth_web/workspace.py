"""Safe access to files under ``clients/<client>/``."""
from __future__ import annotations

import hashlib
import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from fastapi import HTTPException, Request

from synth.services import store
from synth.services.confluence import ConfluenceError

# Relative on purpose: the server runs from the workspace root, like the CLI.
CLIENTS_DIR = store.CLIENTS_DIR
# an edit waits this long for a CLI run on the same client before giving up
EDIT_WAIT_S = 5

_CLIENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}
# folders of a client that the file browser may read
BROWSABLE = ("output", "testcase", "context", "metadata/inbound")


def check_client_name(name: str) -> str:
    if not _CLIENT_NAME.fullmatch(name) or name.casefold() in _RESERVED:
        raise HTTPException(400, "Client name may use letters, digits, '-' and '_' (max 64), starting with a letter or digit")
    return name


@contextmanager
def store_errors() -> Iterator[None]:
    """Report Confluence problems as HTTP errors."""
    try:
        yield
    except (store.BusyError, store.ConflictError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except (store.SyncError, ConfluenceError) as exc:
        raise HTTPException(502, str(exc)) from exc


@contextmanager
def editing(request: Request, client: str) -> Iterator[None]:
    """Hold while changing a client's files: no run overlaps, and the change is saved to Confluence."""
    with request.app.state.jobs.editing(client), store_errors(), store.session(client, wait=EDIT_WAIT_S):
        yield


def client_dir(client: str) -> Path:
    """The folder of an existing client, fetched from Confluence when configured; 400/404 otherwise."""
    path = CLIENTS_DIR / check_client_name(client)
    with store_errors():
        exists = store.refresh(client) if store.enabled() else path.is_dir()
    if not exists:
        raise HTTPException(404, f"Client '{client}' not found")
    return path


def browsable_file(client: str, relative: str) -> Path:
    """``relative`` resolved inside a browsable folder of the client; 400/404 otherwise."""
    base = client_dir(client).resolve()
    path = (base / relative).resolve()
    if path != base / "config.yaml" and not any(path.parent == (base / folder).resolve() for folder in BROWSABLE):
        raise HTTPException(400, "Path is not inside a browsable folder")
    if not path.is_file():
        raise HTTPException(404, "File not found")
    return path


def version_of(path: Path) -> str | None:
    """Content hash used to detect conflicting edits; None when the file does not exist."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except FileNotFoundError:
        return None


def check_version(path: Path, version: str | None) -> None:
    if version_of(path) != version:
        raise HTTPException(409, f"{path.name} was changed by someone else or by a run. Reload and apply your change again.")


def check_requirement_path(folder: Path, key: str, value: str, current: str) -> None:
    """A workbook path may stay as it is (set up through the CLI) or point at an upload, never anywhere else."""
    if not value or value == current:
        return
    if Path(value).resolve().parent != (folder / "requirements").resolve() or not Path(value).is_file():
        raise HTTPException(400, f"{key} must be an uploaded file")


def write_bytes_atomic(path: Path, content: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(content)
    os.replace(tmp, path)


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def read_pipe(path: Path, limit: int | None = None) -> tuple[list[str], list[list[str]], int]:
    """``(header, rows, total row count)`` of a pipe-delimited file; rows are not padded or checked."""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if not lines:
        return [], [], 0
    body = [ln for ln in lines[1:] if ln.strip()]
    return lines[0].split("|"), [ln.split("|") for ln in body[:limit]], len(body)
