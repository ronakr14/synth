"""File logging for Synth. Every run writes one file under ./logs (current working directory).

Called once at the start of each CLI command (see ``synth.cli``). All modules log through
child loggers of ``synth``: DEBUG and above go to ``logs/<command>_<client>_<timestamp>.log``
(full prompts and responses included); INFO and above are also shown on the console
(stderr) via Rich.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path

from rich.console import Console
from rich.logging import RichHandler

LOG_DIR = Path("logs")
_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"


def setup_logging(command: str, client: str, log_dir: Path = LOG_DIR) -> Path:
    """Attach a per-run file handler to the 'synth' logger and return the log path.

    Any handlers from a previous call are removed first, and a Rich console
    handler (INFO+, stderr) is added alongside the file handler.

    Args:
        command: CLI command name, used in the log file name.
        client: Client name, used in the log file name.
        log_dir: Directory for log files (created if missing).

    Returns:
        Path of the new log file, ``<log_dir>/<command>_<client>_<YYYYmmdd_HHMMSS>.log``,
        or the ``SYNTH_LOG_FILE`` environment variable if set (the web server sets it per run).
    """
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = Path(os.environ.get("SYNTH_LOG_FILE") or log_dir / f"{command}_{client}_{stamp}.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("synth")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in list(logger.handlers):  # avoid duplicate handlers on repeated calls
        logger.removeHandler(handler)
        handler.close()

    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter(_FORMAT))
    logger.addHandler(handler)

    # Console gets INFO+ (stderr, so stdout stays clean); DEBUG detail such as full prompts is file-only.
    console_handler = RichHandler(
        console=Console(stderr=True), level=logging.INFO, show_path=False, markup=False, log_time_format="%H:%M:%S"
    )
    logger.addHandler(console_handler)

    logger.info("Log started: command=%s client=%s file=%s", command, client, log_path)
    return log_path
