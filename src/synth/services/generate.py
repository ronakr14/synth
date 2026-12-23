"""Generate command orchestration: build an inbound file from metadata, mapping and context."""
from __future__ import annotations

import logging
import os
import random
import time
from datetime import datetime
from pathlib import Path

from synth.services.context_files import ContextError, _load_with_priority, _read_table
from synth.services.discover import DiscoverError, load_config
from synth.services.generate_master import (
    GenerateError,
    MasterLookup,
    RowResolver,
    plan_fields,
    populate_field,
    review_fields,
)
from synth.services.generate_sp_status import (
    SP_PATIENT_ID,
    SP_STATUS,
    SP_STATUS_FIELDS,
    fill_payer_claim_fields,
    fill_rx_fields,
    fill_xfer_pharm,
    fill_shipment_fields,
    fill_status_dates,
    TxnSequence,
    next_run,
    run_column,
    pad_zip,
    sp_patient_id,
    sp_status_value,
)
from synth.services.generate_synthetic import finish_value, log_truncations
from synth.services.generate_testcase import build_map, build_rows, read_cases, resolve_values
from synth.utils.llm import LLMClient, LLMConfig, LLMError
from synth.services.mapping import MappingError, mapping_path, read_mapping
from synth.services.metadata import (
    MetadataError,
    existing_status,
    output_path,
    read_fields,
    resolve_targets,
)

log = logging.getLogger("synth.generate")

__all__ = ["GenerateError", "run_generate"]


def _write_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a temp file; raises GenerateError if the write fails."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise GenerateError(f"Cannot write {path}: {exc}") from exc


NO_CONTEXT_FILETYPES = {"chargebacks", "factory"}
NO_CONTEXT_ROWS = 20  # member accounts picked per run (rows = members x matching products, so at least 20)
NO_CONTEXT_SEED = 42  # reproducible member picks


def _no_context_rows(client_dir: Path, product: str, code: str) -> list[dict[str, str]]:
    """Synthetic context rows for filetypes without a context file (chargebacks, factory).

    Wholesaler = accounts whose ``code`` equals the config pharmcode (e.g. FACT); members = a seeded random
    pick of the other accounts; one row per (member x product row whose ``product`` equals ``product``).
    """
    try:
        accounts, _, a_prefix = _load_with_priority(client_dir, "accounts.txt")
        products, _, p_prefix = _load_with_priority(client_dir, "product.txt")
    except ContextError as exc:
        raise GenerateError(str(exc)) from exc
    wholesalers = [r for r in accounts if r.get("code", "").upper() == code and r.get("id")]
    if not wholesalers:
        raise GenerateError(f"No account with code '{code}' in client or root accounts.txt; cannot fill wholesaler fields")
    members = [r for r in accounts if r.get("code", "").upper() != code and r.get("id")]
    if not members:
        raise GenerateError(f"accounts.txt has no accounts other than '{code}' to use as members")
    prods = [r for r in products if r.get("product", "").strip().casefold() == product.strip().casefold() and r.get("id")]
    if not prods:
        raise GenerateError(f"No product.txt row with product '{product}'")
    rng = random.Random(NO_CONTEXT_SEED)
    picked = rng.sample(members, min(NO_CONTEXT_ROWS, len(members)))
    wholesaler = f"{a_prefix}{wholesalers[0]['id']}"
    return [
        {"pharm_id": f"{a_prefix}{m['id']}", "wholesaler_id": wholesaler, "product_id": f"{p_prefix}{p['id']}"}
        for m in picked
        for p in prods
    ]


