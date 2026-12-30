"""Generate command orchestration: build an inbound file from metadata, mapping and context.

Modes: normal (valid data), ``-tc validation`` (one invalid/boundary row per test case) and ``-tc schema``
(files with layout violations). All three start from the same pipeline; ``schema`` skips its LLM step.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from synth.services import generate_control_totals, generate_inventory
from synth.services.context_files import ContextError, _load_with_priority, _read_table, run_context_files
from synth.services.discover import DiscoverError, load_config
from synth.services.generate_control_totals import CONTROL_TOTALS
from synth.services.generate_inventory import INVENTORY
from synth.services.generate_llm_values import complete_rows
from synth.services.generate_master import (
    GenerateError,
    MasterLookup,
    plan_fields,
    review_fields,
)
from synth.services.generate_schema import schema_variants
from synth.services.generate_sp_status import (
    SP_STATUS,
    TxnSequence,
    apply_context,
    apply_dates,
    apply_id,
    apply_misc,
    apply_rxdetails,
    apply_shipment_details,
    apply_statusdate,
    next_run,
    run_column,
)
from synth.services.generate_testcase import Case, build_map, build_rows, case_values, read_cases
from synth.services.journey import JourneyError, load_shipments
from synth.services.metadata import (
    MetadataError,
    Target,
    existing_status,
    load_fields,
    output_path,
    resolve_targets,
)
from synth.utils.llm import LazyLLM

log = logging.getLogger("synth.generate")

# filetypes built by rules alone: no mapping, context or LLM
RULE_BUILDERS = {CONTROL_TOTALS: generate_control_totals.build, INVENTORY: generate_inventory.build}
SUPPORTED_FILETYPES = (SP_STATUS, *RULE_BUILDERS)
TESTCASE_MODES = ("validation", "schema")
NEXT_PHASE_TESTCASES = ("process", "custom")

__all__ = ["GenerateError", "run_generate", "TESTCASE_MODES", "NEXT_PHASE_TESTCASES"]


@dataclass
class _Built:
    """The valid data of one target, before anything is written."""

    header: list[str]
    rows: list[list[str]]
    fields: dict
    context: list[dict[str, str]]
    context_path: Path | None  # None (and an empty context) for filetypes without a context file
    run: int
    review: list[str]


def _write_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a temp file; raises GenerateError if the write fails."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise GenerateError(f"Cannot write {path}: {exc}") from exc


def _write_lines(path: Path, lines: list[str]) -> Path:
    _write_atomic(path, "\n".join(lines) + "\n")
    return path


def run_generate(
    client: str,
    client_dir: Path,
    product: str | None,
    filetype: str | None,
    pharmcode: str | None,
    testcase: str | None = None,
) -> list[Path]:
    """Generate the files of every target; None for product/filetype/pharmcode means everything under ``ib``.

    Only sp_status, control_totals and inventory are supported. An explicitly requested other filetype is an error; in an
    all-filetypes run the other filetypes are skipped with a warning.

    Every pharmacy is attempted; if any fail, a GenerateError listing them is raised after the others finish.

    Args:
        testcase: None for valid data, ``"validation"`` or ``"schema"`` for invalid data (both need the target's
            validation test case file).

    Returns:
        All files written.
    """
    if testcase is not None and testcase not in TESTCASE_MODES:
        raise GenerateError(f"-tc {testcase} is not supported; use one of: {', '.join(TESTCASE_MODES)}")
    try:
        targets = resolve_targets(load_config(client_dir), client_dir / "config.yaml", product, filetype, pharmcode)
    except (DiscoverError, MetadataError) as exc:
        raise GenerateError(str(exc)) from exc
    supported = f"{', '.join(SUPPORTED_FILETYPES[:-1])} and {SUPPORTED_FILETYPES[-1]}"
    unsupported = [t for t in targets if t.filetype.casefold() not in SUPPORTED_FILETYPES]
    if unsupported and filetype is not None:
        raise GenerateError(f"generate only supports {supported} for now, not '{filetype}'")
    for t in unsupported:
        log.warning("Skipping %s: generate only supports %s for now", t.label, supported)
    targets = [t for t in targets if t.filetype.casefold() in SUPPORTED_FILETYPES]
    if not targets:
        raise GenerateError(f"No {supported} entries found under 'ib' for the given arguments")
    if any(t.filetype.casefold() == SP_STATUS for t in targets):
        log.info(
            "%s: for patient/prescriber state and zip combinations, include IDs from master data, if not included already",
            SP_STATUS,
        )
    written: list[Path] = []
    failed: list[str] = []
    llm = LazyLLM()
    try:
        for target in targets:
            try:
                written += _generate_one(client, client_dir, target, testcase, llm)
            except GenerateError as exc:
                if len(targets) == 1:
                    raise
                log.error("generate failed for %s: %s", target.label, exc)
                failed.append(f"{target.label}: {exc}")
    finally:
        llm.log_summary()
    if failed:
        raise GenerateError(f"{len(failed)} of {len(targets)} pharmacies failed: " + "; ".join(failed))
    return written


def _test_cases(client: str, client_dir: Path, target: Target) -> list[Case]:
    """The target's validation test cases; GenerateError naming the command to run when there is no file."""
    path = client_dir / "testcase" / f"{target.label}_validation.txt"
    if not path.is_file():
        raise GenerateError(
            f"Test case file not found: {path}. Generate it first: "
            f"synth testcase -c {client} -ft {target.filetype} -p {target.product} -ph {target.pharmcode}"
        )
    return read_cases(path)


