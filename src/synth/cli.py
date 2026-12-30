"""Typer CLI entry point: onboard, discover, metadata, generate, testcase and sync commands."""
from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import typer
from rich.console import Console

from synth.services import store
from synth.services.confluence import ConfluenceError
from synth.services.context import ensure_master_files
from synth.services.discover import DiscoverError, run_discover
from synth.services.generate import (
    NEXT_PHASE_TESTCASES,
    TESTCASE_MODES,
    GenerateError,
    run_generate,
)
from synth.services.journey import JourneyError, run_journey
from synth.services.metadata import MetadataError, run_metadata
from synth.services.testcase import TestcaseError, run_testcase
from synth.utils.logging_setup import setup_logging

app = typer.Typer(help="Synth - Synthetic Data Generator", no_args_is_help=True)
console = Console()

CLIENTS_DIR = Path("clients")


def _todo(command: str) -> None:
    """Print a 'not implemented yet' notice for a placeholder command.

    Args:
        command: Name of the command to mention in the message.
    """
    console.print(f"[yellow]'{command}' is not implemented yet.[/yellow]")


@contextmanager
def _synced(log: logging.Logger, client: str) -> Iterator[None]:
    """Fetch the client's files from Confluence before the command and save them after it."""
    try:
        with store.session(client):
            yield
    except (store.SyncError, ConfluenceError) as exc:
        log.error("%s", exc)
        raise typer.Exit(code=1)


@app.command()
def onboard(
    client: str = typer.Option(..., "--client", "-c", help="Client name"),
) -> None:
    """Create clients/<client>/ for a new client: the sub-folders (metadata, master_data, master_rules,
    context, output, testcase), a config.yaml template to fill in, and header-only master_data files
    (prescriber, accounts, dxcode, payer, patient_journey, product). Fails if the client folder exists.
    """
    log_path = setup_logging("onboard", client)
    log = logging.getLogger("synth.onboard")

    try:
        client_dir = store.create_client(client)
    except (FileExistsError, store.SyncError, ConfluenceError) as exc:
        log.error("%s", exc)
        raise typer.Exit(code=1)
    except Exception:
        log.exception("onboard failed unexpectedly. Log: %s", log_path)
        raise typer.Exit(code=1)

    log.info("Client '%s' onboarded at %s", client, client_dir)
    log.info(
        "Next: replace the placeholder values in %s, then run 'discover -c %s' (products and patient journeys) "
        "and 'metadata -c %s'.",
        client_dir / "config.yaml", client, client,
    )
    log.info("Onboard finished. Log: %s", log_path)

@app.command()
def discover(
    client: str = typer.Option(..., "--client", "-c", help="Client name"),
    product: bool = typer.Option(False, "--product", "-p", help="Generate product.txt rows (skipped if it already has rows)"),
    product_force: bool = typer.Option(False, "--product-force", "-pf", help="Regenerate product.txt rows even if it already has rows"),
    status: bool = typer.Option(False, "--status", "-st", help="Generate patient_journey.txt (skipped if it already has rows)"),
    status_force: bool = typer.Option(False, "--status-force", "-stf", help="Regenerate patient_journey.txt even if it already has rows"),
    code: bool = typer.Option(False, "--code", "-cd", help="With -st/-stf: write statuscode/substatuscode from the status map sheet instead of status/substatus names"),
) -> None:
    """Discover product and patient journey data with the LLM. With no step flag both run:
    product.txt and patient_journey.txt (each skipped if it already has rows). With a step flag only
    the flagged steps run: -p/-pf generates product.txt, -st/-stf generates patient_journey.txt
    (names by default, codes with -cd/--code). The 'f' variants overwrite existing output.
    Any missing master_data file is first created with its header line only.
    """
    log_path = setup_logging("discover", client)
    log = logging.getLogger("synth.discover")

    run_all = not (product or product_force or status or status_force)
    do_product = run_all or product or product_force
    do_status = run_all or status or status_force
    log.info(
        "discover start: client=%s steps=%s force=%s use_codes=%s",
        client,
        "+".join(s for s, on in (("product", do_product), ("journey", do_status)) if on),
        "+".join(s for s, on in (("product", product_force), ("journey", status_force)) if on) or "none",
        code,
    )
    if code and not do_status:
        log.warning("-cd/--code only applies to the journey step (-st/-stf); ignored")

    with _synced(log, client):
        master_dir = CLIENTS_DIR / client / "master_data"
        if not master_dir.is_dir():
            log.error("Client master_data folder not found: %s. Run 'onboard -c %s' first.", master_dir, client)
            raise typer.Exit(code=1)

        try:
            created = ensure_master_files(master_dir)
        except Exception:
            log.exception("discover failed unexpectedly. Log: %s", log_path)
            raise typer.Exit(code=1)

        if created:
            log.warning(
                "Master files were missing and have been re-created with headers only: %s. "
                "Fill in the details if client specific values are needed.",
                ", ".join(created),
            )

        if do_product:
            try:
                added = run_discover(client, CLIENTS_DIR / client, force=product_force)
            except DiscoverError as exc:
                log.error("Could not add product data to product.txt: %s", exc)
                raise typer.Exit(code=1)
            except Exception:
                log.exception("product discovery failed unexpectedly. Log: %s", log_path)
                raise typer.Exit(code=1)
            if added:
                log.info("product.txt: %d new row(s) added", added)
            else:
                log.info("product.txt: no rows added (already populated or nothing new; use -pf to re-extract)")

        if do_status:
            try:
                written = run_journey(client, CLIENTS_DIR / client, force=status_force, use_codes=code)
            except JourneyError as exc:
                log.error("Could not populate patient_journey.txt: %s", exc)
                raise typer.Exit(code=1)
            except Exception:
                log.exception("patient journey generation failed unexpectedly. Log: %s", log_path)
                raise typer.Exit(code=1)
            if written:
                log.info("patient_journey.txt: %d row(s) written", written)
            else:
                log.info("patient_journey.txt: unchanged (already populated; use -stf to regenerate)")

        log.info("discover finished. Log: %s", log_path)

