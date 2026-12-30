"""Generate stage 5: computed (non-master) sp_status fields. Rules are documented in docs/generate.md."""
from __future__ import annotations

import hashlib
import logging
import random
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Collection

from synth.services.fieldnames import canon, field_key, missing_role_hint
from synth.services.generate_master import DATE_FORMATS, GenerateError, MasterLookup, Row, RowResolver, populate_field
from synth.services.testcase_rules import parse_datatype

log = logging.getLogger("synth.generate")

SP_STATUS = "sp_status"
SP_PATIENT_ID = "sppatientid"
SP_STATUS_FIELDS = {
    "statusdate", "recordgenerationdate", "hubpatientid", "sptransactionid", "transseq", "hipaaauthdate", "contactname",
    "programname", "programconsentflag", "programconsentdate", "marketingconsentflag", "marketingconsentdate",
}
REFERRAL_LEAD_DAYS = 10
# (status, substatus), upper-cased, that mean medication was shipped; clients may add their own pairs
DEFAULT_SHIPMENTS = frozenset({("ACTIVE", "SHIPMENT")})


def field_index(plan: list) -> dict[str, int]:
    """Internal field key (see fieldnames.field_key) -> column position in the plan."""
    return {field_key(name): i for i, (name, *_) in enumerate(plan)}


def require_roles(idx: dict[str, int], plan: list, roles: tuple[str, ...], purpose: str) -> None:
    """GenerateError naming the missing role(s) and the closest metadata field names."""
    names = [p[0] for p in plan]
    missing = [r for r in roles if r not in idx]
    if missing:
        hints = "".join(missing_role_hint(r, names) for r in missing)
        raise GenerateError(f"sp_status needs field(s) {', '.join(repr(m) for m in missing)} in the metadata to derive {purpose}.{hints}")


def allowed_codes(attrs: dict[str, Any]) -> list[str]:
    """Metadata allowed_values with the description dropped (``"Y - Yes"`` -> ``Y``; ``"New Start"`` unchanged)."""
    return [str(v).split(" - ", 1)[0].strip() for v in attrs.get("allowed_values") or [] if str(v).strip()]
def run_column(filetype: str) -> str:
    """Context column holding the run counter for one filetype (e.g. ``sp_status_run``)."""
    return f"{filetype.casefold()}_run"


def next_run(context: list[Row], filetype: str) -> int:
    """This run's number: highest value of the filetype's run column in the context rows + 1 (missing/blank = 0)."""
    col = run_column(filetype)
    last = 0
    for row in context:
        raw = row.get(col, "").strip()
        if not raw:
            continue
        if not raw.isdigit():
            raise GenerateError(f"Context column '{col}' has non-numeric value '{raw}' (row {row.get('id')})")
        last = max(last, int(raw))
    return last + 1


class TxnSequence:
    """File-wide SpTransactionId sequence: ``<PH>-<RUN>-TRANS-U-<seq>``, seq starting at 1."""

    def __init__(self, pharmcode: str, run: int) -> None:
        """Start a new sequence for ``pharmcode`` and run number ``run``."""
        self._prefix = f"{pharmcode}-{run}-TRANS-U-"
        self._n = 0

    def next(self) -> str:
        """Return the next SpTransactionId."""
        self._n += 1
        return f"{self._prefix}{self._n}"


def assign_transaction_ids(rows: list[list[str]], plan: list, seq: TxnSequence) -> None:
    """Sort ``rows`` in place by StatusDate ascending (stable), then number SpTransactionId 1..N in that order.

    No-op when the metadata has no SpTransactionId field.
    """
    idx = field_index(plan)
    if "sptransactionid" not in idx:
        return
    require_roles(idx, plan, ("statusdate",), "SpTransactionId order")
    sd, tx = idx["statusdate"], idx["sptransactionid"]
    fmt = str(plan[sd][1].get("dataformat") or "").strip().lower()
    if fmt not in DATE_FORMATS:
        raise GenerateError(f"Field '{plan[sd][0]}': metadata dataformat '{fmt}' is not a supported date format")
    rows.sort(key=lambda r: datetime.strptime(r[sd], DATE_FORMATS[fmt]))
    for row in rows:
        row[tx] = seq.next()

