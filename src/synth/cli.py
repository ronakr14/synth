"""Typer CLI entry point: onboard, context, metadata, map and generate commands."""
from __future__ import annotations

import logging
from pathlib import Path

import typer
from rich.console import Console

from synth.services.context import ensure_master_files
from synth.services.context_files import ContextError, run_context_files
from synth.services.discover import DiscoverError, run_discover
from synth.services.generate import GenerateError, run_generate
from synth.services.journey import JourneyError, run_journey
from synth.services.mapping import MappingError, run_mapping
from synth.services.metadata import MetadataError, run_metadata
from synth.services.onboard import DOMAINS, onboard_client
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


@app.command()
def onboard(
    client: str = typer.Option(..., "--client", "-c", help="Client name"),
    domain: str = typer.Option(..., "--domain", "-d", help=f"{', '.join(DOMAINS)}"),
) -> None:
    """Generate folder/file structure for the client."""
    log_path = setup_logging("onboard", client)
    log = logging.getLogger("synth.onboard")

    try:
        client_dir = onboard_client(client, domain, CLIENTS_DIR)
    except (ValueError, FileExistsError) as exc:
        log.error("%s", exc)
        raise typer.Exit(code=1)
    except Exception:
        log.exception("onboard failed unexpectedly. Log: %s", log_path)
        raise typer.Exit(code=1)

    log.info("Client '%s' (domain '%s') onboarded at %s", client, domain, client_dir)
    log.info("Next: fill in %s and the other required files, then run 'context'.", client_dir / "config.yaml")
    log.info("Onboard finished. Log: %s", log_path)

@app.command()
def context(
    client: str = typer.Option(..., "--client", "-c", help="Client name"),
    force: bool = typer.Option(False, "--force", "-f", help="Re-run LLM generation for product.txt and patient_journey.txt even if they already have rows"),
) -> None:
    """Create missing master_data files (headers only), add product rows extracted from the
    product details sheet to product.txt, then generate patient journeys from the status map
    sheet into patient_journey.txt. Each LLM step is skipped when its file already has rows,
    unless --force.
    """
    log_path = setup_logging("context", client)
    log = logging.getLogger("synth.context")

    master_dir = CLIENTS_DIR / client / "master_data"
    if not master_dir.is_dir():
        log.error("Client master_data folder not found: %s. Run 'onboard -c %s -d <domain>' first.", master_dir, client)
        raise typer.Exit(code=1)

    try:
        created = ensure_master_files(master_dir)
    except Exception:
        log.exception("context failed unexpectedly. Log: %s", log_path)
        raise typer.Exit(code=1)

    if created:
        log.warning(
            "Created blank files with headers only: %s. Fill in the details if client specific values are needed.",
            ", ".join(created),
        )

    try:
        added = run_discover(client, CLIENTS_DIR / client, force=force)
    except DiscoverError as exc:
        log.error("Could not add product data to product.txt: %s", exc)
        raise typer.Exit(code=1)
    except Exception:
        log.exception("product discovery failed unexpectedly. Log: %s", log_path)
        raise typer.Exit(code=1)
    if added:
        log.info("product.txt: %d new row(s) added", added)
    else:
        log.info("product.txt: no rows added (already populated or nothing new; use --force to re-extract)")

    try:
        written = run_journey(client, CLIENTS_DIR / client, force=force)
    except JourneyError as exc:
        log.error("Could not populate patient_journey.txt: %s", exc)
        raise typer.Exit(code=1)
    except Exception:
        log.exception("patient journey generation failed unexpectedly. Log: %s", log_path)
        raise typer.Exit(code=1)
    if written:
        log.info("patient_journey.txt: %d row(s) written", written)
    else:
        log.info("patient_journey.txt: unchanged (already populated; use --force to regenerate)")

    try:
        files = run_context_files(client, CLIENTS_DIR / client, force=force)
    except ContextError as exc:
        log.error("Could not create context files: %s", exc)
        raise typer.Exit(code=1)
    except Exception:
        log.exception("context file generation failed unexpectedly. Log: %s", log_path)
        raise typer.Exit(code=1)
    if files:
        log.info("context files: %d written (%s)", len(files), ", ".join(p.name for p in files))
    else:
        log.info("context files: none written (all exist; use --force to regenerate)")
    log.info("context finished. Log: %s", log_path)

