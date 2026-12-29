"""Small Confluence Cloud client for the pages and attachments Synth owns.

Every write goes through ``_require_managed``: only pages found by listing the root folder
(``CONFLUENCE_ROOT_PAGE_ID``) and its ``synth-*`` client pages can be changed.
"""
from __future__ import annotations

import logging
import os
import re
import ssl
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values, find_dotenv

log = logging.getLogger("synth.confluence")

PREFIX = "synth-"
GATEWAY = "https://api.atlassian.com/ex/confluence"
RETRY_STATUS = (429, 502, 503, 504)
MAX_ATTEMPTS = 3
# Confluence's built-in list of a page's attachments, so that the page does not look empty
FILE_LIST = '<ac:structured-macro ac:name="attachments" ac:schema-version="1" />'
_BLANK = re.compile(r"<p\b[^>]*>|</p>|<br\s*/?>|&nbsp;|\s")


class ConfluenceError(RuntimeError):
    """Raised when Confluence cannot be reached, refuses a request, or a write is not allowed."""


@dataclass(frozen=True)
class Settings:
    base_url: str
    email: str
    token: str
    cloud_id: str
    root_id: str
    space_key: str


def load_settings() -> Settings | None:
    """Settings from the environment and ``.env``; None when ``CONFLUENCE_ROOT_PAGE_ID`` is not set (local mode).

    Environment variables win over ``.env``, even when empty.

    Raises:
        ConfluenceError: the root is set but other required settings are missing.
    """
    path = find_dotenv(usecwd=True)
    values = {**(dotenv_values(path) if path else {}), **os.environ}

    def get(key: str) -> str:
        return (values.get(f"CONFLUENCE_{key}") or "").strip()

    if not get("ROOT_PAGE_ID"):
        return None
    missing = [f"CONFLUENCE_{k}" for k in ("EMAIL", "API_TOKEN") if not get(k)]
    if not get("BASE_URL") and not get("CLOUD_ID"):
        missing.append("CONFLUENCE_BASE_URL")
    if missing:
        raise ConfluenceError(f"Missing Confluence settings in .env / environment: {', '.join(missing)}")
    return Settings(
        base_url=get("BASE_URL").rstrip("/").removesuffix("/wiki"),
        email=get("EMAIL"),
        token=get("API_TOKEN"),
        cloud_id=get("CLOUD_ID"),
        root_id=get("ROOT_PAGE_ID"),
        space_key=get("SPACE_KEY") or "PROM",
    )