def _fmt_date(dt: datetime, name: str, attrs: dict[str, Any]) -> str:
    """Format ``dt`` in the field's metadata dataformat; GenerateError if that format is not a supported date format."""
    fmt = str(attrs.get("dataformat") or "").strip().lower()
    if fmt not in DATE_FORMATS:
        raise GenerateError(f"Field '{name}': metadata dataformat '{fmt}' is not a supported date format")
    return dt.strftime(DATE_FORMATS[fmt])


def sp_patient_id(code: str, ctx: Row) -> str:
    """``<pharmcode>_PAT_<patient_id>`` for a context row; GenerateError if the row has no patient_id."""
    pat = ctx.get("patient_id", "")
    if not pat:
        raise GenerateError(f"Context row {ctx.get('id')} has no patient_id")
    return f"{code}_PAT_{pat}"

def pad_zip(name: str, value: str) -> str:
    """Left-pad a non-blank value of a zip field (name contains 'zip') to 5 digits; other fields are unchanged."""
    return value.zfill(5) if "zip" in canon(name) and value else value


CARRIERS = ("DHL", "UPS", "FEDEX", "USPS")
_ALNUM = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def _h(*parts: str) -> int:
    """Deterministic integer from the parts (no random state, stable across runs)."""
    return int(hashlib.sha256("|".join(parts).encode()).hexdigest(), 16)


def _digits(n: int, length: int) -> str:
    """Last ``length`` digits of ``n``, zero-padded to ``length``."""
    return str(n % 10**length).zfill(length)


def _tracking(carrier: str, seed: int) -> str:
    """Deterministic tracking number in the carrier's format (UPS: 1Z + 16 alphanumerics, others: digits)."""
    if carrier == "UPS":
        return "1Z" + "".join(_ALNUM[(seed >> (5 * i)) % 36] for i in range(16))
    return _digits(seed, {"FEDEX": 12, "USPS": 22, "DHL": 10}[carrier])


def apply_shipment_details(
    rows: list[list[str]], plan: list, ctx: Row, shipments: Collection[tuple[str, str]] = DEFAULT_SHIPMENTS
) -> None:
    """Set MaterialsSent, ShipDate, productLot, shipCarrier, shipTrackingNum on one patient's rows (after StatusDate).

    Shipment rows (``shipments`` pairs): all five. ACTIVE/MATERIALS: MaterialsSent and ShipDate only. Other rows stay blank.
    ShipDate = the row's StatusDate in ShipDate's metadata dataformat. Lot = f(NDC, ship month); carrier = f(patient),
    tracking = carrier-specific format, unique per shipment.
    """
    idx = field_index(plan)
    targets = {k: idx.get(k) for k in ("materialssent", "shipdate", "productlot", "shipcarrier", "shiptrackingnum", "shiptolocation")}
    if all(v is None for v in targets.values()):
        return
    require_roles(idx, plan, ("statuscode", "substatus", "statusdate"), "shipment fields")
    sc, ss, sd = idx["statuscode"], idx["substatus"], idx["statusdate"]
    nd = idx.get("ndcnumber")
    sd_fmt = str(plan[sd][1].get("dataformat") or "").strip().lower()
    if sd_fmt not in DATE_FORMATS:
        raise GenerateError(f"Field '{plan[sd][0]}': metadata dataformat '{sd_fmt}' is not a supported date format")
    patient = ctx.get("patient_id", "")
    carrier = CARRIERS[_h("carrier", patient) % len(CARRIERS)]
    shipment = 0
    for row in rows:
        pair = (row[sc].upper(), row[ss].upper())
        if pair not in shipments and pair != ("ACTIVE", "MATERIALS"):
            continue
        shipped = datetime.strptime(row[sd], DATE_FORMATS[sd_fmt])
        if targets["materialssent"] is not None:
            row[targets["materialssent"]] = "Y"
        if targets["shipdate"] is not None:
            i = targets["shipdate"]
            row[i] = _fmt_date(shipped, plan[i][0], plan[i][1])
        if targets["shiptolocation"] is not None:
            codes = allowed_codes(plan[targets["shiptolocation"]][1])
            row[targets["shiptolocation"]] = next((c for c in codes if c.casefold() == "home"), "Home")
        if pair not in shipments:
            continue
        shipment += 1
        if targets["productlot"] is not None:
            ndc = row[nd] if nd is not None else ""
            row[targets["productlot"]] = "LT" + _digits(_h("lot", ndc, shipped.strftime("%Y%m")), 6)
        if targets["shipcarrier"] is not None:
            row[targets["shipcarrier"]] = carrier
        if targets["shiptrackingnum"] is not None:
            row[targets["shiptrackingnum"]] = _tracking(carrier, _h("trk", patient, str(shipment)))

