"""Generate stage 5: computed (non-master) sp_status fields. Rules are documented in docs/generate.md."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Any, Callable

from synth.services.generate_master import DATE_FORMATS, GenerateError, Row

SP_STATUS = "sp_status"
SP_PATIENT_ID = "sppatientid"
SP_STATUS_FIELDS = {"statusdate", "recordgenerationdate", "hubpatientid", "sptransactionid", "transseq", "hipaaauthdate", "contactname"}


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


def sp_status_value(
    key: str, name: str, attrs: dict[str, Any], ctx: Row, now: datetime, txn: str,
    master_row: Callable[[str, str], Row | None],
) -> str:
    """Computed (non-master) values for sp_status fields."""
    if key == "recordgenerationdate":
        return _fmt_date(now, name, attrs)
    if key == "statusdate":
        return ""  # filled per patient once all rows are known (see fill_status_dates)
    if key == "sptransactionid":
        return txn
    if key == "transseq":
        return "0"
    if key == "hubpatientid":
        patient = master_row("patients", name)
        if patient and patient.get("source", "").strip().casefold() == "hub":
            return f"HUB_PAT_{ctx.get('patient_id', '')}"
        return ""
    if key == "hipaaauthdate":
        patient = master_row("patients", name)
        if patient and patient.get("hipaa", "").strip().upper() == "Y":
            return _fmt_date(now.replace(month=1, day=1), name, attrs)
        return ""
    if key == "contactname":
        prescriber = master_row("prescriber", name)
        return prescriber.get("fname", "") if prescriber else ""
    raise GenerateError(f"Unhandled sp_status field '{name}'")


def pad_zip(name: str, value: str) -> str:
    """Left-pad a non-blank value of a zip field (name contains 'zip') to 5 digits; other fields are unchanged."""
    return value.zfill(5) if "zip" in name.casefold() and value else value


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


def fill_shipment_fields(rows: list[list[str]], plan: list, ctx: Row) -> None:
    """Set MaterialsSent, ShipDate, productLot, shipCarrier, shipTrackingNum on one patient's rows (after StatusDate).

    ACTIVE/SHIPMENT: all five. ACTIVE/MATERIALS: MaterialsSent and ShipDate only. Other rows stay blank.
    ShipDate = the row's StatusDate in ShipDate's metadata dataformat. Lot = f(NDC, ship month); carrier = f(patient),
    tracking = carrier-specific format, unique per shipment.
    """
    idx = {name.casefold(): i for i, (name, *_) in enumerate(plan)}
    targets = {k: idx.get(k) for k in ("materialssent", "shipdate", "productlot", "shipcarrier", "shiptrackingnum")}
    if all(v is None for v in targets.values()):
        return
    for needed in ("statuscode", "substatus", "statusdate"):
        if needed not in idx:
            raise GenerateError(f"sp_status needs field '{needed}' in the metadata to derive shipment fields")
    sc, ss, sd = idx["statuscode"], idx["substatus"], idx["statusdate"]
    nd = idx.get("ndcnumber")
    sd_fmt = str(plan[sd][1].get("dataformat") or "").strip().lower()
    if sd_fmt not in DATE_FORMATS:
        raise GenerateError(f"Field '{plan[sd][0]}': metadata dataformat '{sd_fmt}' is not a supported date format")
    patient = ctx.get("patient_id", "")
    carrier = CARRIERS[_h("carrier", patient) % len(CARRIERS)]
    shipment = 0
    for row in rows:
        if row[sc].upper() != "ACTIVE" or row[ss].upper() not in ("SHIPMENT", "MATERIALS"):
            continue
        shipped = datetime.strptime(row[sd], DATE_FORMATS[sd_fmt])
        if targets["materialssent"] is not None:
            row[targets["materialssent"]] = "Y"
        if targets["shipdate"] is not None:
            i = targets["shipdate"]
            row[i] = _fmt_date(shipped, plan[i][0], plan[i][1])
        if row[ss].upper() != "SHIPMENT":
            continue
        shipment += 1
        if targets["productlot"] is not None:
            ndc = row[nd] if nd is not None else ""
            row[targets["productlot"]] = "LT" + _digits(_h("lot", ndc, shipped.strftime("%Y%m")), 6)
        if targets["shipcarrier"] is not None:
            row[targets["shipcarrier"]] = carrier
        if targets["shiptrackingnum"] is not None:
            row[targets["shiptrackingnum"]] = _tracking(carrier, _h("trk", patient, str(shipment)))


PA_TEXTS = ("Prior authorization required", "Step therapy required", "No PA required")
AMOUNT_FIELDS = ("planpaidamt", "patcopay", "copayassistamount", "othpayeramt")
SLOTS = ("primary", "secondary", "tertiary")


def fill_payer_claim_fields(rows: list[list[str]], plan: list, ctx: Row) -> None:
    """Set Medicare, PARequirements, <slot>_PBM_PlanID, amount fields and Dosage on one patient's rows.

    Medicare: ACTIVE rows, Y if any payer type is Medicare else N. PARequirements: text picked by primary payer.
    PlanID: (BIN+PCN+GroupId+spPatientId)[:10] per slot. Amounts: ACTIVE rows, 100.00-999.99. Dosage: ACTIVE/SHIPMENT, 1-5x per week.
    """
    idx = {name.casefold(): i for i, (name, *_) in enumerate(plan)}
    for needed in ("statuscode", "substatus", "sppatientid"):
        if needed not in idx:
            raise GenerateError(f"sp_status needs field '{needed}' in the metadata to derive payer/claim fields")
    sc, ss, sp = idx["statuscode"], idx["substatus"], idx["sppatientid"]
    patient = ctx.get("patient_id", "")
    dosage = f"{1 + _h('dosage', patient) % 5}x per week"
    for n, row in enumerate(rows):
        status, sub = row[sc].upper(), row[ss].upper()
        active = status == "ACTIVE"
        if "medicare" in idx and active:
            types = [row[idx[f"{s}_payertype"]] for s in SLOTS if f"{s}_payertype" in idx]
            row[idx["medicare"]] = "Y" if any(t.strip().casefold() == "medicare" for t in types) else "N"
        if "parequirements" in idx and f"primary_payername" in idx and row[idx["primary_payername"]]:
            key = row[idx["primary_payername"]] + "|" + (row[idx["primary_payertype"]] if "primary_payertype" in idx else "")
            row[idx["parequirements"]] = PA_TEXTS[_h("pa", key) % len(PA_TEXTS)]
        for s in SLOTS:
            parts = [idx.get(f"{s}_pbm_{p}") for p in ("bin", "pcn", "groupid")]
            if f"{s}_pbm_planid" in idx and all(p is not None for p in parts):
                vals = [row[p] for p in parts]
                if any(vals):
                    row[idx[f"{s}_pbm_planid"]] = ("".join(vals) + row[sp])[:10]
        if active:
            for f in AMOUNT_FIELDS:
                if f in idx:
                    cents = 10000 + _h("amt", patient, str(n), f) % 89990
                    row[idx[f]] = f"{cents // 100}.{cents % 100:02d}"
        if "dosage" in idx and active and sub == "SHIPMENT":
            row[idx["dosage"]] = dosage


XFER_SUBSTATUSES = ("TRANSFER_SP", "TRANSFER_HUB")


def fill_xfer_pharm(rows: list[list[str]], plan: list, ctx: Row, own_name: str, candidates: list[str]) -> None:
    """XferPharmName = receiving pharmacy: blank except on TRANSFER_SP / TRANSFER_HUB rows, where a pharmacy
    other than the patient's own is picked deterministically per patient."""
    idx = {name.casefold(): i for i, (name, *_) in enumerate(plan)}
    if "xferpharmname" not in idx:
        return
    if "substatus" not in idx:
        raise GenerateError("sp_status needs field 'substatus' in the metadata to derive XferPharmName")
    xf, ss = idx["xferpharmname"], idx["substatus"]
    others = sorted(n for n in candidates if n.casefold() != own_name.strip().casefold())
    receiving = ""
    for row in rows:
        row[xf] = ""
        if row[ss].upper() in XFER_SUBSTATUSES:
            if not others:
                raise GenerateError("No pharmacy other than the patient's own in accounts master data for XferPharmName")
            receiving = receiving or others[_h("xfer", ctx.get("patient_id", "")) % len(others)]
            row[xf] = receiving


