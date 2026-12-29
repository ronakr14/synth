"""Confluence as the permanent store, with ``clients/<client>/`` as a temporary copy.

The CLI and the web server both go through here. When Confluence is not configured every
function leaves the local folder alone, so Synth works as before.

A sync compares three things per file: the local content, the attachment version in Confluence,
and what both were at the last sync (``clients/<client>/.sync.json``). A file changed on one side
is copied to the other; a file changed differently on both sides is a conflict and is left alone.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from filelock import FileLock, Timeout

from synth.services.confluence import PREFIX, Confluence, ConfluenceError, Settings, load_settings
from synth.services.onboard import CLIENT_FOLDERS, onboard_client

log = logging.getLogger("synth.store")

CLIENTS_DIR = Path("clients")
STATE_FILE = ".sync.json"
REQUIREMENTS = "requirements"
REQUIREMENT_KEYS = ("main_requirement", "ib_requirement", "ob_requirement")
LOCK_WAIT_S = 3600.0
REFRESH_S = 30.0

# page suffix ("" is the client page itself) -> local folders kept there
PAGES = {
    "": (REQUIREMENTS,),
    "Setup": ("master_data", "master_rules"),  # and config.yaml
    "Metadata": ("metadata/inbound",),
    "Test cases": ("testcase",),
    "Output": ("output",),
    "Context": ("context",),
}
_CLIENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_SAFE_FILE = re.compile(r'[^<>:"/\\|?*\x00-\x1f]{1,200}')
_COMMENT = re.compile(r"synth sha256=([0-9a-f]{64}) mtime=(\d+(?:\.\d+)?)")

_listed: tuple[float, list[str]] | None = None  # cached client names for the web list


class SyncError(RuntimeError):
    """A client's files cannot be synchronised."""


class BusyError(SyncError):
    """Another run or edit holds the client."""


class ConflictError(SyncError):
    def __init__(self, client: str, files: list[str]) -> None:
        self.files = files
        super().__init__(
            f"Changed both in Confluence and locally: {', '.join(files)}. Choose one side with "
            f"'synth sync -c {client} --keep-local' or '--keep-confluence'."
        )


def settings() -> Settings | None:
    return load_settings()


def enabled() -> bool:
    return load_settings() is not None


def _connect() -> Confluence:
    found = load_settings()
    if not found:
        raise SyncError("Confluence is not configured: set CONFLUENCE_ROOT_PAGE_ID in .env")
    return Confluence(found)


def _check_name(client: str) -> None:
    if not _CLIENT_NAME.fullmatch(client):
        raise SyncError(f"Client name '{client}' may use letters, digits, '-' and '_' only")


def client_names(api: Confluence) -> dict[str, str]:
    """``{client name: page id}`` of the clients in Confluence."""
    return {
        title[len(PREFIX):]: page_id
        for title, page_id in api.client_pages().items()
        if _CLIENT_NAME.fullmatch(title[len(PREFIX):])
    }


def list_clients(max_age: float = REFRESH_S) -> list[str]:
    global _listed
    if not _listed or time.time() - _listed[0] > max_age:
        with _connect() as api:
            _listed = (time.time(), sorted(client_names(api), key=str.casefold))
    return _listed[1]


# --------------------------------------------------------------------------- local side
def _lock(client: str, wait: float) -> FileLock:
    folder = CLIENTS_DIR / ".locks"
    folder.mkdir(parents=True, exist_ok=True)
    lock = FileLock(folder / f"{client.casefold()}.lock")
    try:
        lock.acquire(timeout=0)
    except Timeout:
        if wait >= 60:
            log.info("Client '%s' is in use; waiting for it to be free", client)
        try:
            lock.acquire(timeout=wait)
        except Timeout as exc:
            raise BusyError(f"Client '{client}' is busy with another run or edit") from exc
    return lock


