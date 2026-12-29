"""Onboarding: create the folder structure and config.yaml for a new client."""
from __future__ import annotations

import logging
from pathlib import Path

from synth.services.context import MASTER_FILES, ensure_master_files

CLIENT_FOLDERS = ("metadata", "master_data", "master_rules", "context", "output", "testcase")

log = logging.getLogger("synth.onboard")


def onboard_client(client: str, clients_dir: Path) -> Path:
    """Create the folder structure, config.yaml and header-only master_data files for a new client.

    Creates the sub-folders in ``CLIENT_FOLDERS``, writes ``config.yaml`` from ``CONFIG_TEMPLATE`` and
    creates each file in ``MASTER_FILES`` in ``master_data`` with only its header line (copied from the
    root ``master_files/master_data``). A master file that cannot be created is logged as an error and the
    rest are still created; ``discover`` re-creates any that are missing.

    Raises:
        FileExistsError: client folder already exists.

    Returns:
        Path of the new client folder.
    """
    client_dir = clients_dir / client
    if client_dir.exists():
        raise FileExistsError(f"Client '{client}' already exists at {client_dir}")

    for folder in CLIENT_FOLDERS:
        (client_dir / folder).mkdir(parents=True)
        log.debug("Created %s", client_dir / folder)

    _write_config(client, client_dir)
    log.info("Created folders (%s) and config.yaml in %s", ", ".join(CLIENT_FOLDERS), client_dir)

    created = ensure_master_files(client_dir / "master_data")
    log.info("Created %d header-only master file(s) in %s: %s", len(created), client_dir / "master_data", ", ".join(created))
    if len(created) < len(MASTER_FILES):
        log.warning(
            "Only %d of %d master files were created (see errors above); 'discover' will try again.",
            len(created), len(MASTER_FILES),
        )
    return client_dir


CONFIG_TEMPLATE = """\
client: {client}
ib_requirement: inbound excel requirement path, only if working on any inbound file.
ob_requirement: outbound excel requirement path, only if working on any outbound file.
main_requirement: main excel requriement path, required to fetch product details and status map sheet.
product_details_sheet: add product details sheet name from main_requirement, required if requirement contains product related field.
status_map_sheet: add status map sheet name from main_requirement, required if working on any status dependent file.
# TODO: replace the placeholders below with the actual pharmcodes for this client.
sp_pharmcodes: [<pharmcode1>, <pharmcode2>, ...]

# repeat everything for multiple products, filetypes and pharmcodes.
ib:
  <product>:
    <filetype>:
      <pharmcode>: <sheet name>


# repeat everything for multiple products, filetypes.
ob:
  <product>:
    <filetype>:
      - <sheet name>
"""


def _write_config(client: str, client_dir: Path) -> None:
    """Write config.yaml from CONFIG_TEMPLATE; the user fills in the placeholder values before running other commands."""
    config_path = client_dir / "config.yaml"
    config_path.write_text(CONFIG_TEMPLATE.format(client=client), encoding="utf-8")
    log.debug("Created %s", config_path)
