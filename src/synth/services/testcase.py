"""Testcase command: build validation test cases from inbound field metadata using the LLM."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from synth.services.context_files import ContextError, _load_with_priority
from synth.services.discover import DiscoverError, load_config
from synth.services.metadata import MetadataError, Target, existing_status, output_path, read_fields, resolve_targets
from synth.utils.llm import LLMClient, LLMConfig, LLMError

log = logging.getLogger("synth.testcase")

__all__ = ["TestcaseError", "run_testcase", "parse_cases"]

VALIDATION_SPEC = Path("master_files") / "testcases" / "validation.txt"
HEADER = "TCID|Category|Field|Rule_Violated|Expected_Result"
CATEGORIES = ("DATATYPE", "DATAFORMAT", "ALLOWED_VALUES", "CONDITIONAL_RULE", "DATALENGTH")
RESULTS = ("PASS", "REJECT", "WARN")
STATUS_FIELDS = {"statuscode", "substatus", "substatuscode"}
JOURNEY_COLUMNS = ("category", "statuscode", "substatuscode", "pharmcode")
BATCH_FIELDS = 4  # fields per LLM request; keeps each reply under the proxy's output-token cap

Case = tuple[str, str, str, str]  # category, field, rule_violated, expected_result


class TestcaseError(Exception):
    """User-facing failure; message is shown on the console and logged."""

    __test__ = False  # not a pytest class


def _write_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a temp file; raises TestcaseError if the write fails."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise TestcaseError(f"Cannot write {path}: {exc}") from exc


def parse_cases(text: str, batch_fields: list[str]) -> list[Case]:
    """Parse one LLM reply into cases. Raises ValueError (=> LLM retry) on any problem.

    Accepts an optional header line and stray Markdown fences. Requires 5 columns, a known category and
    result, and a field from ``batch_fields`` (matched case-insensitively, rewritten to the exact name).
    The TCID column is ignored (renumbered later), ``|`` inside text cannot occur after splitting.
    Duplicates (same field, category and rule text) are dropped. Every field of the batch must have a case.
    """
    known = {f.casefold(): f for f in batch_fields}
    cases: list[Case] = []
    seen: set[tuple[str, str, str]] = set()
    for n, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("```"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if parts[0].upper() == "TCID":
            continue
        if len(parts) != 5:
            raise ValueError(f"line {n} has {len(parts)} column(s), expected 5: {line[:80]!r}")
        _, category, name, rule, result = parts
        category, result = category.upper(), result.upper()
        if category not in CATEGORIES:
            raise ValueError(f"line {n}: unknown category {category!r}")
        if result not in RESULTS:
            raise ValueError(f"line {n}: unknown Expected_Result {result!r}")
        exact = known.get(name.casefold())
        if exact is None:
            raise ValueError(f"line {n}: field {name!r} is not in this batch ({', '.join(batch_fields)})")
        if not rule:
            raise ValueError(f"line {n}: empty Rule_Violated")
        key = (exact, category, rule.casefold())
        if key in seen:
            continue
        seen.add(key)
        cases.append((category, exact, rule, result))
    missing = [f for f in batch_fields if f not in {c[1] for c in cases}]
    if missing:
        raise ValueError(f"no test cases for field(s): {', '.join(missing)}")
    return cases


def render(cases: list[Case], order: dict[str, int]) -> str:
    """Sort by field position then category, number ``TC001..`` and return the file text with its header."""
    cat_rank = {c: i for i, c in enumerate(CATEGORIES)}
    ordered = sorted(cases, key=lambda c: (order[c[1]], cat_rank[c[0]]))  # stable: keeps LLM order within a group
    lines = [HEADER]
    lines += [f"TC{i:03d}|{cat}|{name}|{rule}|{res}" for i, (cat, name, rule, res) in enumerate(ordered, start=1)]
    return "\n".join(lines) + "\n"


def _journey_rows(client_dir: Path, code: str) -> list[dict[str, str]]:
    """Journey rows (needed columns only) whose pharmcode is ALL or ``code``; client file first, else root."""
    try:
        rows, _, _ = _load_with_priority(client_dir, "patient_journey.txt")
    except ContextError as exc:
        raise TestcaseError(str(exc)) from exc
    keep = [r for r in rows if r.get("pharmcode", "").upper() in ("ALL", code)]
    return [{c: r.get(c, "") for c in JOURNEY_COLUMNS} for r in keep]


def _build_prompt(code: str, batch: dict[str, dict[str, Any]], all_names: list[str], journey: list[dict[str, str]] | None, n: int, total: int) -> str:
    """User prompt for one batch: file context, field metadata and (for status fields) the journey rows."""
    meta = {name: {k: v for k, v in attrs.items() if k != "source_rows"} for name, attrs in batch.items()}
    parts = [
        f"File pharmcode: {code}",
        f"Batch {n} of {total}. Create test cases ONLY for the fields below, covering every one of them. "
        "TCID values are renumbered afterwards, any value is fine.",
        "All field names in the file (rules may refer to them): " + json.dumps(all_names, ensure_ascii=False),
        "Field metadata (position = order in the file):",
        json.dumps(meta, ensure_ascii=False, default=str, indent=1),
    ]
    if journey is not None:
        parts += [
            "patient_journey.txt rows already filtered to pharmcode ALL or the file's pharmcode "
            "(columns " + "|".join(JOURNEY_COLUMNS) + "):",
            "\n".join("|".join(r[c] for c in JOURNEY_COLUMNS) for r in journey) or "(no rows)",
        ]
    parts.append(f"Return only the table lines (no header needed) in the format {HEADER}.")
    return "\n\n".join(parts)


def _testcase_one(client_dir: Path, target: Target, spec: str, validation: bool, force: bool, llm: LLMClient) -> Path | None:
    """Generate the validation test case file for one target; None when skipped because it exists."""
    out = client_dir / "testcase" / f"{target.label}_validation.txt"
    if out.exists() and not force:
        log.info("Skipping %s: already exists (use --force to regenerate)", out)
        return None
    t0 = time.perf_counter()
    meta_path = output_path(client_dir, target)
    if not meta_path.is_file():
        raise TestcaseError(f"Metadata file not found: {meta_path}. Run 'metadata' first.")
    if existing_status(meta_path) != "complete":
        raise TestcaseError(f"Metadata file {meta_path} is not complete (complete: N). Regenerate it with 'metadata --force'.")
    try:
        fields = read_fields(meta_path)
    except MetadataError as exc:
        raise TestcaseError(str(exc)) from exc

    names = sorted(fields, key=lambda n: fields[n]["position"])
    order = {n: i for i, n in enumerate(names)}
    has_status = any(n.casefold() in STATUS_FIELDS for n in names)
    journey = _journey_rows(client_dir, target.pharmcode) if has_status else None
    if has_status and not journey:
        log.warning("%s: no patient_journey rows for ALL/%s; status field cases cannot use journey codes", target.label, target.pharmcode)

    batches = [names[i:i + BATCH_FIELDS] for i in range(0, len(names), BATCH_FIELDS)]
    log.info("%s: %d field(s) in %d batch(es)", target.label, len(names), len(batches))
    cases: list[Case] = []
    for n, batch_names in enumerate(batches, start=1):
        batch = {k: fields[k] for k in batch_names}
        status_here = journey if any(k.casefold() in STATUS_FIELDS for k in batch_names) else None
        prompt = _build_prompt(target.pharmcode, batch, names, status_here, n, len(batches))
        try:
            got = llm.complete(spec, prompt, lambda t, b=batch_names: parse_cases(t, b))
        except LLMError as exc:
            raise TestcaseError(f"batch {n}/{len(batches)} ({', '.join(batch_names)}) failed: {exc}") from exc
        log.info("Batch %d/%d: %d case(s)", n, len(batches), len(got))
        cases.extend(got)

    out.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(out, render(cases, order))
    log.info("Wrote %s: %d case(s) in %.2fs", out, len(cases), time.perf_counter() - t0)
    return out


def run_testcase(
    client: str,
    client_dir: Path,
    product: str,
    filetype: str,
    pharmcode: str | None,
    validation: bool = False,
    force: bool = False,
) -> list[Path]:
    """Generate test case files for every pharmacy matching product/filetype/pharmcode.

    Every pharmacy is attempted; if any fail, a TestcaseError listing them is raised after the others finish.

    Raises:
        TestcaseError: On bad arguments, a missing spec/metadata, LLM failure or write failure.
    """
    if not validation:
        raise TestcaseError("Choose a test case type: use -v/--validation")
    log.info(
        "testcase start: client=%s product=%s filetype=%s pharmcode=%s validation=%s force=%s",
        client, product, filetype, pharmcode, validation, force,
    )
    try:
        spec = VALIDATION_SPEC.read_text(encoding="utf-8")
    except OSError as exc:
        raise TestcaseError(f"Cannot read test case spec {VALIDATION_SPEC}: {exc}") from exc
    try:
        targets = resolve_targets(load_config(client_dir), client_dir / "config.yaml", product, filetype, pharmcode)
    except (DiscoverError, MetadataError) as exc:
        raise TestcaseError(str(exc)) from exc
    try:
        llm = LLMClient(LLMConfig.from_env())
    except (LLMError, ValueError) as exc:
        raise TestcaseError(f"LLM configuration problem: {exc}") from exc

    written: list[Path] = []
    failed: list[str] = []
    try:
        for target in targets:
            try:
                path = _testcase_one(client_dir, target, spec, validation, force, llm)
            except TestcaseError as exc:
                if len(targets) == 1:
                    raise
                log.error("testcase failed for %s: %s", target.label, exc)
                failed.append(f"{target.label}: {exc}")
                continue
            if path:
                written.append(path)
    finally:
        llm.log_summary()
    if failed:
        raise TestcaseError(f"{len(failed)} of {len(targets)} pharmacies failed: " + "; ".join(failed))
    return written