def _load_state(folder: Path) -> dict:
    try:
        state = json.loads((folder / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    state.setdefault("files", {})
    state.setdefault("conflicts", [])
    return state


def _save_state(folder: Path, state: dict) -> None:
    tmp = folder / f"{STATE_FILE}.tmp"
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, folder / STATE_FILE)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _page_of(rel: str) -> tuple[str, str]:
    """``(page suffix, attachment name)`` of a tracked relative path."""
    folder, _, name = rel.rpartition("/")
    if rel == "config.yaml":
        return "Setup", rel
    for suffix, folders in PAGES.items():
        if folder in folders:
            # master_data and master_rules share a page, so their names carry the folder
            return suffix, f"{folder}__{name}" if suffix == "Setup" else name
    raise ValueError(rel)


def _rel_of(suffix: str, attachment: str) -> str | None:
    """Local path for an attachment; None for attachments Synth does not manage."""
    if suffix == "Setup":
        if attachment == "config.yaml":
            return attachment
        folder, found, name = attachment.partition("__")
        if not found or folder not in PAGES["Setup"]:
            return None
    else:
        folder, name = PAGES[suffix][0], attachment
    if not _SAFE_FILE.fullmatch(name) or name.startswith(".") or name != name.rstrip(". ") or name.endswith(".tmp"):
        return None
    if folder == REQUIREMENTS and not name.lower().endswith(".xlsx"):
        return None
    return f"{folder}/{name}"


def _local_files(folder: Path) -> dict[str, Path]:
    found = {}
    if (folder / "config.yaml").is_file():
        found["config.yaml"] = folder / "config.yaml"
    for suffix, folders in PAGES.items():
        for sub in folders:
            if not (folder / sub).is_dir():
                continue
            for path in (folder / sub).iterdir():
                if path.is_file() and _rel_of(suffix, f"{sub}__{path.name}" if suffix == "Setup" else path.name):
                    found[f"{sub}/{path.name}"] = path
    return found


def _is_clean(folder: Path) -> bool:
    """True when deleting the folder loses nothing."""
    state = _load_state(folder)
    if state["conflicts"]:
        return False
    tracked = state["files"]
    for path in folder.rglob("*"):
        if not path.is_file() or path.name in (STATE_FILE, f"{STATE_FILE}.tmp") or path.suffix == ".tmp":
            continue
        base = tracked.get(path.relative_to(folder).as_posix())
        if not base or base["sha"] != _sha(path.read_bytes()):
            return False
    return True


def _remove_if_clean(folder: Path) -> bool:
    if not folder.is_dir() or not _is_clean(folder):
        return False
    shutil.rmtree(folder, ignore_errors=True)
    log.debug("Removed the temporary copy %s", folder)
    return True


# --------------------------------------------------------------------------- sync
def _remote_time(info: dict, sha: str) -> float | None:
    """The file's original modified time, or when the attachment was saved in Confluence."""
    match = _COMMENT.search(info["comment"])
    if match and match[1] == sha:
        return float(match[2])
    try:
        return datetime.fromisoformat(info["created"].replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class _Client:
    """One client's pages in Confluence."""

    def __init__(self, api: Confluence, client: str, create: bool) -> None:
        self.api = api
        self.title = f"{PREFIX}{client}"
        page = api.client_pages().get(self.title)
        if not page:
            if not create:
                raise SyncError(
                    f"Client '{client}' is not in Confluence (no page '{self.title}'). "
                    f"To upload a local client run: synth sync -c {client} --keep-local"
                )
            page = api.create_page(self.title)
        children = api.child_pages(page)
        self.pages = {"": page}
        for suffix in PAGES:
            if suffix and f"{self.title} - {suffix}" in children:
                self.pages[suffix] = children[f"{self.title} - {suffix}"]

    def page(self, suffix: str) -> str:
        """The page for ``suffix``, created if missing."""
        if suffix not in self.pages:
            self.pages[suffix] = self.api.create_page(f"{self.title} - {suffix}", self.pages[""])
        return self.pages[suffix]

    def files(self) -> dict[str, dict]:
        result = {}
        # one request per page; in parallel because the web pages wait for this
        with ThreadPoolExecutor(max_workers=len(self.pages)) as pool:
            listings = list(pool.map(self.api.attachments, self.pages.values()))
        for (suffix, page), listing in zip(self.pages.items(), listings):
            for name, info in listing.items():
                rel = _rel_of(suffix, name)
                if rel:
                    result[rel] = {**info, "page": page}
                else:
                    log.debug("Ignoring attachment %s on page %s", name, page)
        return result


def _sync(client: str, create: bool = False, keep: str | None = None) -> None:
    """Bring the local copy and Confluence in line. The caller holds the client's lock.

    Args:
        create: create the client page when it does not exist.
        keep: ``"local"`` or ``"confluence"`` to settle conflicts.

    Raises:
        ConflictError: after everything else has been synchronised.
    """
    folder = CLIENTS_DIR / client
    with _connect() as api:
        remote_client = _Client(api, client, create)
        remote = remote_client.files()
        for sub in (*CLIENT_FOLDERS, "metadata/inbound", REQUIREMENTS):
            (folder / sub).mkdir(parents=True, exist_ok=True)
        state = _load_state(folder)
        tracked = state["files"]
        # a page that is gone or was replaced: keep the local files and upload them again
        for rel in [r for r, b in tracked.items() if b["page"] != remote_client.pages.get(_page_of(r)[0])]:
            del tracked[rel]
        local = _local_files(folder)
        conflicts: list[str] = []
        downloaded = uploaded = removed = 0
        try:
            for rel in sorted({*local, *remote, *tracked}):
                base, there, path = tracked.get(rel), remote.get(rel), local.get(rel)
                data = path.read_bytes() if path else None
                sha = _sha(data) if data is not None else None
                mtime = path.stat().st_mtime if path else 0.0
                edited = sha != (base["sha"] if base else None)
                touched = bool(path and base and abs(mtime - base["mtime"]) > 1)
                moved = (there and (there["id"], there["version"])) != (base and (base["att"], base["version"]))

                content = None
                if moved and edited and there and path:
                    match = _COMMENT.search(there["comment"])
                    if match and match[1] == sha:
                        content = data
                    else:
                        content = api.download(there["page"], there["id"])
                    if content == data:  # the same change on both sides
                        tracked[rel] = _entry(there, sha, mtime)
                        continue
                if moved and edited and (there or path):
                    if keep is None:
                        conflicts.append(rel)
                        continue
                    take_remote = keep == "confluence"
                else:
                    take_remote = moved

                if take_remote:
                    if there:
                        content = content if content is not None else api.download(there["page"], there["id"])
                        _write(folder / rel, content, _remote_time(there, _sha(content)))
                        tracked[rel] = _entry(there, _sha(content), (folder / rel).stat().st_mtime)
                        downloaded += 1
                    else:
                        (folder / rel).unlink(missing_ok=True)
                        tracked.pop(rel, None)
                        removed += 1
                elif edited or touched or moved:
                    if path:
                        suffix, name = _page_of(rel)
                        page = remote_client.page(suffix)
                        attachment, version = api.upload(page, name, data, f"synth sha256={sha} mtime={mtime:.3f}")
                        tracked[rel] = {"page": page, "att": attachment, "version": version, "sha": sha, "mtime": mtime}
                        uploaded += 1
                    else:
                        if there:
                            api.delete_attachment(there["page"], there["id"])
                            removed += 1
                        tracked.pop(rel, None)
        finally:
            state["conflicts"] = conflicts
            state["checked"] = time.time()
            _save_state(folder, state)
        if downloaded or uploaded or removed:
            log.info("Confluence sync for '%s': %d downloaded, %d uploaded, %d removed", client, downloaded, uploaded, removed)
        if conflicts:
            raise ConflictError(client, conflicts)


def _entry(there: dict, sha: str, mtime: float) -> dict:
    return {"page": there["page"], "att": there["id"], "version": there["version"], "sha": sha, "mtime": mtime}


def _write(path: Path, content: bytes, mtime: float | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(content)
    os.replace(tmp, path)
    if mtime:
        os.utime(path, (mtime, mtime))


# --------------------------------------------------------------------------- public
@contextmanager
def session(client: str, *, wait: float = LOCK_WAIT_S) -> Iterator[Path]:
    """Use a client's files: fetch before, save after, under the client's lock.

    Changes are saved even when the block raises. A copy this session created is removed once saved.
    Without Confluence this only yields the folder.
    """
    folder = CLIENTS_DIR / client
    if not enabled():
        yield folder
        return
    _check_name(client)
    lock = _lock(client, wait)
    try:
        created = not folder.exists()
        try:
            _sync(client)
        except BaseException:
            if created:
                _remove_if_clean(folder)
            raise
        failed = True
        try:
            yield folder
            failed = False
        finally:
            try:
                _sync(client)
            except (SyncError, ConfluenceError) as exc:
                log.error("Not saved to Confluence; the local copy in %s is kept and saved next time. %s", folder, exc)
                if not failed:
                    raise
            else:
                if created:
                    _remove_if_clean(folder)
    finally:
        lock.release()


def sync_client(client: str, keep: str | None = None) -> Path:
    """``synth sync``: bring the local copy up to date and keep it.

    With ``keep="local"`` a client that only exists locally is uploaded; requirement workbooks that
    config.yaml references elsewhere on disk are first copied into the client's requirements folder.
    """
    if not enabled():
        _connect()  # raises with the reason
    _check_name(client)
    folder = CLIENTS_DIR / client
    lock = _lock(client, LOCK_WAIT_S)
    try:
        if folder.is_dir():
            adopt_workbooks(folder)
        _sync(client, create=keep == "local" and folder.is_dir(), keep=keep)
        _show_file_lists(client)
    finally:
        lock.release()
    return folder


def _show_file_lists(client: str) -> None:
    """Pages made by hand or by an earlier version have no file list yet."""
    with _connect() as api:
        page = client_names(api)[client]
        for page_id in (page, *api.child_pages(page).values()):
            api.show_attachments(page_id)


def adopt_workbooks(folder: Path) -> None:
    """Copy requirement workbooks referenced outside ``requirements/`` into it and repoint config.yaml."""
    config = folder / "config.yaml"
    if not config.is_file():
        return
    text = original = config.read_text(encoding="utf-8")
    for key in REQUIREMENT_KEYS:
        match = re.search(rf"^{key}:[ \t]*(.+?)[ \t]*$", text, re.MULTILINE)
        if not match:
            continue
        source = Path(match[1].strip("\"'"))
        if source.suffix.lower() != ".xlsx" or not source.is_file():
            continue
        target = folder / REQUIREMENTS / source.name
        if source.resolve() == target.resolve():
            continue
        if target.is_file() and target.read_bytes() != source.read_bytes():
            target = target.with_name(f"{key.split('_')[0]}_{source.name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        text = text[: match.start()] + f"{key}: {target.as_posix()}" + text[match.end():]
        log.info("Copied %s to %s", source, target)
    if text != original:
        config.write_text(text, encoding="utf-8")


def create_client(client: str, *, keep_copy: bool = False) -> Path:
    """Onboard a new client, in Confluence too when it is configured.

    Raises:
        FileExistsError: the client already exists locally or in Confluence.
    """
    global _listed
    folder = CLIENTS_DIR / client
    if not enabled():
        return onboard_client(client, CLIENTS_DIR)
    _check_name(client)
    lock = _lock(client, LOCK_WAIT_S)
    try:
        if folder.exists():
            raise FileExistsError(f"Client '{client}' already exists at {folder}")
        with _connect() as api:
            if f"{PREFIX}{client}".casefold() in {t.casefold() for t in api.client_pages()}:
                raise FileExistsError(f"Client '{client}' already exists in Confluence")
            remote = _Client(api, client, create=True)
            for suffix in PAGES:
                remote.page(suffix)
        onboard_client(client, CLIENTS_DIR)
        _sync(client)
        if not keep_copy:
            _remove_if_clean(folder)
        _listed = None
    finally:
        lock.release()
    return folder


def refresh(client: str, force: bool = False) -> bool:
    """Update the copy used for reading; False when the client does not exist.

    Checks Confluence at most every ``REFRESH_S`` seconds. While a run holds the client the current copy is used.
    """
    _check_name(client)
    folder = CLIENTS_DIR / client
    state = _load_state(folder)
    state_file = folder / STATE_FILE
    if state_file.is_file():
        os.utime(state_file)  # last use, for cleanup
        if not force and time.time() - state.get("checked", 0) < REFRESH_S:
            return True
    elif client not in list_clients(0 if force else REFRESH_S):
        return False
    try:
        lock = _lock(client, 0 if state_file.is_file() else 30)
    except BusyError:
        if state_file.is_file():
            return True
        raise
    try:
        _sync(client)
    except ConflictError as exc:
        log.warning("%s", exc)  # the local copy is shown; see problems()
    except SyncError:
        if client in list_clients(0):
            raise
        _remove_if_clean(folder)
        return False
    finally:
        lock.release()
    return True


def problems(client: str) -> list[str]:
    """Files waiting for a conflict to be settled."""
    return _load_state(CLIENTS_DIR / client)["conflicts"]


def purge_idle(ttl_s: float) -> None:
    """Remove copies not used for ``ttl_s`` seconds whose content is all in Confluence."""
    if not CLIENTS_DIR.is_dir():
        return
    for folder in CLIENTS_DIR.iterdir():
        state_file = folder / STATE_FILE
        if not state_file.is_file() or time.time() - state_file.stat().st_mtime < ttl_s:
            continue
        try:
            lock = _lock(folder.name, 0)
        except BusyError:
            continue
        try:
            _remove_if_clean(folder)
        finally:
            lock.release()
