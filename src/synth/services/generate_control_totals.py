"""Generate a ``control_totals`` file: shipment and quantity totals per product NDC for the previous month.

The totals are made up from ``product.txt``; they are not counted from the sp_status files, so the two do not
reconcile. No LLM, context file, patient journey or field mapping is used.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from synth.services.context_files import ContextError, _load_with_priority
from synth.services.fieldnames import field_key, missing_role_hint
from synth.services.generate_master import GenerateError
from synth.services.generate_sp_status import _fmt_date, _h, allowed_codes
from synth.services.testcase_rules import parse_datatype

log = logging.getLogger("synth.generate")

__all__ = ["CONTROL_TOTALS", "build", "products_of"]

CONTROL_TOTALS = "control_totals"
ROLES = (
    "periodstartdate", "periodenddate", "productname", "ndcnumber", "totalshipments", "totalquantity", "producttype",
)
MAX_SHIPMENTS = 50
# product.txt transtype (upper case) -> ProductType; other values are written as they are
PRODUCT_TYPES = {"COM": "Com", "BRG": "Bridge", "PAP": "PAP"}


def previous_month(now: datetime) -> tuple[datetime, datetime]:
    """First and last day of the calendar month before ``now``."""
    end = now.replace(day=1) - timedelta(days=1)
    return end.replace(day=1), end


def products_of(client_dir: Path, product: str) -> list[dict[str, str]]:
    """``product.txt`` rows of ``product`` (client file first, else root), one per NDC and transtype."""
    try:
        rows, _, _ = _load_with_priority(client_dir, "product.txt")
    except ContextError as exc:
        raise GenerateError(str(exc)) from exc
    found: dict[tuple[str, str], dict[str, str]] = {}
    for row in rows:
        ndc = row.get("ndc", "")
        if ndc and row.get("product", "").casefold() == product.casefold():
            found.setdefault((ndc, row.get("transtype", "").upper()), row)
    if not found:
        raise GenerateError(
            f"product.txt has no row with an NDC for product '{product}'. Run 'discover -p' or add the product."
        )
    return list(found.values())


def _product_type(transtype: str, attrs: dict[str, Any]) -> str:
    """ProductType for a product.txt transtype, spelled as in the metadata's allowed values when listed there."""
    value = PRODUCT_TYPES.get(transtype.upper(), transtype)
    codes = allowed_codes(attrs)
    match = next((c for c in codes if c.casefold() == value.casefold()), None)
    if codes and match is None:
        log.warning("ProductType '%s' is not in the metadata's allowed values: %s", value, ", ".join(codes))
    return match or value


def _quantity(row: dict[str, str], shipments: int, attrs: dict[str, Any]) -> str:
    """``shipments`` x the product's quantity, with the decimal places of the metadata datatype (default 2)."""
    try:
        each = float(row.get("quantity", ""))
    except ValueError:
        raise GenerateError(f"product.txt row {row.get('id')}: quantity '{row.get('quantity', '')}' is not a number")
    parsed = parse_datatype(attrs.get("datatype"))
    decimals = (parsed[2] or 0) if parsed and parsed[0] == "decimal" else 0 if parsed and parsed[0] == "integer" else 2
    return f"{shipments * each:.{decimals}f}"


def build(
    client_dir: Path, pharmcode: str, product: str, fields: dict[str, dict[str, Any]], now: datetime
) -> tuple[list[str], list[list[str]]]:
    """Header (metadata position order) and one row per product NDC and transtype.

    TotalShipments is derived from the pharmacy, NDC and period, so a rerun in the same month gives the same totals.

    Raises:
        GenerateError: If a required field or the product is missing, or a value cannot be formed.
    """
    header = sorted(fields, key=lambda n: fields[n]["position"])
    names = {field_key(n): n for n in header}
    missing = [r for r in ROLES if r not in names]
    if missing:
        hints = "".join(missing_role_hint(r, header) for r in missing)
        raise GenerateError(f"{CONTROL_TOTALS} needs field(s) {', '.join(map(repr, missing))} in the metadata.{hints}")
    extra = [n for n in header if field_key(n) not in ROLES]
    if extra:
        log.warning("No rule for %s field(s) %s; left blank", CONTROL_TOTALS, ", ".join(extra))

    start, end = previous_month(now)
    rows = []
    for item in products_of(client_dir, product):
        ndc, transtype = item["ndc"], item.get("transtype", "")
        shipments = 1 + _h("control", pharmcode, ndc, transtype.upper(), start.strftime("%Y%m")) % MAX_SHIPMENTS
        values = {
            "periodstartdate": _fmt_date(start, names["periodstartdate"], fields[names["periodstartdate"]]),
            "periodenddate": _fmt_date(end, names["periodenddate"], fields[names["periodenddate"]]),
            "productname": item["product"],
            "ndcnumber": ndc,
            "totalshipments": str(shipments),
            "totalquantity": _quantity(item, shipments, fields[names["totalquantity"]]),
            "producttype": _product_type(transtype, fields[names["producttype"]]),
        }
        row = [values.get(field_key(n), "") for n in header]
        if any("|" in v for v in row):
            raise GenerateError(f"product.txt row {item.get('id')}: a value contains the '|' delimiter")
        rows.append(row)
    log.info("%s: %d row(s) for %s to %s", CONTROL_TOTALS, len(rows), start.date(), end.date())
    return header, rows