class Confluence:
    """One connection. Use as a context manager."""

    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None) -> None:
        self.settings = settings
        # The system certificate store, so that a company's HTTPS inspection certificate is trusted.
        # httpx drops the Authorization header when a download redirects to another host.
        self._http = httpx.Client(
            auth=(settings.email, settings.token), timeout=120, follow_redirects=True, transport=transport,
            verify=ssl.create_default_context(),
        )
        self._api = ""
        self._space_id = ""
        self._clients: dict[str, str] = {}  # client page id -> title
        self._managed: set[str] = set()  # page ids that may be written
        self._attachments: set[tuple[str, str]] = set()  # (page id, attachment id) seen on managed pages

    def __enter__(self) -> "Confluence":
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()

    # ----------------------------------------------------------------------- requests
    def _base(self) -> str:
        if not self._api:
            cloud = self.settings.cloud_id
            if not cloud:
                # scoped tokens only work through the gateway, which needs the site's cloud id
                url = f"{self.settings.base_url}/_edge/tenant_info"
                try:
                    cloud = self._http.get(url, auth=None).raise_for_status().json()["cloudId"]
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    raise ConfluenceError(f"Cannot read the cloud id from {url}; set CONFLUENCE_CLOUD_ID ({exc})") from exc
            self._api = f"{GATEWAY}/{cloud}/wiki"
        return self._api

    def _request(self, method: str, path: str, ok: tuple[int, ...] = (200,), **kwargs: Any) -> httpx.Response:
        url = self._base() + path
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = self._http.request(method, url, **kwargs)
            except httpx.HTTPError as exc:
                if method == "GET" and attempt < MAX_ATTEMPTS:
                    time.sleep(attempt)
                    continue
                raise ConfluenceError(f"Confluence request failed: {method} {path}: {exc}") from exc
            if response.status_code in ok:
                return response
            if response.status_code in RETRY_STATUS and method != "POST" and attempt < MAX_ATTEMPTS:
                retry = response.headers.get("Retry-After", "")
                time.sleep(min(int(retry), 60) if retry.isdigit() else attempt * 2)
                continue
            raise ConfluenceError(
                f"Confluence refused {method} {path.split('?')[0]}: HTTP {response.status_code} {response.text[:300]}"
            )
        raise ConfluenceError(f"Confluence request failed: {method} {path}")  # pragma: no cover

    def _paged(self, path: str) -> Iterator[dict]:
        while path:
            body = self._request("GET", path).json()
            yield from body.get("results", [])
            following = body.get("_links", {}).get("next", "")
            if following:
                parts = urlsplit(following)
                path = f"{parts.path[parts.path.find('/api/'):]}?{parts.query}"
            else:
                path = ""

    # ----------------------------------------------------------------------- pages
    def client_pages(self) -> dict[str, str]:
        """``{title: page id}`` of the ``synth-*`` pages directly inside the root folder."""
        result = {}
        for item in self._paged(f"/api/v2/folders/{self.settings.root_id}/direct-children?limit=250"):
            if item.get("type") == "page" and item.get("status", "current") == "current" and item["title"].startswith(PREFIX):
                result[item["title"]] = item["id"]
                self._clients[item["id"]] = item["title"]
                self._managed.add(item["id"])
        return result

    def child_pages(self, client_page: str) -> dict[str, str]:
        """``{title: page id}`` of the pages directly under a client page that Synth may use."""
        title = self._clients[client_page]
        result = {}
        for item in self._paged(f"/api/v2/pages/{client_page}/direct-children?limit=250"):
            if (item.get("type") == "page" and item.get("status", "current") == "current"
                    and item["title"].startswith(f"{title} - ")):
                result[item["title"]] = item["id"]
                self._managed.add(item["id"])
        return result

    def create_page(self, title: str, parent: str | None = None) -> str:
        """Create a client page in the root folder (``parent=None``) or a page under a client page."""
        if parent is None:
            allowed = title.startswith(PREFIX)
        else:
            allowed = parent in self._clients and title.startswith(f"{self._clients[parent]} - ")
        if not allowed:
            raise ConfluenceError(f"Refusing to create page '{title}' outside the Synth folder")
        if not self._space_id:
            spaces = self._request("GET", f"/api/v2/spaces?keys={self.settings.space_key}").json()["results"]
            if not spaces:
                raise ConfluenceError(f"Confluence space '{self.settings.space_key}' not found")
            self._space_id = spaces[0]["id"]
        try:
            page = self._request("POST", "/api/v2/pages", json={
                "spaceId": self._space_id, "status": "current", "title": title,
                "parentId": parent or self.settings.root_id,
                "body": {"representation": "storage", "value": FILE_LIST},
            }).json()
        except ConfluenceError as exc:
            raise ConfluenceError(
                f"Cannot create page '{title}'. A page with this title may already exist elsewhere in "
                f"{self.settings.space_key}. {exc}"
            ) from exc
        if parent is None:
            self._clients[page["id"]] = title
        self._managed.add(page["id"])
        log.info("Created Confluence page '%s'", title)
        return page["id"]

    def show_attachments(self, page_id: str) -> None:
        """Put the file list on a page whose body is empty; a page with any content is left alone."""
        self._require_managed(page_id)
        page = self._request("GET", f"/api/v2/pages/{page_id}?body-format=storage").json()
        if _BLANK.sub("", page["body"]["storage"]["value"]):
            return
        self._request("PUT", f"/api/v2/pages/{page_id}", json={
            "id": page_id, "status": "current", "title": page["title"],
            "body": {"representation": "storage", "value": FILE_LIST},
            "version": {"number": page["version"]["number"] + 1},
        })
        log.info("Added the file list to Confluence page '%s'", page["title"])

    def _require_managed(self, page_id: str) -> None:
        if page_id not in self._managed:
            raise ConfluenceError(f"Refusing to change page {page_id}: it is not a Synth page in the root folder")

    # ----------------------------------------------------------------------- attachments
    def attachments(self, page_id: str) -> dict[str, dict]:
        """``{file name: {id, version, comment, created}}`` of a page."""
        result = {}
        for item in self._paged(f"/api/v2/pages/{page_id}/attachments?limit=250"):
            version = item.get("version") or {}
            result[item["title"]] = {
                "id": item["id"],
                "version": version.get("number", 1),
                "created": version.get("createdAt", ""),
                "comment": item.get("comment") or "",
            }
            if page_id in self._managed:
                self._attachments.add((page_id, item["id"]))
        return result

    def download(self, page_id: str, attachment_id: str) -> bytes:
        return self._request("GET", f"/rest/api/content/{page_id}/child/attachment/{attachment_id}/download").content

    def upload(self, page_id: str, name: str, source: Path | bytes, comment: str) -> tuple[str, int]:
        """Create or update an attachment; returns ``(attachment id, version)``."""
        self._require_managed(page_id)
        content = source if isinstance(source, bytes) else source.read_bytes()
        response = self._request(
            "PUT", f"/rest/api/content/{page_id}/child/attachment",
            headers={"X-Atlassian-Token": "nocheck"},
            files={"file": (name, content, "application/octet-stream")},
            data={"comment": comment, "minorEdit": "true"},
        ).json()
        item = response["results"][0]
        self._attachments.add((page_id, item["id"]))
        return item["id"], item["version"]["number"]

    def delete_attachment(self, page_id: str, attachment_id: str) -> None:
        self._require_managed(page_id)
        if (page_id, attachment_id) not in self._attachments:
            raise ConfluenceError(f"Refusing to delete attachment {attachment_id}: it is not on page {page_id}")
        self._request("DELETE", f"/api/v2/attachments/{attachment_id}", ok=(204,))