RX_REFILLS = 11
DAW_DEFAULT = "0"


def fill_rx_fields(rows: list[list[str]], plan: list, ctx: Row, code: str) -> None:
    """Set RxDate, RxNumber, RxRefills, RxFill, RefillRemaining, DAW on one patient's rows (after StatusDate).

    RxDate (DENIED/ACTIVE rows) = min StatusDate over all rows with the same NDC. RxNumber/RxRefills/RxFill/RefillRemaining
    on ACTIVE rows only; RxFill = number of ACTIVE/SHIPMENT rows before the row. DAW = 0 on every row.
    """
    idx = {name.casefold(): i for i, (name, *_) in enumerate(plan)}
    t = {k: idx.get(k) for k in ("rxdate", "rxnumber", "rxrefills", "rxfill", "refillremaining", "daw")}
    if all(v is None for v in t.values()):
        return
    if t["daw"] is not None:
        for row in rows:
            row[t["daw"]] = DAW_DEFAULT
    if all(t[k] is None for k in ("rxdate", "rxnumber", "rxrefills", "rxfill", "refillremaining")):
        return
    for needed in ("statuscode", "substatus", "statusdate", "ndcnumber"):
        if needed not in idx:
            raise GenerateError(f"sp_status needs field '{needed}' in the metadata to derive Rx fields")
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
        if status == "ACTIVE" and sub == "SHIPMENT":
            shipments += 1


def fill_status_dates(rows: list[list[str]], plan: list, now: datetime) -> None:
    """Set StatusDate on one patient's rows (ordered by SpTransactionId, last = latest).

    Latest row gets ``now``; going backwards, an ACTIVE/SHIPMENT row is DaySupply days before the next row,
    any other row 1 day before the next row.
    """
    idx = {name.casefold(): i for i, (name, *_) in enumerate(plan)}
    for needed in ("statusdate", "statuscode", "substatus", "daysupply"):
        if needed not in idx:
            raise GenerateError(f"sp_status needs field '{needed}' in the metadata to derive StatusDate")
    sd, sc, ss, ds = idx["statusdate"], idx["statuscode"], idx["substatus"], idx["daysupply"]
    name, attrs = plan[sd][0], plan[sd][1]
    current = now
    rows[-1][sd] = _fmt_date(current, name, attrs)
    for i in range(len(rows) - 2, -1, -1):
        row = rows[i]
        if row[sc].upper() == "ACTIVE" and row[ss].upper() == "SHIPMENT":
            try:
                days = int(row[ds])
            except ValueError:
                raise GenerateError(f"Field 'DaySupply' is '{row[ds]}' on an ACTIVE/SHIPMENT row; cannot derive StatusDate")
        else:
            days = 1
        current = current - timedelta(days=days)
        row[sd] = _fmt_date(current, name, attrs)