RX_REFILLS = 11
DAW_DEFAULT = "0"


def apply_rxdetails(
    rows: list[list[str]], plan: list, ctx: Row, code: str,
    shipment_pairs: Collection[tuple[str, str]] = DEFAULT_SHIPMENTS,
) -> None:
    """Set RxDate, RxNumber, RxRefills, RxFill, RefillRemaining, DAW on one patient's rows (after StatusDate).

    RxDate (DENIED/ACTIVE rows) = min StatusDate over all rows with the same NDC. RxNumber/RxRefills/RxFill/RefillRemaining
    on ACTIVE rows only; RxFill = number of shipment rows before the row. DAW = 0 on every row.
    """
    idx = field_index(plan)
    t = {k: idx.get(k) for k in ("rxdate", "rxnumber", "rxrefills", "rxfill", "refillremaining", "daw")}
    if all(v is None for v in t.values()):
        return
    if t["daw"] is not None:
        for row in rows:
            row[t["daw"]] = DAW_DEFAULT
    if all(t[k] is None for k in ("rxdate", "rxnumber", "rxrefills", "rxfill", "refillremaining")):
        return
    require_roles(idx, plan, ("statuscode", "substatus", "statusdate", "ndcnumber"), "Rx fields")
    sc, ss, sd, nd = idx["statuscode"], idx["substatus"], idx["statusdate"], idx["ndcnumber"]
    sd_fmt = str(plan[sd][1].get("dataformat") or "").strip().lower()
    if sd_fmt not in DATE_FORMATS:
        raise GenerateError(f"Field '{plan[sd][0]}': metadata dataformat '{sd_fmt}' is not a supported date format")
    first: dict[str, datetime] = {}
    for row in rows:
        if row[nd]:
            d = datetime.strptime(row[sd], DATE_FORMATS[sd_fmt])
            first[row[nd]] = min(d, first.get(row[nd], d))
    rx_date: dict[str, str] = {}
    rx_number: dict[str, str] = {}
    for seq, (ndc, d) in enumerate(first.items(), 1):  # Rx index per patient+NDC, in order of first appearance
        i = t["rxdate"]
        rx_date[ndc] = _fmt_date(d, plan[i][0], plan[i][1]) if i is not None else d.strftime("%Y%m%d")
        rx_number[ndc] = f"{code}_RX_{ctx.get('patient_id', '')}_{rx_date[ndc]}_{seq}"
    shipments = 0
    for row in rows:
        status, sub, ndc = row[sc].upper(), row[ss].upper(), row[nd]
        if ndc and status in ("DENIED", "ACTIVE") and t["rxdate"] is not None:
            row[t["rxdate"]] = rx_date[ndc]
        if ndc and status == "ACTIVE":
            if t["rxnumber"] is not None:
                row[t["rxnumber"]] = rx_number[ndc]
            if t["rxrefills"] is not None:
                row[t["rxrefills"]] = str(RX_REFILLS)
            if t["rxfill"] is not None:
                row[t["rxfill"]] = str(shipments)
            if t["refillremaining"] is not None:
                row[t["refillremaining"]] = str(RX_REFILLS - shipments)
        if (status, sub) in shipment_pairs:
            shipments += 1
