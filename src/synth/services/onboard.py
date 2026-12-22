"""Onboarding: create the folder structure and config.yaml for a new client."""
from __future__ import annotations

import logging
from pathlib import Path

import yaml

DOMAINS = ("healthcare",)
CLIENT_FOLDERS = ("metadata", "master_data", "master_rules", "context", "output", "testcase")

log = logging.getLogger("synth.onboard")


def onboard_client(client: str, domain: str, clients_dir: Path) -> Path:
    """Create the folder structure and config.yaml for a new client.

    Raises:
        ValueError: domain is not supported.
        FileExistsError: client folder already exists.

    Returns:
        Path of the new client folder.
    """
    if domain.lower() not in DOMAINS:
        raise ValueError(f"Invalid domain '{domain}'. Must be one of: {', '.join(DOMAINS)}")

    client_dir = clients_dir / client
    if client_dir.exists():
        raise FileExistsError(f"Client '{client}' already exists at {client_dir}")

    for folder in CLIENT_FOLDERS:
        (client_dir / folder).mkdir(parents=True)
        log.debug("Created %s", client_dir / folder)

    _write_config(client, domain, client_dir)
    return client_dir


def _write_config(client: str, domain: str, client_dir: Path) -> None:
    """Write config.yaml with placeholder values the user must fill in before running other commands."""
    content = {
        "client": client,
        "domain": domain,
        "ib_requirement": "add inbound excel requirement path",
        "ob_requirement": "add outbound excel requirement path",
        "main_requirement": "add main requirement path",
        "product_details_sheet": "add product details sheet name from main_requirement",
        "status_map_sheet": "add status map sheet name from main_requirement",
        "sp_pharmcodes": ["sp_1", "sp_2"],
    }
    config_path = client_dir / "config.yaml"
    config_path.write_text(yaml.safe_dump(content, sort_keys=False), encoding="utf-8")
    log.debug("Created %s", config_path)
