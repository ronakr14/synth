"""``generate -tc schema``: files with exactly one layout violation each, derived from a valid file. No LLM."""
from __future__ import annotations

from dataclasses import dataclass

from synth.services.generate_master import GenerateError

__all__ = ["Variant", "schema_variants"]

EXTRA_COLUMN = "Extra_Column"
EXTRA_VALUE = "EXTRA"


@dataclass(frozen=True)
class Variant:
    """One invalid file: ``name`` goes into the file name, ``lines`` is its content, ``detail`` says what changed."""

    name: str
    lines: list[str]
    detail: str


def _lines(table: list[list[str]]) -> list[str]:
    return ["|".join(r) for r in table]


def schema_variants(header: list[str], rows: list[list[str]]) -> list[Variant]:
    """The five schema violations for a valid ``header`` + one record. The inputs are not modified.

    The record is the row with the most filled columns (the first on a tie). The changed column is the middle one
    (swapped with its right neighbour for the position mismatch), so the output is the same for the same input.

    Raises:
        GenerateError: If there are fewer than 3 columns or no rows.
    """
    if len(header) < 3 or not rows:
        raise GenerateError(f"Schema test files need at least 3 columns and 1 row, got {len(header)} and {len(rows)}")
    record = max(rows, key=lambda r: sum(map(bool, r)))
    table = [header, record]
    mid = len(header) // 2
    right = mid + 1

    extra = _lines([[*header, EXTRA_COLUMN], [*record, EXTRA_VALUE]])
    missing = _lines([r[:mid] + r[mid + 1:] for r in table])
    swapped = _lines([r[:mid] + [r[right], r[mid]] + r[right + 1:] for r in table])
    delimiter = _lines(table)
    delimiter[1] = "|".join(record[:mid] + [""] + record[mid:])

    return [
        Variant("extra_column", extra, f"column '{EXTRA_COLUMN}' added after '{header[-1]}'"),
        Variant("missing_column", missing, f"column {mid + 1} '{header[mid]}' removed"),
        Variant("position_mismatch", swapped, f"columns {mid + 1} '{header[mid]}' and {right + 1} '{header[right]}' swapped"),
        Variant("delimiter_mismatch", delimiter, f"data row 1 has one extra delimiter before column {mid + 1}"),
        Variant("no_records", _lines([header]), "header only, no data rows"),
    ]