@app.command()
def metadata(
    client: str = typer.Option(..., "--client", "-c", help="Client name"),
    product: str = typer.Option(None, "--product", "-p", help="Product name (default: all products under 'ib' in config.yaml)"),
    filetype: str = typer.Option(None, "--filetype", "-ft", help="File type, e.g. sp_status (default: all)"),
    pharmcode: str = typer.Option(None, "--pharmcode", "-ph", help="Pharmacy code, e.g. WSP (default: all)"),
    inbound: bool = typer.Option(False, "--inbound", "-i", help="Read inbound requirements (default)"),
    outbound: bool = typer.Option(False, "--outbound", "-o", help="Read outbound requirements (not implemented yet)"),
    force: bool = typer.Option(False, "--force", "-f", help="Regenerate metadata files that already exist"),
) -> None:
    """Read the requirement Excel sheets selected from config.yaml and write field metadata as YAML
    (clients/<client>/metadata/inbound/<pharmcode>_<filetype>_<product>.yaml) using the LLM.
    Existing files are skipped unless --force.
    """
    log_path = setup_logging("metadata", client)
    log = logging.getLogger("synth.metadata")

    if inbound and outbound:
        log.error("Use either -i (inbound) or -o (outbound), not both.")
        raise typer.Exit(code=1)
    if outbound:
        log.error("Outbound metadata (-o) is not implemented yet. Use -i for inbound.")
        raise typer.Exit(code=1)

    client_dir = CLIENTS_DIR / client
    if not client_dir.is_dir():
        log.error("Client folder not found: %s. Run 'onboard' first.", client_dir)
        raise typer.Exit(code=1)

    try:
        summary = run_metadata(client, client_dir, product, filetype, pharmcode, force=force)
    except MetadataError as exc:
        log.error("metadata stopped: %s", exc)
        raise typer.Exit(code=1)
    except Exception:
        log.exception("metadata failed unexpectedly; a metadata file may be INCOMPLETE (complete: N). Log: %s", log_path)
        raise typer.Exit(code=1)

    if summary.failed:
        for label, reason in summary.failed:
            log.error("FAILED %s: %s", label, reason)
        for path in summary.incomplete:
            log.error("INCOMPLETE file (complete: N): %s", path)
        log.error("metadata finished with %d failure(s). Log: %s", len(summary.failed), log_path)
        raise typer.Exit(code=1)
    log.info("metadata finished. generated=%d skipped=%d. Log: %s", len(summary.generated), len(summary.skipped), log_path)

@app.command(name="map")
def map_fields(
    client: str = typer.Option(..., "--client", "-c", help="Client name"),
    product: str = typer.Option(None, "--product", "-p", help="Product name (default: all products under 'ib' in config.yaml)"),
    filetype: str = typer.Option(None, "--filetype", "-ft", help="File type, e.g. sp_status (default: all)"),
    pharmcode: str = typer.Option(None, "--pharmcode", "-ph", help="Pharmacy code, e.g. WSP (default: all)"),
    force: bool = typer.Option(False, "--force", "-f", help="Regenerate mapping files that already exist (manual edits are lost)"),
) -> None:
    """Map each field of the inbound metadata files to a master field using the LLM
    (clients/<client>/metadata/mapping/<pharmcode>_<filetype>_<product>.yaml). Run after 'metadata'.
    Existing mapping files are skipped unless --force.
    """
    log_path = setup_logging("map", client)
    log = logging.getLogger("synth.mapping")

    client_dir = CLIENTS_DIR / client
    if not client_dir.is_dir():
        log.error("Client folder not found: %s. Run 'onboard' first.", client_dir)
        raise typer.Exit(code=1)

    try:
        summary = run_mapping(client, client_dir, product, filetype, pharmcode, force=force)
    except MappingError as exc:
        log.error("map stopped: %s", exc)
        raise typer.Exit(code=1)
    except Exception:
        log.exception("map failed unexpectedly. Log: %s", log_path)
        raise typer.Exit(code=1)

    for label, name, master in summary.review:
        log.warning("REVIEW %s: %s -> %s", label, name, master)
    if summary.failed:
        for label, reason in summary.failed:
            log.error("FAILED %s: %s", label, reason)
        log.error("map finished with %d failure(s). Log: %s", len(summary.failed), log_path)
        raise typer.Exit(code=1)
    log.info(
        "map finished. generated=%d skipped=%d review=%d. Log: %s",
        len(summary.generated), len(summary.skipped), len(summary.review), log_path,
    )

