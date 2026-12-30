"""Field-name normalization: map a metadata field name (any client's spelling) to the internal key generate uses.

``field_key("SP_Patient_ID") == field_key("spPatientId") == "sppatientid"``. Names that differ in wording, not just
case/underscores, are mapped by ALIASES (canonical real-world name -> internal key). Add new client spellings here only.
"""
from __future__ import annotations

import difflib
import re
from typing import Iterable

# canonical name (see canon) -> internal key
ALIASES: dict[str, str] = {
    "status": "statuscode",
    "recdate": "recordgenerationdate",
    "transactionid": "sptransactionid",
    "transactionsequenceno": "transseq",
    "ndc": "ndcnumber",
    "productndccode": "ndcnumber",
    "dayssupply": "daysupply",
    "materialsshipped": "materialssent",
    "dateshipped": "shipdate",
    "shiptrackingno": "shiptrackingnum",
    "shipmenttrackingnumber": "shiptrackingnum",
    "shipmenttrackingnum": "shiptrackingnum",
    "refillsremaining": "refillremaining",
    "rxrefillsallowed": "rxrefills",
    "rxfillnumber": "rxfill",
    "patientcopayamt": "patcopay",
    "copayassistamt": "copayassistamount",
    # payer slots: Payor -> payer, Group -> GroupId, Plan_ID -> PlanID is already covered by canon
    **{f"{s}payortype": f"{s}payertype" for s in ("primary", "secondary", "tertiary")},
    **{f"{s}payorname": f"{s}payername" for s in ("primary", "secondary", "tertiary")},
    **{f"{s}pbmgroup": f"{s}pbmgroupid" for s in ("primary", "secondary", "tertiary")},
}


def canon(name: str) -> str:
    """Case-, underscore-, hyphen- and space-insensitive form of a field name."""
    return re.sub(r"[\s_\-]+", "", str(name)).casefold()


def field_key(name: str) -> str:
    """Internal key for a metadata field name: canon(name), mapped through ALIASES."""
    c = canon(name)
    return ALIASES.get(c, c)


def missing_role_hint(role: str, names: Iterable[str]) -> str:
    """Error-message suffix naming metadata fields that look like the missing role (empty if none)."""
    close = difflib.get_close_matches(role, {field_key(n): n for n in names}.keys(), n=3, cutoff=0.5)
    lookup = {field_key(n): n for n in names}
    return f" Closest metadata field(s): {', '.join(lookup[c] for c in close)}." if close else ""
