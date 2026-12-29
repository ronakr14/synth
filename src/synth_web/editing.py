"""Row-level edits of pipe-delimited files, and the rules each kind of file must still meet.

Lines that are not edited are written back exactly as they were: the ``generate -tc schema`` files are broken on
purpose (extra or missing column, extra ``|``) and must stay that way.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from fastapi import HTTPException

from synth.services.context_files import (
    ContextError,
    _accounts_for,
    _load_with_priority,
    _read_table,
    _scenarios_for,
)
from synth.services.generate_master import GenerateError
from synth.services.generate_testcase import read_cases
from synth.services.metadata import MetadataError, load_fields
from synth.services.context import ROOT_MASTER_DIR
from synth.services.testcase import CATEGORIES, RESULTS

_VALIDATION = re.compile(r"_validation_\d{14}(_edited_\d{14}(_\d+)?)?\.txt$")


@dataclass
class PipeFile:
    """A pipe-delimited file kept line by line; rows are its non-blank lines after the header."""

    lines: list[str]  # including the header
    data: list[int]  # positions in ``lines`` of the rows
    newline: str
    final_newline: bool

    @classmethod
    def parse(cls, raw: bytes) -> "PipeFile":
        """UnicodeDecodeError when the file is not UTF-8."""
        text = raw.decode("utf-8")
        newline = "\r\n" if "\r\n" in text else "\n"
        lines = text.split(newline)
        final = bool(lines) and lines[-1] == ""
        if final:
            lines.pop()
        return cls(lines, [i for i, line in enumerate(lines) if i and line.strip()], newline, final)

    @property
    def header(self) -> list[str]:
        return self.lines[0].split("|") if self.lines else []

    def rows(self) -> list[list[str]]:
        return [self.lines[i].split("|") for i in self.data]

    def edited(
        self, updates: dict[int, dict[int, str]], deletes: set[int], appends: list[list[str]]
    ) -> bytes:
        """The file with the changes applied; row and column numbers start at 0."""
        width = max([len(self.header), *(len(r) for r in self.rows())])
        out = list(self.lines) or [""]
        for row, values in updates.items():
            self._check_row(row)
            cells = self.lines[self.data[row]].split("|")
            for column, value in values.items():
                if not 0 <= column < width:
                    raise HTTPException(400, "Column does not exist")
                _check_cell(value)
                cells += [""] * (column + 1 - len(cells))
                cells[column] = value
            out[self.data[row]] = "|".join(cells)
        for row in deletes:
            self._check_row(row)
        gone = {self.data[row] for row in deletes}
        out = [line for i, line in enumerate(out) if i not in gone]
        for cells in appends:
            if not 0 < len(cells) <= width:
                raise HTTPException(400, f"A new row must have 1 to {width} values")
            for value in cells:
                _check_cell(value)
            out.append("|".join(cells))
        text = self.newline.join(out) + (self.newline if self.final_newline else "")
        return text.encode("utf-8")

    def _check_row(self, row: int) -> None:
        if not 0 <= row < len(self.data):
            raise HTTPException(400, "Row does not exist")


def _check_cell(value: str) -> None:
    if "|" in value or "\n" in value or "\r" in value:
        raise HTTPException(400, f"Values cannot contain '|' or line breaks: {value[:40]!r}")


def kind_of(relative: str) -> str:
    """``config | output | map | testcase | context | metadata`` for a path relative to the client folder."""
    if relative == "config.yaml":
        return "config"
    folder, _, name = relative.rpartition("/")
    if folder == "output":
        return "map" if name.endswith("_testcase_map.txt") else "output"
    if folder == "testcase":
        return "testcase"
    if folder == "context" and name.endswith("_context.txt"):
        return "context"
    return "metadata" if folder == "metadata/inbound" else "other"


def map_path(path: Path) -> Path | None:
    """The test case map belonging to a validation data file, whether or not it exists."""
    if path.parent.name != "output" or not _VALIDATION.search(path.name):
        return None
    return path.with_name(f"{path.stem}_testcase_map.txt")


def remap(mapping: PipeFile, survivors: list[int], sources: list[int | None]) -> bytes:
    """The test case map for data whose rows are now ``survivors`` (old row numbers) followed by appended rows
    copied from ``sources``. ``DataRow`` is 1-based."""
    by_row: dict[int, list[str]] = {}
    for cells in mapping.rows():
        if cells[0].strip().isdigit():
            by_row[int(cells[0]) - 1] = cells[1:]
    lines = [mapping.lines[0]]
    for number, source in enumerate([*survivors, *sources], start=1):
        if source is not None and source in by_row:
            lines.append("|".join([str(number), *by_row[source]]))
    return (mapping.newline.join(lines) + mapping.newline).encode("utf-8")


# --------------------------------------------------------------------------- test cases
def _metadata_fields(client_dir: Path, testcase_file: Path) -> list[str]:
    path = client_dir / "metadata" / "inbound" / f"{testcase_file.stem.removesuffix('_validation')}.txt"
    if not path.is_file():
        return []
    try:
        fields = load_fields(path)
    except MetadataError:
        return []
    return sorted(fields, key=lambda n: fields[n]["position"])


def testcase_options(client_dir: Path, path: Path) -> dict[str, list[dict[str, str]]]:
    plain = lambda values: [{"value": v, "label": v} for v in values]  # noqa: E731
    options = {"Category": plain(CATEGORIES), "Expected_Result": plain(RESULTS)}
    fields = _metadata_fields(client_dir, path)
    if fields:
        options["Field"] = plain(fields)
    return options


def check_testcases(client_dir: Path, path: Path, content: bytes, changed: list[list[str]]) -> None:
    """``content`` must still be readable by ``generate``; rows that were added or edited get extra checks."""
    probe = path.with_name(path.name + ".check.tmp")
    probe.write_bytes(content)
    try:
        read_cases(probe)
    except GenerateError as exc:
        raise HTTPException(400, str(exc).replace(str(probe), path.name)) from exc
    finally:
        probe.unlink(missing_ok=True)
    fields = set(_metadata_fields(client_dir, path))
    for cells in changed:
        tcid, category, field, rule, result = (c.strip() for c in cells)
        if category not in CATEGORIES:
            raise HTTPException(400, f"{tcid}: choose a category")
        if result not in RESULTS:
            raise HTTPException(400, f"{tcid}: choose an expected result")
        if not field or (fields and field not in fields):
            raise HTTPException(400, f"{tcid}: choose a field from the metadata")
        if not rule:
            raise HTTPException(400, f"{tcid}: describe the rule being tested")


# --------------------------------------------------------------------------- context
# column -> (master file, may be blank)
_REFERENCES = {
    "prescriber_id": ("prescriber.txt", False),
    "payer_id_1": ("payer.txt", False),
    "payer_id_2": ("payer.txt", True),
    "payer_id_3": ("payer.txt", True),
    "dxcode_1": ("dxcode.txt", False),
    "dxcode_2": ("dxcode.txt", True),
    "caregiver_id": ("caregiver.txt", True),
    "product_id": ("product.txt", False),
    "patient_id": ("patients.txt", False),
}
_LABELS = {
    "prescriber.txt": ("fname", "lname"), "payer.txt": ("name",), "dxcode.txt": ("dxcode", "description"),
    "caregiver.txt": ("fname", "lname"), "product.txt": ("product", "medication"), "patients.txt": ("fname", "lname"),
    "accounts.txt": ("name",),
}


def _master_choices(client_dir: Path, name: str) -> list[dict[str, str]]:
    """Ids a context row may use: the client's own rows (``0-``) and the shared ones (``1-``)."""
    choices = []
    for prefix, path in (("0-", client_dir / "master_data" / name), ("1-", ROOT_MASTER_DIR / name)):
        if not path.is_file():
            continue
        for row in _read_table(path):
            if row.get("id"):
                text = " ".join(filter(None, (row.get(c, "") for c in _LABELS[name])))[:60]
                choices.append({"value": f"{prefix}{row['id']}", "label": f"{prefix}{row['id']}  {text}".strip()})
    return choices


