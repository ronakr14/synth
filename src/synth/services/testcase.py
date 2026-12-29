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
from synth.services.fieldnames import field_key
from synth.services.metadata import (
    MetadataError,
    Target,
    existing_status,
    load_fields,
    output_path,
    resolve_targets,
)
from synth.services.testcase_rules import StatusInfo, note_cases, structured_cases
from synth.utils.llm import LazyLLM, LLMConfigError, LLMError

log = logging.getLogger("synth.testcase")

__all__ = ["TestcaseError", "run_testcase", "parse_cases"]

HEADER = "TCID|Category|Field|Rule_Violated|Expected_Result"
CATEGORIES = ("DATATYPE", "DATAFORMAT", "ALLOWED_VALUES", "CONDITIONAL_RULE", "DATALENGTH")
RESULTS = ("PASS", "REJECT", "WARN")
STATUS_FIELDS = {"statuscode", "substatus", "substatuscode"}
JOURNEY_COLUMNS = ("category", "statuscode", "substatuscode", "pharmcode")
RULES_SPEC = Path("master_files") / "testcases" / "validation_rules.txt"
RULE_BATCH = 5  # fields with free-text notes per LLM request (replies are tiny: at most 6 cases per field)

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


def parse_cases(text: str, batch_fields: list[str], require_all: bool = True) -> list[Case]:
    """Parse one LLM reply into cases. Raises ValueError (=> LLM retry) on any problem.

    Accepts an optional header line and stray Markdown fences. Requires 5 columns, a known category and
    result, and a field from ``batch_fields`` (matched case-insensitively, rewritten to the exact name).
    The TCID column is ignored (renumbered later), ``|`` inside text cannot occur after splitting.
    Duplicates (same field, category and rule text) are dropped. With ``require_all`` every field of the batch must have a case.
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
    missing = [f for f in batch_fields if f not in {c[1] for c in cases}] if require_all else []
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


def _status_info(client_dir: Path, code: str, names: list[str]) -> StatusInfo:
    """Valid and other-pharmcode (status, substatus) pairs from patient_journey.txt (client file first, else root).

    Uses the statuscode/substatuscode columns, falling back to status/substatus per row when a code is blank.
    """
    try:
        rows, _, _ = _load_with_priority(client_dir, "patient_journey.txt")
    except ContextError as exc:
        raise TestcaseError(str(exc)) from exc
    valid: list[tuple[str, str]] = []
    other: list[tuple[str, str]] = []
    for r in rows:
        pair = ((r.get("statuscode") or r.get("status") or "").strip(), (r.get("substatuscode") or r.get("substatus") or "").strip())
        if not pair[0] and not pair[1]:
            continue
        (valid if r.get("pharmcode", "").upper() in ("ALL", code) else other).append(pair)
    status_field = next((n for n in names if field_key(n) == "statuscode"), None)
    return StatusInfo(list(dict.fromkeys(valid)), list(dict.fromkeys(other)), status_field)


def _load_fields(path: Path) -> dict[str, dict[str, Any]]:
    """``metadata.load_fields`` with its failure reported as a TestcaseError."""
    try:
        return load_fields(path)
    except MetadataError as exc:
        raise TestcaseError(str(exc)) from exc


def _rules_prompt(
    batch: dict[str, dict[str, Any]], fields: dict[str, dict[str, Any]], status: StatusInfo | None = None,
) -> str:
    """User prompt for one batch of fields whose ``rules`` note needs the LLM.

    Each tested field is sent with its description, type, format, allowed values, rules note and where it is required
    (status columns marked Y, or ``required``). Other fields are listed with their allowed values so a note such as
    "Required when X = Y" can name real values; for status files the valid status/substatus pairs are added.
    """
    keep = ("description", "datatype", "dataformat", "allowed_values", "rules", "required_for", "required")
    meta = {
        name: {k: v for k, v in attrs.items() if k in keep and v not in (None, [], "")}
        for name, attrs in batch.items()
    }
    context = {n: a["allowed_values"] for n, a in fields.items() if a.get("allowed_values")}
    parts = [
        "All field names in the file (rules may refer to them): " + json.dumps(list(fields), ensure_ascii=False),
        "Allowed values of the fields that have a list: " + json.dumps(context, ensure_ascii=False),
    ]
    if status is not None and status.valid:
        parts.append(
            f"Status field: {status.status_field or 'none'}. Valid (status, substatus) combinations: "
            + json.dumps([list(p) for p in status.valid], ensure_ascii=False)
        )
    parts += [
        "Fields whose rules note must be tested:\n" + json.dumps(meta, ensure_ascii=False, default=str, indent=1),
        f"Return only the table lines (no header) in the format {HEADER}.",
    ]
    return "\n\n".join(parts)


def _llm_rule_cases(
    pending: dict[str, dict[str, Any]], fields: dict[str, dict[str, Any]], status: StatusInfo | None, rules_spec: str, llm: "LazyLLM",
) -> list[Case]:
    """CONDITIONAL_RULE cases for notes the code can't interpret; a failing request is logged and skipped."""
    cases: list[Case] = []
    items = list(pending.items())
    batches = [dict(items[i:i + RULE_BATCH]) for i in range(0, len(items), RULE_BATCH)]
    for n, batch in enumerate(batches, start=1):
        names = list(batch)
        try:
            got = llm.get().complete(
                rules_spec, _rules_prompt(batch, fields, status),
                lambda t, b=names: [c for c in parse_cases(t, b, require_all=False) if c[0] == "CONDITIONAL_RULE"],
            )
        except (LLMError, ValueError) as exc:
            log.warning("rules notes batch %d/%d (%s) skipped: %s", n, len(batches), ", ".join(names), exc)
            continue
        log.info("Rules notes batch %d/%d: %d case(s)", n, len(batches), len(got))
        cases.extend(got)
    return cases


