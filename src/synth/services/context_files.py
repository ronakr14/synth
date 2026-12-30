"""Context files: per-pharmcode scenario rows with reproducible random master-data ids."""
from __future__ import annotations

import logging
import os
import random
from pathlib import Path

from synth.services.discover import DiscoverError, load_config

ROOT_MASTER_DIR = Path("master_files") / "master_data"
CONTEXT_HEADER = (
    "id|pharmcode|patient_id|sequence|scenario_code|scenarios_sequence|prescriber_id|"
    "pharm_id|payer_id_1|payer_id_2|payer_id_3|dxcode_1|dxcode_2|caregiver_id|product_id"
)
SEQUENCE = "0"
PAYER_2_BLANK = 0.75
PAYER_3_BLANK = 0.50
DX_2_BLANK = 0.75
CAREGIVER_COL = 13
CLIENT_PREFIX = "0-"  # id comes from clients/<name>/master_data
ROOT_PREFIX = "1-"  # id comes from master_files/master_data

log = logging.getLogger("synth.context_files")

Row = dict[str, str]


class ContextError(Exception):
    """User-facing failure; message is shown on the console and logged."""


def _read_table(path: Path) -> list[Row]:
    """Read a pipe-delimited file with a header into a list of dicts (blank lines skipped)."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise ContextError(f"Cannot read {path}: {exc}") from exc
    if not lines:
        return []
    header = [h.strip() for h in lines[0].split("|")]
    rows = []
    for line in lines[1:]:
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("|")]
        parts += [""] * (len(header) - len(parts))
        rows.append(dict(zip(header, parts)))
    return rows


def _load_with_priority(client_dir: Path, name: str) -> tuple[list[Row], list[Row], str]:
    """Return (preferred rows, root rows, id prefix): client rows when it has data, else root rows."""
    client_file = client_dir / "master_data" / name
    root_file = ROOT_MASTER_DIR / name
    root_rows = _read_table(root_file) if root_file.is_file() else []
    client_rows = _read_table(client_file) if client_file.is_file() else []
    if client_rows:
        log.info("%s: using client file %s", name, client_file)
        return client_rows, root_rows, CLIENT_PREFIX
    log.info("%s: client file missing or empty; using %s", name, root_file)
    return root_rows, root_rows, ROOT_PREFIX


def _ids(rows: list[Row], name: str, minimum: int = 1, prefix: str = "") -> list[str]:
    """Distinct non-blank ``id`` values (with ``prefix``) in file order; ContextError if fewer than ``minimum``."""
    ids = list(dict.fromkeys(f"{prefix}{r['id']}" for r in rows if r.get("id")))
    if len(ids) < minimum:
        raise ContextError(f"{name} has {len(ids)} usable row(s) in client and root master data; need at least {minimum}")
    return ids


def _load_pharmcodes(client_dir: Path) -> list[str]:
    """Upper-cased, de-duplicated ``sp_pharmcodes`` from config.yaml; ContextError if missing or malformed."""
    try:
        config = load_config(client_dir)
    except DiscoverError as exc:
        raise ContextError(str(exc)) from exc
    raw = config.get("sp_pharmcodes")
    if not isinstance(raw, list) or not raw or not all(isinstance(s, str) and s.strip() for s in raw):
        raise ContextError("config.yaml: 'sp_pharmcodes' must be a non-empty list of pharmacy codes")
    return list(dict.fromkeys(s.strip().upper() for s in raw))


def _scenarios_for(journey: list[Row], code: str) -> list[tuple[str, int]]:
    """Distinct categories with a journey row for ``code`` or ALL, with their lowest journey id.

    Returns:
        (category, lowest id) pairs ordered by lowest id.
    """
    lowest: dict[str, int] = {}
    for row in journey:
        if row.get("pharmcode", "").upper() not in ("ALL", code):
            continue
        category = row.get("category", "")
        try:
            jid = int(row["id"])
        except (KeyError, ValueError):
            continue
        if category and (category not in lowest or jid < lowest[category]):
            lowest[category] = jid
    return sorted(lowest.items(), key=lambda kv: kv[1])


def _accounts_for(code: str, client: list[Row], root: list[Row]) -> list[str]:
    """Prefixed account ids for ``code``: client rows first, then root; error when neither has any."""
    for rows, prefix in ((client, CLIENT_PREFIX), (root, ROOT_PREFIX)):
        ids = list(
            dict.fromkeys(f"{prefix}{r['id']}" for r in rows if r.get("code", "").upper() == code and r.get("id"))
        )
        if ids:
            return ids
    raise ContextError(f"No accounts with code '{code}' in client or root accounts.txt; cannot fill pharm_id")


def _build_rows(
    code: str,
    scenarios: list[tuple[str, int]],
    patient_pool: list[str],
    pools: dict[str, list[str]],
    rng: random.Random,
) -> list[str]:
    """Build the data lines for one pharmcode. All draws are made even when a value ends up blank."""
    patients = rng.sample(patient_pool, len(scenarios))
    fields_list = []
    for i, ((category, seq), patient) in enumerate(zip(scenarios, patients), start=1):
        prescriber = rng.choice(pools["prescriber"])
        pharm = rng.choice(pools["accounts"])
        payer_1, payer_2, payer_3 = rng.sample(pools["payer"], 3)
        skip_payer_2 = rng.random() < PAYER_2_BLANK
        skip_payer_3 = rng.random() < PAYER_3_BLANK
        dx_1, dx_2 = rng.sample(pools["dxcode"], 2)
        skip_dx_2 = rng.random() < DX_2_BLANK
        product = rng.choice(pools["product"])

        payer_2_out = "" if skip_payer_2 else payer_2
        payer_3_out = "" if (skip_payer_2 or skip_payer_3) else payer_3
        fields_list.append(
            [
                str(i), code, patient, SEQUENCE, category, str(seq), prescriber, pharm,
                payer_1, payer_2_out, payer_3_out, dx_1, "" if skip_dx_2 else dx_2, "", product,
            ]
        )
    # Caregivers are drawn after all per-row draws so the other columns stay identical to earlier runs.
    lines = []
    # No repeats until every caregiver is used once; then the pool is drawn again.
    pool, caregivers = pools["caregiver"], []
    while len(caregivers) < len(fields_list):
        caregivers += rng.sample(pool, min(len(pool), len(fields_list) - len(caregivers)))
    for fields, caregiver in zip(fields_list, caregivers):
        fields[CAREGIVER_COL] = caregiver
        lines.append("|".join(fields))
    return lines


def _write_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a temp file so a failure never leaves a partial file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def run_context_files(
    client: str, client_dir: Path, force: bool = False, codes: list[str] | None = None,
) -> list[Path]:
    """Create ``context/<pharmcode>_context.txt`` for every pharmcode in ``codes`` (default: ``sp_pharmcodes``).

    One row per journey scenario (category) valid for the pharmcode, with a unique random patient and
    ids drawn from the prescriber, accounts, payer, dxcode and product master files (client file first,
    then root). Output is reproducible: each file is seeded with ``"<client>:<pharmcode>"``.
    Existing files are skipped unless ``force``. Nothing is written unless every file can be built.

    Returns:
        Paths of the files written.

    Raises:
        ContextError: On bad config, unreadable inputs, or master data too small for the request.
    """
    pharmcodes = codes or _load_pharmcodes(client_dir)
    context_dir = client_dir / "context"
    todo = [c for c in pharmcodes if force or not (context_dir / f"{c}_context.txt").exists()]
    for code in pharmcodes:
        if code not in todo:
            log.info("Skipping %s (exists; use --force to regenerate)", context_dir / f"{code}_context.txt")
    if not todo:
        log.info("All %d context file(s) already exist; nothing to do (use --force to regenerate)", len(pharmcodes))
        return []
    log.info("Generating context for pharmcode(s): %s (force=%s)", ", ".join(todo), force)

    journey, _, _ = _load_with_priority(client_dir, "patient_journey.txt")
    if not journey:
        raise ContextError("patient_journey.txt has no rows in client or root master data")
    patient_pool = _ids(_read_table(ROOT_MASTER_DIR / "patients.txt"), "patients.txt", prefix=ROOT_PREFIX)

    def pool(name: str, minimum: int = 1) -> list[str]:
        """Prefixed ids of a master file (client rows first, else root); needs at least ``minimum``."""
        rows, _, prefix = _load_with_priority(client_dir, name)
        return _ids(rows, name, minimum, prefix)

    pools = {
        "prescriber": pool("prescriber.txt"),
        "payer": pool("payer.txt", 3),
        "dxcode": pool("dxcode.txt", 2),
        "product": pool("product.txt"),
        "caregiver": pool("caregiver.txt"),
    }
    log.info("Master id pools: %s", ", ".join(f"{k}={len(v)}" for k, v in pools.items()))
    accounts_client_file = client_dir / "master_data" / "accounts.txt"
    accounts_client = _read_table(accounts_client_file) if accounts_client_file.is_file() else []
    accounts_root_file = ROOT_MASTER_DIR / "accounts.txt"
    accounts_root = _read_table(accounts_root_file) if accounts_root_file.is_file() else []

    built: dict[str, str] = {}
    for code in todo:
        scenarios = _scenarios_for(journey, code)
        if not scenarios:
            raise ContextError(f"No journey scenarios for pharmcode '{code}' (pharmcode column ALL or {code})")
        if len(patient_pool) < len(scenarios):
            raise ContextError(f"Only {len(patient_pool)} patients in patients.txt but {len(scenarios)} needed for {code}")
        code_pools = {**pools, "accounts": _accounts_for(code, accounts_client, accounts_root)}
        rng = random.Random(f"{client}:{code}")  # str seed is hashed deterministically
        lines = _build_rows(code, scenarios, patient_pool, code_pools, rng)
        built[code] = "\n".join([CONTEXT_HEADER, *lines]) + "\n"
        log.info(
            "%s: %d scenario(s) (%s), %d account(s) for pharm_id, seed=%r",
            code, len(lines), ", ".join(c for c, _ in scenarios), len(code_pools["accounts"]), f"{client}:{code}",
        )

    context_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for code, text in built.items():
        target = context_dir / f"{code}_context.txt"
        _write_atomic(target, text)
        log.info("Wrote %s (%d row(s))", target, built[code].count("\n") - 1)
        written.append(target)
    return written
