"""Client list, creation and pipeline status."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from synth.services import store

from synth_web.auth import User, current_user
from synth_web.db import Database
from synth_web.status import pipeline
from synth_web.workspace import CLIENTS_DIR, check_client_name, client_dir, store_errors

router = APIRouter(prefix="/api/clients")


class NewClient(BaseModel):
    name: str


def _status(client: str, db: Database) -> dict:
    """Pipeline status, remembered so the client list can show it without fetching the client."""
    result = pipeline(client, CLIENTS_DIR / client, db)
    db.save_steps(client, result["steps"])
    return result


def _names() -> list[str]:
    if store.enabled():
        with store_errors():
            return store.list_clients()
    if not CLIENTS_DIR.is_dir():
        return []
    return sorted(
        (p.name for p in CLIENTS_DIR.iterdir() if (p / "config.yaml").is_file()), key=str.casefold
    )


@router.get("")
def list_clients(request: Request, _: User = Depends(current_user)) -> list[dict]:
    db = request.app.state.db
    result = []
    for name in _names():
        # without a local copy, show the steps as last seen
        cached = (CLIENTS_DIR / name / "config.yaml").is_file()
        steps = _status(name, db)["steps"] if cached else db.saved_steps(name)
        last = db.one("SELECT * FROM runs WHERE client = ? ORDER BY id DESC LIMIT 1", name)
        result.append({"name": name, "steps": steps, "last_run": last})
    return result


@router.post("")
def create_client(body: NewClient, request: Request, user: User = Depends(current_user)) -> dict:
    name = check_client_name(body.name.strip())
    with request.app.state.jobs.editing(name), store_errors():
        try:
            store.create_client(name, keep_copy=True)
        except FileExistsError as exc:
            raise HTTPException(409, f"Client '{name}' already exists") from exc
    request.app.state.db.record_edit(name, "config.yaml", user.username)
    return {"name": name}


@router.get("/{client}")
def get_client(client: str, request: Request, _: User = Depends(current_user)) -> dict:
    client_dir(client)
    return {
        **_status(client, request.app.state.db),
        "confluence": store.enabled(),
        "conflicts": store.problems(client),
    }


@router.post("/{client}/refresh")
def refresh_client(client: str, _: User = Depends(current_user)) -> dict:
    """Fetch the latest files from Confluence now."""
    client_dir(client)
    if store.enabled():
        with store_errors():
            store.refresh(client, force=True)
    return {}