def fill_status_dates(
    rows: list[list[str]], plan: list, now: datetime, shipments: Collection[tuple[str, str]] = DEFAULT_SHIPMENTS
) -> None:
    """Set StatusDate on one patient's rows (ordered by SpTransactionId, last = latest).

    Latest row gets ``now``; going backwards, a shipment row is DaySupply days before the next row,
    any other row 1 day before the next row.
    """
    idx = field_index(plan)
    require_roles(idx, plan, ("statusdate", "statuscode", "substatus", "daysupply"), "StatusDate")
    sd, sc, ss, ds = idx["statusdate"], idx["statuscode"], idx["substatus"], idx["daysupply"]
    name, attrs = plan[sd][0], plan[sd][1]
    current = now
    rows[-1][sd] = _fmt_date(current, name, attrs)
    for i in range(len(rows) - 2, -1, -1):
        row = rows[i]
        if (row[sc].upper(), row[ss].upper()) in shipments:
            try:
                days = int(row[ds])
            except ValueError:
                raise GenerateError(f"Field 'DaySupply' is '{row[ds]}' on a shipment row; cannot derive StatusDate")
        else:
            days = 1
        current = current - timedelta(days=days)
        row[sd] = _fmt_date(current, name, attrs)


def _journey_steps(journey: list[Row], category: str, code: str, expected_first: str) -> list[Row]:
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


def apply_context(
    plan: list,
    context: list[Row],
    journey: list[Row],
    lookup: MasterLookup,
    context_path: Path,
    code: str,
    instances: dict[str, Any],
) -> list[tuple[Row, list[list[str]]]]:
    """Fill patient, prescriber, payer, product, dxcode, account, caregiver, statuscode and substatus fields.

    One row per patient_journey step of each context row's scenario, values from the map file's master_field
    (ids from the context row). Fields the old code computed (SP_STATUS_FIELDS, spPatientId) stay blank here;
    StatusDate is filled by ``apply_statusdate``.

    Returns:
        ``(context row, its rows in journey order)`` per context row.
    """
    result: list[tuple[Row, list[list[str]]]] = []
    for ctx in context:
        steps = _journey_steps(journey, ctx.get("scenario_code", ""), code, ctx.get("scenarios_sequence", ""))
        resolve = RowResolver(lookup, ctx, instances, context_path)
        log.debug(
            "Context row %s: patient=%s scenario=%s -> %d journey step(s)",
            ctx.get("id"), ctx.get("patient_id"), ctx.get("scenario_code"), len(steps),
        )
        rows: list[list[str]] = []
        for step in steps:
            values = []
            for name, attrs, entity, column in plan:
                if field_key(name) in SP_STATUS_FIELDS or field_key(name) == SP_PATIENT_ID:
                    values.append("")
                    continue
                value = pad_zip(name, populate_field(name, attrs, entity, column, resolve, ctx, step))
                if "|" in value or "\n" in value:
                    raise GenerateError(f"Field '{name}': value {value!r} contains a delimiter or newline")
                values.append(value)
            rows.append(values)
        result.append((ctx, rows))
    return result


def apply_statusdate(
    rows: list[list[str]], plan: list, now: datetime, shipments: Collection[tuple[str, str]] = DEFAULT_SHIPMENTS
) -> None:
    """Set StatusDate on one patient's rows (journey order, last = latest): ``now`` on the last row, then back in time."""
    fill_status_dates(rows, plan, now, shipments)


AMOUNT_KEYS = {"patcopay", "copayassistamount", "copaytotalusedtodate", "copaytotalremaining", "patientfinaloop"}