def _generate_one(client: str, client_dir: Path, target: Target, testcase: str | None, llm: LazyLLM) -> list[Path]:
    """Build the valid rows of one target and write the file(s) of the requested mode.

    Output names are ``output/<label>[_<mode>...]_<yyyymmddhhmmss>.txt``, so nothing is overwritten. Only a normal
    run advances the context run counter.

    Raises:
        GenerateError: On any problem.
    """
    t0 = time.perf_counter()
    log.info("generate start: client=%s target=%s testcase=%s", client, target.label, testcase or "none")
    cases = _test_cases(client, client_dir, target) if testcase else []  # checked before any work is done
    now = datetime.now()
    stamp = now.strftime("%Y%m%d%H%M%S")
    out = client_dir / "output"
    built = _build(client, client_dir, target, now, None if testcase == "schema" else llm)
    header_line = "|".join(built.header)

    if testcase == "schema":
        written = []
        for variant in schema_variants(built.header, built.rows):
            written.append(_write_lines(out / f"{target.label}_schema_{variant.name}_{stamp}.txt", variant.lines))
            log.info("Schema violation %s: %s", variant.name, variant.detail)
    elif testcase == "validation":
        values = case_values(cases, built.fields, llm)
        written = [
            _write_lines(out / f"{target.label}_validation_{stamp}.txt", build_rows(built.header, built.rows, cases, values)),
            _write_lines(out / f"{target.label}_validation_{stamp}_testcase_map.txt", build_map(cases)),
        ]
    else:
        written = [_write_lines(out / f"{target.label}_{stamp}.txt", [header_line, *("|".join(r) for r in built.rows)])]
        if built.context:
            _save_run_counter(built, target.filetype)

    for path in written:
        log.info("Wrote %s", path)
    if built.review:
        log.warning("%d mapped field(s) have a review note in the metadata: %s", len(built.review), ", ".join(built.review))
    log.info("%s: done in %.2fs (%d base row(s), %d column(s))", target.label, time.perf_counter() - t0, len(built.rows), len(built.header))
    return written