def _journey_steps(journey: list[dict[str, str]], category: str, code: str, expected_first: str) -> list[dict[str, str]]:
    """Journey rows of one scenario for the pharmcode (ALL or ``code``), ordered by id.

    Raises:
        GenerateError: If there are none, an id is not numeric, or the lowest id differs from the context's
            ``scenarios_sequence`` (stale context file).
    """
    steps = []
    for r in journey:
        if r.get("category") == category and r.get("pharmcode", "").upper() in ("ALL", code):
            try:
                steps.append((int(r["id"]), r))
            except (KeyError, ValueError):
                raise GenerateError(f"patient_journey row has no numeric id: {r}")
    if not steps:
        raise GenerateError(f"No patient_journey rows for scenario '{category}' and pharmcode '{code}'")
    steps.sort(key=lambda t: t[0])
    if str(steps[0][0]) != expected_first:
        raise GenerateError(
            f"Scenario '{category}': lowest journey id is {steps[0][0]} but context scenarios_sequence is "
            f"{expected_first}; context file looks stale, re-run 'context --force'"
        )
    return [r for _, r in steps]


def run_generate(
    client: str,
    client_dir: Path,
    product: str,
    filetype: str,
    pharmcode: str | None,
    status_codes: bool = False,
    force: bool = False,
    testcase: str | None = None,
) -> list[Path]:
    """Generate one file per pharmacy; ``pharmcode`` None means every pharmacy configured for product/filetype.

    Every pharmacy is attempted; if any fail, a GenerateError listing them is raised after the others finish.
    ``testcase="validation"`` writes one row per validation test case instead (see ``generate_testcase``).
    """
    if testcase not in (None, "validation"):
        raise GenerateError(f"Unknown -tc value '{testcase}'; only 'validation' is supported")
    try:
        targets = resolve_targets(load_config(client_dir), client_dir / "config.yaml", product, filetype, pharmcode)
    except (DiscoverError, MetadataError) as exc:
        raise GenerateError(str(exc)) from exc
    llm: LLMClient | None = None
    if testcase:
        try:
            llm = LLMClient(LLMConfig.from_env())
        except (LLMError, ValueError) as exc:
            raise GenerateError(f"LLM configuration problem: {exc}") from exc
    written: list[Path] = []
    failed: list[str] = []
    try:
        for target in targets:
            try:
                path = _generate_one(client, client_dir, product, filetype, target.pharmcode, status_codes, force, testcase, llm)
            except GenerateError as exc:
                if len(targets) == 1:
                    raise
                log.error("generate failed for %s: %s", target.label, exc)
                failed.append(f"{target.label}: {exc}")
                continue
            if path:
                written.append(path)
    finally:
        if llm:
            llm.log_summary()
    if failed:
        raise GenerateError(f"{len(failed)} of {len(targets)} pharmacies failed: " + "; ".join(failed))
    return written


