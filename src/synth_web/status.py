"""Pipeline status of a client, derived from its files and latest runs."""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from synth.services.discover import DiscoverError, load_config, require_config_str
from synth.services.metadata import MetadataError, Target, output_path, read_table, resolve_targets

from synth_web.db import Database
from synth_web.workspace import read_pipe

SP_STATUS = "sp_status"
GENERATED = (SP_STATUS, "control_totals", "inventory")  # filetypes generate supports; only sp_status needs a mapping


def _filled(config: dict, key: str, client_dir: Path) -> str:
    try:
        return require_config_str(config, key, client_dir).strip()
    except DiscoverError:
        return ""


def pharmcodes_of(config: dict) -> list[str]:
    codes = config.get("sp_pharmcodes")
    if not isinstance(codes, list):
        return []
    return [str(c).strip() for c in codes if str(c).strip() not in ("", "...") and "<" not in str(c)]


def targets_of(config: dict, client_dir: Path) -> list[Target]:
    """Targets under ``ib``, without the onboard placeholders; empty when not configured."""
    try:
        found = resolve_targets(config, client_dir / "config.yaml", None, None, None)
    except MetadataError:
        return []
    return [t for t in found if not any("<" in v for v in (t.product, t.filetype, t.pharmcode, t.sheet))]


def _mtime(path: Path) -> float:
    return path.stat().st_mtime if path.is_file() else 0.0


# generated files carry the time they were made; hand edits change the file time but not the name
_STAMP = re.compile(r"_(\d{14})(?:_testcase_map)?\.txt$")


def _generated_at(path: Path) -> float:
    match = _STAMP.search(path.name)
    try:
        return datetime.strptime(match[1], "%Y%m%d%H%M%S").timestamp() + 1 if match else _mtime(path)
    except ValueError:
        return _mtime(path)


def _step(key: str, title: str, state: str, detail: str) -> dict[str, str]:
    return {"key": key, "title": title, "state": state, "detail": detail}


def metadata_summary(path: Path) -> dict[str, Any]:
    """Field, review and mapped counts of one metadata file."""
    try:
        _, rows = read_table(path)
    except MetadataError as exc:
        return {"error": str(exc), "fields": 0, "review": 0, "mapped": 0}
    return {
        "error": None,
        "fields": len(rows),
        "review": sum(1 for r in rows if r["mapping_note"].startswith("REVIEW")),
        "mapped": sum(1 for r in rows if r["master_field"]),
    }