def _testcase_one(client_dir: Path, target: Target, rules_spec: str, force: bool, llm: LazyLLM) -> Path | None:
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
    fields = _load_fields(meta_path)

    names = sorted(fields, key=lambda n: fields[n]["position"])
    order = {n: i for i, n in enumerate(names)}
    has_status = any(field_key(n) in STATUS_FIELDS for n in names)
    status = _status_info(client_dir, target.pharmcode, names) if has_status else None
    if status is not None and not status.valid:
        log.warning("%s: no patient_journey rows for ALL/%s; status fields use the metadata's allowed values", target.label, target.pharmcode)
        status = None

    others = {
        n: [str(v) for v in fields[n].get("allowed_values") or []]
        for n in names if fields[n].get("allowed_values") and field_key(n) not in STATUS_FIELDS
    }
    cases: list[Case] = []
    pending: dict[str, dict[str, Any]] = {}
    for name in names:
        meta = fields[name]
        key = field_key(name)
        kind = ("status" if key == "statuscode" else "substatus") if key in STATUS_FIELDS else None
        cases += structured_cases(name, meta, {k: v for k, v in others.items() if k != name}, status if kind else None, kind)
        note, needs_llm = note_cases(name, meta, fields)
        cases += note
        if needs_llm:
            pending[name] = meta
    log.info("%s: %d field(s), %d case(s) from metadata, %d note(s) for the LLM", target.label, len(names), len(cases), len(pending))
    if pending:
        cases += _llm_rule_cases(pending, fields, status, rules_spec, llm)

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
    force: bool = False,
) -> list[Path]:
    """Generate test case files for every pharmacy matching product/filetype/pharmcode.

    Every pharmacy is attempted; if any fail, a TestcaseError listing them is raised after the others finish.

    Raises:
        TestcaseError: On bad arguments, a missing spec/metadata, LLM failure or write failure.
    """
    log.info("testcase start: client=%s product=%s filetype=%s pharmcode=%s force=%s", client, product, filetype, pharmcode, force)
    try:
        spec = RULES_SPEC.read_text(encoding="utf-8")
    except OSError as exc:
        raise TestcaseError(f"Cannot read test case spec {RULES_SPEC}: {exc}") from exc
    try:
        targets = resolve_targets(load_config(client_dir), client_dir / "config.yaml", product, filetype, pharmcode)
    except (DiscoverError, MetadataError) as exc:
        raise TestcaseError(str(exc)) from exc
    llm = LazyLLM()

    written: list[Path] = []
    failed: list[str] = []
    try:
        for target in targets:
            try:
                path = _testcase_one(client_dir, target, spec, force, llm)
            except LLMConfigError as exc:
                raise TestcaseError(str(exc)) from exc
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