@app.command()
def metadata(
    client: str = typer.Option(..., "--client", "-c", help="Client name"),
    product: str = typer.Option(None, "--product", "-p", help="Product name (default: all products under 'ib' in config.yaml)"),
    filetype: str = typer.Option(None, "--filetype", "-ft", help="File type, e.g. sp_status (default: all)"),
    pharmcode: str = typer.Option(None, "--pharmcode", "-ph", help="Pharmacy code, e.g. WSP (default: all)"),
    inbound: bool = typer.Option(False, "--inbound", "-i", help="Read inbound requirements (default)"),
    outbound: bool = typer.Option(False, "--outbound", "-o", help="Read outbound requirements (not implemented yet)"),
    force: bool = typer.Option(False, "--force", "-f", help="Regenerate metadata files that already exist (with --map: remap every field)"),
    map_only: bool = typer.Option(False, "--map", "-m", help="Run only stage 2 (field -> master field mapping) on existing metadata files; only fields with blank mapping columns unless --force"),
) -> None:
    """Read the requirement Excel sheets selected from config.yaml and write field metadata as a pipe-delimited
    text file (clients/<client>/metadata/inbound/<pharmcode>_<filetype>_<product>.txt) using the LLM (stage 1),
    then map each sp_status field to a master field into the file's category|master_field|instance|confidence|
    mapping_note columns (stage 2, batches of 10). Existing files are skipped unless --force; --map reruns
    stage 2 only.
    """
    log_path = setup_logging("metadata", client)
    log = logging.getLogger("synth.metadata")

    if inbound and outbound:
        log.error("Use either -i (inbound) or -o (outbound), not both.")
        raise typer.Exit(code=1)
    if outbound:
        log.error("Outbound metadata (-o) is not implemented yet. Use -i for inbound.")
        raise typer.Exit(code=1)

    with _synced(log, client):
        client_dir = CLIENTS_DIR / client
        if not client_dir.is_dir():
            log.error("Client folder not found: %s. Run 'onboard' first.", client_dir)
            raise typer.Exit(code=1)

        try:
            summary = run_metadata(client, client_dir, product, filetype, pharmcode, force=force, map_only=map_only)
        except MetadataError as exc:
            log.error("metadata stopped: %s", exc)
            raise typer.Exit(code=1)
        except Exception:
            log.exception("metadata failed unexpectedly. Log: %s", log_path)
            raise typer.Exit(code=1)

        for label, name, master in summary.review:
            log.warning("REVIEW %s: %s -> %s", label, name, master)
        if summary.failed:
            for label, reason in summary.failed:
                log.error("FAILED %s: %s", label, reason)
            log.error("metadata finished with %d failure(s). Log: %s", len(summary.failed), log_path)
            raise typer.Exit(code=1)
        log.info(
            "metadata finished. generated=%d skipped=%d review=%d. Log: %s",
            len(summary.generated), len(summary.skipped), len(summary.review), log_path,
        )