def pipeline(client: str, client_dir: Path, db: Database) -> dict[str, Any]:
    """Steps with state ``not_started | done | needs_review | stale | failed | blocked`` and a plain explanation."""
    try:
        config = load_config(client_dir)
        config_error = None
    except DiscoverError as exc:
        config, config_error = {}, str(exc)

    targets = targets_of(config, client_dir)
    main = _filled(config, "main_requirement", client_dir)
    ib = _filled(config, "ib_requirement", client_dir)
    missing = []
    if not main:
        missing.append("main requirement workbook")
    if not _filled(config, "product_details_sheet", client_dir):
        missing.append("product details sheet")
    if not _filled(config, "status_map_sheet", client_dir):
        missing.append("status map sheet")
    if not pharmcodes_of(config):
        missing.append("pharmacy codes")
    if not ib:
        missing.append("inbound requirement workbook")
    if not targets:
        missing.append("inbound file list")

    steps = []
    if config_error:
        steps.append(_step("setup", "Setup", "failed", config_error))
    elif missing:
        steps.append(_step("setup", "Setup", "not_started", "Still needed: " + ", ".join(missing)))
    else:
        steps.append(_step("setup", "Setup", "done", f"{len(targets)} inbound file(s) configured"))

    master = client_dir / "master_data"
    product, journey = master / "product.txt", master / "patient_journey.txt"
    counts = {p.name: read_pipe(p, 0)[2] if p.is_file() else 0 for p in (product, journey)}
    detail = f"{counts['product.txt']} product row(s), {counts['patient_journey.txt']} journey step(s)"
    if all(counts.values()):
        stale = main and _mtime(Path(main)) > min(_mtime(product), _mtime(journey))
        steps.append(_step("discover", "Discover", "stale" if stale else "done",
                           "The main requirement is newer than the discovered data" if stale else detail))
    elif not main:
        steps.append(_step("discover", "Discover", "blocked", "Finish setup first"))
    else:
        steps.append(_step("discover", "Discover", "not_started", detail))

    paths = {t: output_path(client_dir, t) for t in targets}
    built = {t: p for t, p in paths.items() if p.is_file()}
    summaries = {t: metadata_summary(p) for t, p in built.items()}
    review = sum(s["review"] for s in summaries.values())
    unmapped = [t for t, s in summaries.items() if t.filetype.casefold() == SP_STATUS and not s["mapped"]]
    if not targets or not (ib or built):
        steps.append(_step("metadata", "Metadata and mapping", "blocked", "Finish setup first"))
    elif len(built) < len(targets):
        steps.append(_step("metadata", "Metadata and mapping", "not_started", f"{len(built)} of {len(targets)} file(s) built"))
    elif any(s["error"] for s in summaries.values()):
        steps.append(_step("metadata", "Metadata and mapping", "failed", "A metadata file is unreadable; regenerate it"))
    elif ib and any(_mtime(Path(ib)) > _mtime(p) for p in built.values()):
        steps.append(_step("metadata", "Metadata and mapping", "stale", "The inbound requirement is newer than the metadata"))
    elif unmapped:
        steps.append(_step("metadata", "Metadata and mapping", "needs_review",
                           "Not mapped to master data: " + ", ".join(t.label for t in unmapped)))
    elif review:
        steps.append(_step("metadata", "Metadata and mapping", "needs_review", f"{review} mapping(s) to review"))
    else:
        steps.append(_step("metadata", "Metadata and mapping", "done", f"{len(built)} file(s), nothing to review"))

    cases = {t: client_dir / "testcase" / f"{t.label}_validation.txt" for t in targets}
    have = [t for t in targets if cases[t].is_file()]
    if not built:
        steps.append(_step("testcase", "Test cases", "blocked", "Build metadata first"))
    elif len(have) < len(targets):
        steps.append(_step("testcase", "Test cases", "not_started", f"{len(have)} of {len(targets)} file(s) built"))
    elif any(_mtime(paths[t]) > _mtime(cases[t]) for t in have):
        steps.append(_step("testcase", "Test cases", "stale", "Metadata changed after the test cases were built"))
    else:
        steps.append(_step("testcase", "Test cases", "done", f"{len(have)} file(s)"))

    supported = [t for t in targets if t.filetype.casefold() in GENERATED]
    outputs = {
        t: [p for p in (client_dir / "output").glob(f"{t.label}_*.txt") if "_edited_" not in p.name] for t in supported
    }
    ready = [t for t in supported if t in built and (t.filetype.casefold() != SP_STATUS or summaries[t]["mapped"])]
    if not ready:
        steps.append(_step("generate", "Generate", "blocked",
                           "Needs metadata (sp_status also needs mapping)" if supported
                           else "No sp_status, control_totals or inventory file is configured"))
    elif not all(outputs.values()):
        steps.append(_step("generate", "Generate", "not_started",
                           f"{sum(1 for v in outputs.values() if v)} of {len(supported)} file(s) generated"))
    elif any(_mtime(paths[t]) > max(map(_generated_at, outputs[t])) for t in ready):
        steps.append(_step("generate", "Generate", "stale", "Metadata changed after the last generated file"))
    else:
        steps.append(_step("generate", "Generate", "done", f"{sum(map(len, outputs.values()))} output file(s)"))

    for step in steps:
        last = db.one("SELECT * FROM runs WHERE client = ? AND command = ? ORDER BY id DESC LIMIT 1", client, step["key"])
        if not last:
            continue
        if last["status"] in ("queued", "running"):
            step.update(state=last["status"], detail=f"Started by {last['username']}", run_id=last["id"])
        elif last["status"] == "failed" and step["state"] not in ("done",):
            step.update(state="failed", detail="The last run failed. Open it to see why.", run_id=last["id"])

    return {
        "client": client,
        "steps": steps,
        "targets": [
            {
                "product": t.product, "filetype": t.filetype, "pharmcode": t.pharmcode, "sheet": t.sheet,
                "label": t.label, "has_metadata": t in built, "has_testcases": cases[t].is_file(),
                **summaries.get(t, {"fields": 0, "review": 0, "mapped": 0, "error": None}),
            }
            for t in targets
        ],
        "pharmcodes": pharmcodes_of(config),
    }