def context_options(client_dir: Path, path: Path) -> tuple[dict[str, list[dict[str, str]]], dict[str, str]]:
    """``(dropdown choices per column, scenario code -> scenarios_sequence)``; empty when master data is unreadable."""
    code = path.name.removesuffix("_context.txt")
    try:
        options = {column: _master_choices(client_dir, name) for column, (name, _) in _REFERENCES.items()}
        accounts = _master_choices(client_dir, "accounts.txt")
        try:
            journey, _, _ = _load_with_priority(client_dir, "patient_journey.txt")
            sequences = {c: str(i) for c, i in _scenarios_for(journey, code)}
            rows = [
                _read_table(p) if p.is_file() else []
                for p in (client_dir / "master_data" / "accounts.txt", ROOT_MASTER_DIR / "accounts.txt")
            ]
            allowed = set(_accounts_for(code, rows[0], rows[1]))
            options["pharm_id"] = [a for a in accounts if a["value"] in allowed]
        except ContextError:
            sequences, options["pharm_id"] = {}, []
    except ContextError:
        return {}, {}
    options["scenario_code"] = [{"value": c, "label": c} for c in sequences]
    return options, sequences


def check_context(client_dir: Path, path: Path, content: bytes, changed: list[list[str]]) -> None:
    """Rows that were added or edited must point at things that exist; ids must be unique."""
    code = path.name.removesuffix("_context.txt")
    parsed = PipeFile.parse(content)
    header = parsed.header
    rows = parsed.rows()
    if not rows:
        raise HTTPException(400, "A context file needs at least one row")
    ids = [r[header.index("id")].strip() for r in rows] if "id" in header else []
    if ids and (len(set(ids)) != len(ids) or not all(i.isdigit() for i in ids)):
        raise HTTPException(400, "id must be a unique whole number in every row")
    options, sequences = context_options(client_dir, path)
    allowed = {column: {o["value"] for o in values} for column, values in options.items()}
    for cells in changed:
        row = dict(zip(header, (c.strip() for c in cells)))
        where = f"Row id {row.get('id', '?')}"
        if "pharmcode" in row and row["pharmcode"] != code:
            raise HTTPException(400, f"{where}: pharmcode must be {code}")
        for column in (*_REFERENCES, "pharm_id", "scenario_code"):
            if column not in row or column not in allowed:
                continue
            value = row[column]
            optional = _REFERENCES.get(column, ("", False))[1]
            if not value and optional:
                continue
            if value not in allowed[column]:
                raise HTTPException(400, f"{where}: {column} '{value}' is not available" if value else f"{where}: choose {column}")
        expected = sequences.get(row.get("scenario_code", ""))
        if expected is not None and row.get("scenarios_sequence") != expected:
            raise HTTPException(400, f"{where}: scenarios_sequence must be {expected} for {row['scenario_code']}")
        for column, value in row.items():
            if column.endswith("_run") and value and not value.isdigit():
                raise HTTPException(400, f"{where}: {column} must be a number or blank")


# --------------------------------------------------------------------------- config
def parse_config(text: str) -> dict:
    try:
        config = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise HTTPException(400, f"Not valid YAML: {exc}") from exc
    if not isinstance(config, dict):
        raise HTTPException(400, "The file must contain 'key: value' settings")
    codes = config.get("sp_pharmcodes")
    if codes is not None and not isinstance(codes, list):
        raise HTTPException(400, "sp_pharmcodes must be a list, for example [ABC, XYZ]")
    if config.get("ib") is not None and not isinstance(config["ib"], dict):
        raise HTTPException(400, "ib must be a nested list of product, file type and pharmacy code")
    return config
