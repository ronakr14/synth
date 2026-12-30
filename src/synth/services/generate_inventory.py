"""Generate an ``inventory`` file: one day of stock per pharmacy location and product NDC.

Locations come from ``accounts.txt`` and products from ``product.txt``; the quantities are made up. No LLM, context
file, patient journey or field mapping is used.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from synth.services.context_files import ContextError, _load_with_priority
from synth.services.fieldnames import field_key, missing_role_hint
from synth.services.generate_control_totals import products_of
from synth.services.generate_master import GenerateError
from synth.services.generate_sp_status import _fmt_date, _h

log = logging.getLogger("synth.generate")

__all__ = ["INVENTORY", "build"]

INVENTORY = "inventory"
ROLES = (
    "startdate", "enddate", "vendorname", "pharmcode", "fulfillmentcentername", "fulfillmentcenternumber",
    "fulfillmentcenteridentifier", "pharmacyaddress", "pharmacycity", "pharmacystate", "pharmacyzip",
    "spitemdescription", "ndcnumber", "productname", "unitofmeasure", "quantityonhand", "beginningquantityonhand",
    "quantityreceived", "quantitysold", "quantityonorder", "quantityadjusted", "quantitytransferred",
    "quantityreturned", "quantityinmorgue",
)
# product.txt transtype (upper case) -> SPItemDescription; other values are written as they are
ITEM_TYPES = {"PAP": "FREE"}


def _locations(client_dir: Path, pharmcode: str) -> list[dict[str, str]]:
    """``accounts.txt`` rows of ``pharmcode``: client rows first, else root rows."""
    try:
        rows, root, _ = _load_with_priority(client_dir, "accounts.txt")
    except ContextError as exc:
        raise GenerateError(str(exc)) from exc
    for source in (rows, root):
        found = [r for r in source if r.get("code", "").upper() == pharmcode.upper()]
        if found:
            return found
    raise GenerateError(
        f"accounts.txt has no row with code '{pharmcode}'. Add the pharmacy's location(s) to "
        f"{client_dir / 'master_data' / 'accounts.txt'}."
    )


def _quantities(*seed: str) -> dict[str, str]:
    """Made-up quantities for one seed, where on hand = beginning + received - sold + adjusted + transferred
    + returned. Adjusted and transferred can be negative; on hand never is.
    """

    def pick(name: str, low: int, high: int) -> int:
        return low + _h("inventory", name, *seed) % (high - low + 1)

    q = {
        "beginningquantityonhand": pick("beginning", 200, 999),
        "quantityreceived": pick("received", 0, 200),
        "quantitysold": pick("sold", 0, 150),
        "quantityonorder": pick("onorder", 0, 200),
        "quantityadjusted": pick("adjusted", -5, 5),
        "quantitytransferred": pick("transferred", -5, 5),
        "quantityreturned": pick("returned", 0, 5),
        "quantityinmorgue": pick("morgue", 0, 5),
    }
    q["quantityonhand"] = (
        q["beginningquantityonhand"] + q["quantityreceived"] - q["quantitysold"]
        + q["quantityadjusted"] + q["quantitytransferred"] + q["quantityreturned"]
    )
    return {name: str(value) for name, value in q.items()}


def _location_values(account: dict[str, str]) -> dict[str, str]:
    """The pharmacy fields of one ``accounts.txt`` row."""
    identifier = account.get("dea", "") or account.get("npi", "")
    if not identifier:
        raise GenerateError(f"accounts.txt row {account.get('id')}: needs a dea or npi")
    name, city = account.get("name", ""), account.get("city", "")
    zip_digits = "".join(c for c in account.get("zip", "") if c.isdigit())[:5]
    return {
        "vendorname": name,
        "fulfillmentcentername": " - ".join(v for v in (name, city) if v),
        "fulfillmentcenternumber": identifier,
        "fulfillmentcenteridentifier": identifier,
        "pharmacyaddress": " ".join(v for v in (account.get("addr1", ""), account.get("addr2", "")) if v),
        "pharmacycity": city,
        "pharmacystate": account.get("state", ""),
        "pharmacyzip": zip_digits.zfill(5) if zip_digits else "",
    }


def build(
    client_dir: Path, pharmcode: str, product: str, fields: dict[str, dict[str, Any]], now: datetime
) -> tuple[list[str], list[list[str]]]:
    """Header (metadata position order) and one row per pharmacy location and product NDC and transtype.

    StartDate and EndDate are the day before ``now``. The quantities are derived from the pharmacy, location, NDC and
    date, so a rerun on the same day gives the same values; they do not carry over from one day to the next.

    Raises:
        GenerateError: If a required field, location or product is missing, or a value cannot be formed.
    """
    header = sorted(fields, key=lambda n: fields[n]["position"])
    names = {field_key(n): n for n in header}
    missing = [r for r in ROLES if r not in names]
    if missing:
        hints = "".join(missing_role_hint(r, header) for r in missing)
        raise GenerateError(f"{INVENTORY} needs field(s) {', '.join(map(repr, missing))} in the metadata.{hints}")
    extra = [n for n in header if field_key(n) not in ROLES]
    if extra:
        log.warning("No rule for %s field(s) %s; left blank", INVENTORY, ", ".join(extra))

    day = now - timedelta(days=1)
    dates = {r: _fmt_date(day, names[r], fields[names[r]]) for r in ("startdate", "enddate")}
    products = products_of(client_dir, product)
    rows = []
    for account in _locations(client_dir, pharmcode):
        location = _location_values(account)
        for item in products:
            ndc, transtype = item["ndc"], item.get("transtype", "").upper()
            values = {
                **dates,
                **location,
                **_quantities(
                    pharmcode, location["fulfillmentcenteridentifier"], ndc, transtype, day.strftime("%Y%m%d")
                ),
                "pharmcode": pharmcode,
                "spitemdescription": ITEM_TYPES.get(transtype, transtype),
                "ndcnumber": ndc,
                "productname": item["product"],
                "unitofmeasure": item.get("unitmeasure", ""),
            }
            row = [values.get(field_key(n), "") for n in header]
            if any("|" in v for v in row):
                raise GenerateError(
                    f"accounts.txt row {account.get('id')} or product.txt row {item.get('id')}: "
                    "a value contains the '|' delimiter"
                )
            rows.append(row)
    log.info("%s: %d row(s) for %s", INVENTORY, len(rows), day.date())
    return header, rows