def apply_dates(rows: list[list[str]], plan: list, now: datetime) -> None:
    """Set Rec_Date, Referral_Date and HIPAA_Auth_Date on one patient's rows (run after apply_rxdetails).

    Rec_Date = ``now``; Referral_Date = earliest non-blank RxDate minus 10 days (skipped without RxDate values);
    HIPAA_Auth_Date = 1 January of the current year. Each is skipped when absent from the metadata.
    """
    idx = field_index(plan)
    for key, dt in (("recordgenerationdate", now), ("hipaaauthdate", now.replace(month=1, day=1))):
        if key in idx:
            i = idx[key]
            value = _fmt_date(dt, plan[i][0], plan[i][1])
            for row in rows:
                row[i] = value
    if "referraldate" in idx and "rxdate" in idx:
        rx = idx["rxdate"]
        fmt = str(plan[rx][1].get("dataformat") or "").strip().lower()
        if fmt not in DATE_FORMATS:
            raise GenerateError(f"Field '{plan[rx][0]}': metadata dataformat '{fmt}' is not a supported date format")
        dates = [datetime.strptime(r[rx], DATE_FORMATS[fmt]) for r in rows if r[rx]]
        if dates:
            i = idx["referraldate"]
            value = _fmt_date(min(dates) - timedelta(days=REFERRAL_LEAD_DAYS), plan[i][0], plan[i][1])
            for row in rows:
                row[i] = value


def _random_amount(attrs: dict[str, Any]) -> str:
    """Random amount fitting the dataformat (``#####.##``) and the datatype's ``decimal(p,s)``."""
    fmt = str(attrs.get("dataformat") or "").strip()
    int_part, _, dec_part = fmt.partition(".")
    int_digits = min(int_part.count("#") or 5, 4)
    decimals = dec_part.count("#") if "." in fmt else 2
    parsed = parse_datatype(attrs.get("datatype"))
    if parsed and parsed[0] == "decimal" and parsed[1] is not None:
        scale = parsed[2] or 0
        int_digits, decimals = min(int_digits, max(parsed[1] - scale, 0)), min(decimals, scale)
    top = 10 ** int_digits - 10 ** -decimals
    return f"{random.uniform(min(1, top / 2), top):.{decimals}f}"


def apply_misc(rows: list[list[str]], plan: list) -> None:
    """Set Transaction_Sequence_No (0), Program_Name (= Product_Name) and random amount fields on one patient's rows.

    Amount fields are those with a ``decimal`` datatype or a known amount key; values follow the metadata dataformat.
    """
    idx = field_index(plan)
    if "transseq" in idx:
        for row in rows:
            row[idx["transseq"]] = "0"
    if "programname" in idx and "productname" in idx:
        for row in rows:
            row[idx["programname"]] = row[idx["productname"]]
    amounts = [
        i for i, (name, attrs, *_) in enumerate(plan)
        if str(attrs.get("datatype") or "").strip().lower().startswith("decimal") or field_key(name) in AMOUNT_KEYS
    ]
    for row in rows:
        for i in amounts:
            row[i] = _random_amount(plan[i][1])


def apply_id(
    patients: list[tuple[Row, list[list[str]]]], plan: list, code: str, seq: TxnSequence,
) -> list[list[str]]:
    """Set spPatientId per patient and SpTransactionId file-wide (run after StatusDate).

    Returns:
        All rows, sorted by StatusDate ascending (stable) when the metadata has SpTransactionId, else in
        context/journey order. This is the order the file is written in.
    """
    idx = field_index(plan)
    require_roles(idx, plan, ("sppatientid",), "spPatientId")
    pid = idx["sppatientid"]
    rows: list[list[str]] = []
    for ctx, patient_rows in patients:
        value = sp_patient_id(code, ctx)
        for row in patient_rows:
            row[pid] = value
        rows.extend(patient_rows)
    assign_transaction_ids(rows, plan, seq)
    return rows