def _generate_one(
    client: str,
    client_dir: Path,
    product: str,
    filetype: str,
    pharmcode: str,
    status_codes: bool = False,
    force: bool = False,
    testcase: str | None = None,
    llm: LLMClient | None = None,
) -> Path | None:
    """Fill the fields of one inbound file from its metadata, mapping and context file.

    Stages: 1 load/validate inputs, 2 plan from the mapping, 3 resolve master rows from context ids,
    4 populate master-mapped fields, 5 computed sp_status fields, 6 write. One output row per
    patient_journey step of each context row's scenario. Unmapped fields are left blank for later steps.

    Returns:
        The written path (``output/<label>_<yyyymmddhhmmss>.txt``). ``force`` is accepted for compatibility
        but no longer matters, since each run writes a uniquely named file.

    Raises:
        GenerateError: On any problem (nothing is written).
    """
    t0 = time.perf_counter()
    if force:
        log.warning("--force has no effect: every run writes a new timestamped output file")
    log.info(
        "generate start: client=%s product=%s filetype=%s pharmcode=%s status_codes=%s force=%s",
        client, product, filetype, pharmcode, status_codes, force,
    )

    # ---- Stage 1: load and validate inputs -------------------------------------------------------------
    try:
        config = load_config(client_dir)
        targets = resolve_targets(config, client_dir / "config.yaml", product, filetype, pharmcode)
    except (DiscoverError, MetadataError) as exc:
        raise GenerateError(str(exc)) from exc
    if len(targets) != 1:
        raise GenerateError(f"Expected exactly one target, found {len(targets)}: {', '.join(t.label for t in targets)}")
    target = targets[0]
    code = target.pharmcode

    # Every run writes a new file suffixed with the run time (yyyymmddhhmmss), so nothing is overwritten.
    now = datetime.now()
    sp_status = filetype.casefold() == SP_STATUS
    suffix = "_validation" if testcase else ""
    out = client_dir / "output" / f"{target.label}{suffix}_{now.strftime('%Y%m%d%H%M%S')}.txt"
    cases = read_cases(client_dir / "testcase" / f"{target.label}_validation.txt") if testcase else []

    meta_path = output_path(client_dir, target)
    if not meta_path.is_file():
        raise GenerateError(f"Metadata file not found: {meta_path}. Run 'metadata' first.")
    if existing_status(meta_path) != "complete":
        raise GenerateError(f"Metadata file {meta_path} is not complete (complete: N). Regenerate it with 'metadata --force'.")
    try:
        fields = read_fields(meta_path)
    except MetadataError as exc:
        raise GenerateError(str(exc)) from exc
    map_path = mapping_path(client_dir, target)
    if not map_path.is_file():
        raise GenerateError(f"Mapping file not found: {map_path}. Run 'map' first.")
    if existing_status(map_path) != "complete":
        raise GenerateError(f"Mapping file {map_path} is not complete (complete: N). Regenerate it with 'map --force'.")
    try:
        mapping = read_mapping(map_path)
    except MappingError as exc:
        raise GenerateError(str(exc)) from exc
    stale = [n for n in fields if n not in mapping]
    if stale:
        raise GenerateError(
            f"Mapping file {map_path} has no entry for: {', '.join(stale)}. "
            "The metadata changed after mapping; run 'map --force' (manual edits are lost)."
        )

    no_context = filetype.casefold() in NO_CONTEXT_FILETYPES
    context_path = client_dir / "context" / f"{code}_context.txt"
    if no_context:
        # No context file / journey: rows come straight from accounts.txt and product.txt.
        journey = []
        context = _no_context_rows(client_dir, product, code)
        bad = [n for n, m in mapping.items() if str(m.get("master_field") or "").startswith("patient_journey.")]
        if bad:
            raise GenerateError(f"{filetype} has no patient_journey; set master_field to null in {map_path} for: {', '.join(bad)}")
    else:
        if not context_path.is_file():
            raise GenerateError(f"Context file not found: {context_path}. Run 'context' first.")
        try:
            context = _read_table(context_path)
            journey, _, _ = _load_with_priority(client_dir, "patient_journey.txt")
        except ContextError as exc:
            raise GenerateError(str(exc)) from exc
        if not context:
            raise GenerateError(f"Context file {context_path} has no rows")
        if not journey:
            raise GenerateError("patient_journey.txt has no rows in client or root master data")

    # ---- Stage 2: plan from the mapping ----------------------------------------------------------------
    instances = {n: m.get("instance") for n, m in mapping.items()}
    plan = plan_fields(fields, mapping)
    if not no_context and not any(n.casefold() == SP_PATIENT_ID for n, *_ in plan):
        raise GenerateError(f"Field 'spPatientId' not found in {meta_path}; it is the tracking key and must exist")
    log.info(
        "Inputs OK: metadata=%s mapping=%s context=%s (%d context row(s)); %d field(s), %d mapped to master data",
        meta_path, map_path, context_path, len(context), len(plan), sum(1 for p in plan if p[2] is not None),
    )
    run = next_run(context, filetype) if sp_status else 0
    seq = TxnSequence(code, run)
    if sp_status:
        log.info("sp_status run number %d (transaction ids start at %s)", run, TxnSequence(code, run).next())
    lookup = MasterLookup(client_dir)
    synth_rng = random.Random(NO_CONTEXT_SEED + 1)
    truncated: dict[str, int] = {}
    xfer_candidates = (
        lookup.column_values("accounts", "name")
        if sp_status and any(n.casefold() == "xferpharmname" for n, *_ in plan)
        else None
    )
    header = [name for name, *_ in plan]
    lines = ["|".join(header)]
    base_rows: list[list[str]] = []
    for ctx in context:
        steps = [{}] if no_context else _journey_steps(journey, ctx.get("scenario_code", ""), code, ctx.get("scenarios_sequence", ""))
        # ---- Stage 3: master rows for this context row (resolved once per context slot) ----------------
        resolve = RowResolver(lookup, ctx, instances, context_path)
        log.debug(
            "Context row %s: patient=%s scenario=%s -> %d journey step(s)",
            ctx.get("id"), ctx.get("patient_id"), ctx.get("scenario_code"), len(steps),
        )

        patient_rows: list[list[str]] = []
        for step in steps:
            values = []
            txn = seq.next() if sp_status else ""
            for name, attrs, entity, column in plan:
                key = name.casefold()
                if key == SP_PATIENT_ID and not no_context:
                    if sp_status:
                        values.append(sp_patient_id(code, ctx))
                    else:
                        pat = ctx.get("patient_id", "")
                        if not pat:
                            raise GenerateError(f"Context row {ctx.get('id')} has no patient_id")
                        values.append(pat)
                    continue
                # ---- Stage 5: computed sp_status fields ----------------------------------------------
                if sp_status and key in SP_STATUS_FIELDS:
                    values.append(sp_status_value(key, name, attrs, ctx, now, txn, resolve))
                    continue
                # ---- Stage 4: fields mapped to master data / patient_journey -------------------------
                value = populate_field(name, attrs, entity, column, resolve, ctx, step, status_codes)
                if sp_status:
                    value = pad_zip(name, value)
                if no_context:
                    value = finish_value(name, attrs, entity, value, synth_rng, now, truncated)
                if "|" in value or "\n" in value:
                    raise GenerateError(f"Field '{name}': value {value!r} contains a delimiter or newline")
                values.append(value)
            patient_rows.append(values)
        if sp_status:
            fill_status_dates(patient_rows, plan, now)
            fill_shipment_fields(patient_rows, plan, ctx)
            fill_rx_fields(patient_rows, plan, ctx, code)
            fill_payer_claim_fields(patient_rows, plan, ctx)
            if xfer_candidates is not None:
                own = resolve("accounts", "XferPharmName")
                fill_xfer_pharm(patient_rows, plan, ctx, own.get("name", "") if own else "", xfer_candidates)
        lines.extend("|".join(r) for r in patient_rows)
        base_rows.extend(patient_rows)

    # ---- Stage 6: write --------------------------------------------------------------------------------
    if testcase:
        # One row per test case: valid base row with the tested field(s) overwritten. The context run counter
        # is deliberately left alone so test files do not bump the real sp_status run numbers.
        assert llm is not None
        lines = build_rows(header, base_rows, cases, resolve_values(cases, fields, llm))
    out.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(out, "\n".join(lines) + "\n")
    if testcase:
        map_out = out.with_name(out.stem + "_testcase_map.txt")
        _write_atomic(map_out, "\n".join(build_map(cases)) + "\n")
        log.info("Wrote test case mapping %s: %d row(s)", map_out, len(cases))
    if sp_status and not testcase:
        col = run_column(filetype)
        for r in context:
            r[col] = str(run)
        cols = list(context[0].keys())
        if col not in cols:
            cols.append(col)
        _write_atomic(context_path, "\n".join("|".join(r.get(c, "") for c in cols) for r in [dict(zip(cols, cols))] + context) + "\n")
        log.info("Context run counter: set %s=%d on %d row(s) in %s", col, run, len(context), context_path)
    log_truncations(truncated)
    review = review_fields(mapping, fields)
    if review:
        log.warning("%d mapped field(s) are flagged review: true in %s: %s", len(review), map_path, ", ".join(review))
    log.info("Wrote %s: %d row(s), %d column(s) in %.2fs", out, len(lines) - 1, len(plan), time.perf_counter() - t0)
    return out
