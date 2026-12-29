"""Creation of missing client master_data files from the root master_data headers.

Used by ``onboard`` (creates all of them) and ``discover`` (re-creates any that went missing).
"""
from __future__ import annotations

import logging
from pathlib import Path

ROOT_MASTER_DIR = Path("master_files") / "master_data"
MASTER_FILES = ("prescriber.txt", "accounts.txt", "dxcode.txt", "payer.txt", "patient_journey.txt", "product.txt")

log = logging.getLogger("synth.context")


def ensure_master_files(master_dir: Path) -> list[str]:
    """Create any missing master file in master_dir with the header line from the root master file.

    A problem with one file is logged as an error and skipped so the remaining files are still processed.
    Per-file messages are DEBUG (log file only); the caller decides how to tell the user what was created.

    Args:
        master_dir: ``clients/<client>/master_data`` folder (must exist).

    Returns:
        Names of the files that were created.
    """
    created = []
    for name in MASTER_FILES:
        target = master_dir / name
        if target.exists():
            log.debug("Master file present: %s", target)
            continue

        log.debug("Master file missing, creating it from root headers: %s", target)
        source = ROOT_MASTER_DIR / name
        try:
            header = source.read_text(encoding="utf-8").splitlines()[0].strip()
            if not header:
                raise ValueError("header line is empty")
            target.write_text(header + "\n", encoding="utf-8")
        except (OSError, IndexError, ValueError) as exc:
            log.error("Cannot create %s from headers of %s: %s", target, source, exc)
            continue
        log.debug("Header for %s taken from %s: %r", name, source, header)
        log.debug("Created %s with header only (%d column(s))", target, header.count("|") + 1)
        created.append(name)
    return created