def _build(client: str, client_dir: Path, target: Target, now: datetime, llm: LazyLLM | None) -> _Built:
    """Valid header and rows of one target.

    control_totals and inventory need only the metadata and master data (see ``generate_control_totals`` and
    ``generate_inventory``). sp_status is built
    from metadata (with its mapping columns), context and patient journey. Its stages: 1 load/validate inputs (creating a missing context file), 2 plan from the mapping, 3 resolve master rows
    from context ids, 4 populate master-mapped fields, 5 computed sp_status fields, 6 LLM values for blank and invalid
    fields (see ``generate_llm_values``; skipped when ``llm`` is None, as for ``-tc schema``). Writes no output file.
    """
    code = target.pharmcode
    meta_path = output_path(client_dir, target)
    if not meta_path.is_file():
        raise GenerateError(f"Metadata file not found: {meta_path}. Run 'metadata' first.")
    if existing_status(meta_path) != "complete":
        raise GenerateError(f"Metadata file {meta_path} is not complete. Regenerate it with 'metadata --force'.")
    try:
        fields = load_fields(meta_path)
    except MetadataError as exc:
        raise GenerateError(str(exc)) from exc
    builder = RULE_BUILDERS.get(target.filetype.casefold())
    if builder:
        header, rows = builder(client_dir, code, target.product, fields, now)
        return _Built(header, rows, fields, [], None, 0, [])
    mapping = {
        name: {"master_field": a.get("master_field"), "instance": a.get("instance"), "note": a.get("mapping_note")}
        for name, a in fields.items()
    }
    if not any(m["master_field"] for m in mapping.values()):
        raise GenerateError(f"No field in {meta_path} is mapped to master data. Run 'metadata --map' first.")

    context_path = client_dir / "context" / f"{code}_context.txt"
    try:
        if not context_path.is_file():
            log.info("Context file %s is missing; creating it", context_path)
            run_context_files(client, client_dir, codes=[code])
        context = _read_table(context_path)
        journey, _, _ = _load_with_priority(client_dir, "patient_journey.txt")
    except ContextError as exc:
        raise GenerateError(str(exc)) from exc
    if not context:
        raise GenerateError(f"Context file {context_path} has no rows")
    if not journey:
        raise GenerateError("patient_journey.txt has no rows in client or root master data")

    instances = {n: m["instance"] for n, m in mapping.items()}
    plan = plan_fields(fields, mapping)
    log.info(
        "Inputs OK: metadata=%s context=%s (%d context row(s)); %d field(s), %d mapped to master data",
        meta_path, context_path, len(context), len(plan), sum(1 for p in plan if p[2] is not None),
    )

    run = next_run(context, target.filetype)
    seq = TxnSequence(code, run)
    log.info("%s run number %d (transaction ids start at %s)", target.filetype, run, TxnSequence(code, run).next())

    try:
        shipments = load_shipments(client_dir, code)
    except JourneyError as exc:
        raise GenerateError(str(exc)) from exc
    patients = apply_context(plan, context, journey, MasterLookup(client_dir), context_path, code, instances)
    for ctx, rows in patients:
        apply_statusdate(rows, plan, now, shipments)
        apply_shipment_details(rows, plan, ctx, shipments)
        apply_rxdetails(rows, plan, ctx, code, shipments)
        apply_dates(rows, plan, now)
        apply_misc(rows, plan)
    rows = apply_id(patients, plan, code, seq)
    header = [name for name, *_ in plan]
    if llm is not None:
        complete_rows(header, rows, fields, llm, now, shipments)
    return _Built(header, rows, fields, context, context_path, run, review_fields(mapping, fields))


def _save_run_counter(built: _Built, filetype: str) -> None:
    """Store this run's number in the context file (called only after the output was written)."""
    col = run_column(filetype)
    for r in built.context:
        r[col] = str(built.run)
    cols = list(built.context[0].keys())
    lines = ["|".join(cols), *("|".join(r.get(c, "") for c in cols) for r in built.context)]
    _write_lines(built.context_path, lines)
    log.info("Context run counter: set %s=%d on %d row(s) in %s", col, built.run, len(built.context), built.context_path)