@app.command()
def generate(
    client: str = typer.Option(..., "--client", "-c", help="Client name"),
    pharmcode: str = typer.Option(None, "--pharmcode", "-ph", help="Pharmacy code, e.g. WSP (default: all)"),
    filetype: str = typer.Option(None, "--filetype", "-ft", help="File type: sp_status, control_totals or inventory (default: all under 'ib')"),
    product: str = typer.Option(None, "--product", "-p", help="Product key under 'ib' in config.yaml (default: all)"),
    inbound: bool = typer.Option(False, "--inbound", "-i", help="Generate inbound files (default)"),
    outbound: bool = typer.Option(False, "--outbound", "-o", help="Generate outbound files (not implemented yet)"),
    testcase: str = typer.Option(None, "--testcase", "-tc", help="Invalid data for ingestion tests: validation or schema (process, custom: next phase)"),
) -> None:
    """Generate inbound sp_status, control_totals and inventory files. Without -tc the data is valid:
    clients/<client>/output/<pharmcode>_<filetype>_<product>_<yyyymmddhhmmss>.txt. sp_status has one row per journey
    step (the context file is created if it is missing); control_totals has one row per product NDC with made-up
    totals for the previous month; inventory has one row per pharmacy location and product NDC with made-up
    quantities for the previous day.

    -tc validation writes one row per test case; -tc schema writes five files with one layout violation each.
    Both need the validation test case file from the 'testcase' command.
    """
    log_path = setup_logging("generate", client)
    log = logging.getLogger("synth.generate")

    mode = testcase.strip().casefold() if testcase is not None else None
    error = None
    if inbound and outbound:
        error = "Use either -i (inbound) or -o (outbound), not both."
    elif outbound and mode is not None:
        error = "-tc is only for inbound files; do not use it with -o."
    elif outbound:
        error = "Outbound generate (-o) is not implemented yet. Use -i for inbound."
    elif mode in NEXT_PHASE_TESTCASES:
        error = f"-tc {mode} is not implemented yet (planned for the next phase)."
    elif mode is not None and mode not in TESTCASE_MODES:
        error = f"Unknown -tc value '{testcase}'; use one of: {', '.join((*TESTCASE_MODES, *NEXT_PHASE_TESTCASES))}."
    if error:
        log.error("%s", error)
        raise typer.Exit(code=1)

    with _synced(log, client):
        client_dir = CLIENTS_DIR / client
        if not client_dir.is_dir():
            log.error("Client folder not found: %s. Run 'onboard' first.", client_dir)
            raise typer.Exit(code=1)

        try:
            written = run_generate(client, client_dir, product, filetype, pharmcode, testcase=mode)
        except GenerateError as exc:
            log.error("generate stopped: %s", exc)
            raise typer.Exit(code=1)
        except Exception:
            log.exception("generate failed unexpectedly. Log: %s", log_path)
            raise typer.Exit(code=1)
        log.info("generate finished: wrote %d file(s): %s. Log: %s", len(written), ", ".join(str(p) for p in written), log_path)

@app.command()
def testcase(
    client: str = typer.Option(..., "--client", "-c", help="Client name"),
    pharmcode: str = typer.Option(None, "--pharmcode", "-ph", help="Pharmacy code, e.g. WSP (default: all)"),
    filetype: str = typer.Option(..., "--filetype", "-ft", help="File type, e.g. sp_status"),
    product: str = typer.Option(..., "--product", "-p", help="Product key under 'ib' in config.yaml"),
    force: bool = typer.Option(False, "--force", "-f", help="Regenerate test case files that already exist"),
) -> None:
    """Generate validation test cases from the inbound metadata (mostly programmatic; the LLM only reads free-text rule notes) and write them to
    clients/<client>/testcase/<pharmcode>_<filetype>_<product>_validation.txt. Run after 'metadata'.
    """
    log_path = setup_logging("testcase", client)
    log = logging.getLogger("synth.testcase")

    with _synced(log, client):
        client_dir = CLIENTS_DIR / client
        if not client_dir.is_dir():
            log.error("Client folder not found: %s. Run 'onboard' first.", client_dir)
            raise typer.Exit(code=1)

        try:
            written = run_testcase(client, client_dir, product, filetype, pharmcode, force=force)
        except TestcaseError as exc:
            log.error("testcase stopped: %s", exc)
            raise typer.Exit(code=1)
        except Exception:
            log.exception("testcase failed unexpectedly. Log: %s", log_path)
            raise typer.Exit(code=1)
        log.info("testcase finished: wrote %d file(s): %s. Log: %s", len(written), ", ".join(str(p) for p in written), log_path)


@app.command()
def sync(
    client: str = typer.Option(..., "--client", "-c", help="Client name"),
    keep_local: bool = typer.Option(False, "--keep-local", help="Settle conflicts with the local files; also uploads a client that is only local"),
    keep_confluence: bool = typer.Option(False, "--keep-confluence", help="Settle conflicts with the files in Confluence"),
) -> None:
    """Fetch the client's files from Confluence, save local changes, and keep the local copy.
    Run it again after editing a file to save it.
    """
    log_path = setup_logging("sync", client)
    log = logging.getLogger("synth.sync")

    if keep_local and keep_confluence:
        log.error("Use either --keep-local or --keep-confluence, not both.")
        raise typer.Exit(code=1)
    try:
        folder = store.sync_client(client, "local" if keep_local else "confluence" if keep_confluence else None)
    except (store.SyncError, ConfluenceError) as exc:
        log.error("%s", exc)
        raise typer.Exit(code=1)
    except Exception:
        log.exception("sync failed unexpectedly. Log: %s", log_path)
        raise typer.Exit(code=1)
    log.info("sync finished: %s is up to date. Log: %s", folder, log_path)


if __name__ == "__main__":
    app()