@app.command()
def generate(
    client: str = typer.Option(..., "--client", "-c", help="Client name"),
    pharmcode: str = typer.Option(None, "--pharmcode", "-ph", help="Pharmacy code, e.g. WSP (default: all)"),
    filetype: str = typer.Option(..., "--filetype", "-ft", help="File type, e.g. sp_status"),
    product: str = typer.Option(..., "--product", "-p", help="Product key under 'ib' in config.yaml"),
    status_codes: bool = typer.Option(False, "--status-codes", help="Write statuscode/substatuscode instead of status/substatus names"),
    force: bool = typer.Option(False, "--force", "-f", help="Deprecated, no effect: each run writes a new timestamped file"),
    testcase: str = typer.Option(None, "--testcase", "-tc", help="'validation': write one row per validation test case (from 'testcase -v') instead of the normal file"),
) -> None:
    """Fill the master-data fields (patient, account, prescriber, dxcode, payer, product, journey status)
    of an inbound file from its metadata and context file, one row per journey step. Writes
    clients/<client>/output/<pharmcode>_<filetype>_<product>_<yyyymmddhhmmss>.txt; other fields are left blank.
    With -tc validation, writes <pharmcode>_<filetype>_<product>_validation_<yyyymmddhhmmss>.txt with one row per
    test case (tested field set by the LLM from the case text, TCID as last column).
    """
    log_path = setup_logging("generate", client)
    log = logging.getLogger("synth.generate")

    if testcase is not None and testcase != "validation":
        log.error("Unknown -tc value '%s'; only 'validation' is supported.", testcase)
        raise typer.Exit(code=1)

    client_dir = CLIENTS_DIR / client
    if not client_dir.is_dir():
        log.error("Client folder not found: %s. Run 'onboard' first.", client_dir)
        raise typer.Exit(code=1)

    try:
        written = run_generate(client, client_dir, product, filetype, pharmcode, status_codes=status_codes, force=force, testcase=testcase)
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
    validation: bool = typer.Option(False, "--validation", "-v", help="Generate validation test cases (master_files/testcases/validation.txt)"),
    force: bool = typer.Option(False, "--force", "-f", help="Regenerate test case files that already exist"),
) -> None:
    """Generate test cases from the inbound metadata using the LLM. With -v, writes validation test cases to
    clients/<client>/testcase/<pharmcode>_<filetype>_<product>_validation.txt. Run after 'metadata'.
    """
    log_path = setup_logging("testcase", client)
    log = logging.getLogger("synth.testcase")

    client_dir = CLIENTS_DIR / client
    if not client_dir.is_dir():
        log.error("Client folder not found: %s. Run 'onboard' first.", client_dir)
        raise typer.Exit(code=1)

    try:
        written = run_testcase(client, client_dir, product, filetype, pharmcode, validation=validation, force=force)
    except TestcaseError as exc:
        log.error("testcase stopped: %s", exc)
        raise typer.Exit(code=1)
    except Exception:
        log.exception("testcase failed unexpectedly. Log: %s", log_path)
        raise typer.Exit(code=1)
    log.info("testcase finished: wrote %d file(s): %s. Log: %s", len(written), ", ".join(str(p) for p in written), log_path)


if __name__ == "__main__":
    app()
