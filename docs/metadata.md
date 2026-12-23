# Synth – `metadata` command

`synth metadata` reads the field layout sheets of a client's requirement Excel and writes one YAML metadata file per pharmacy / file type / product. Only **inbound** (`-i`) exists so far.

```powershell
synth metadata -c kiniksa -ph WSP -ft sp_status -i
synth metadata -c kiniksa -p arcalyst          # every filetype and pharmcode under ib for the product
synth metadata -c kiniksa --force              # regenerate everything under ib
```

| Option | Short | Meaning |
|---|---|---|
| `--client` | `-c` | Client name (required). |
| `--product` | `-p` | Product key under `ib` in `config.yaml`. Omitted = all products. |
| `--filetype` | `-ft` | File type key (e.g. `sp_status`). Omitted = all. |
| `--pharmcode` | `-ph` | Pharmacy code (e.g. `WSP`). Omitted = all. |
| `--inbound` | `-i` | Inbound requirements (default). |
| `--outbound` | `-o` | Not implemented yet; exits with an error. Cannot be combined with `-i`. |
| `--force` | `-f` | Regenerate files that already exist. |

Values are matched case-insensitively and exactly. An unknown product, filetype or pharmcode stops the run and lists the valid values.

## How it works

1. `config.yaml`: `ib_requirement` is the workbook; `ib: product -> filetype -> PHARMCODE -> sheet name` selects the sheets.
2. Sheet layouts are **not standardized**, so nothing is hard-coded. Phase 1 sends the first rows to the LLM, which reports the header row, first field row, what each column means and any doubts. If it is not confident or lists any ambiguity, that target stops (nothing is guessed). Only real doubts count: several plausible header rows, an unclear field-name column, or an unknown column meaning. A title row above the header, a missing file name, or a field row with a blank description are not ambiguities. The reviewed layout is logged.
3. Phase 2 sends the field rows in batches (a field is never split across batches). Every row sent must be accounted for in the answer, as part of a field or as a skipped row; otherwise the request is retried.
4. Each batch is appended to the output file. `position` is assigned by the program in sheet order.

## Output

`clients/<client>/metadata/inbound/<PHARMCODE>_<filetype>_<product>.yaml`

```yaml
generated_at: "2026-12-15T15:17:20Z"   # UTC
complete: Y                            # N until every batch is written and verified
fields:
  RecordGenerationDate:
    position: 1
    datatype: string                   # integer | decimal | string
    dataformat: yyyymmddhhmmss
    description: Date and time record generated in SP system
    rules:                             # structured, one rule per line, see Rules below
    - {then: {field: RecordGenerationDate, op: not_null}}
    - {when: {field: StatusCode, op: in, value: [DENIED, ACTIVE]}, then: {field: RxDate, op: not_null}}
    - {note: Must be unique for each non-restatement record}
```

`datalength` (string: length, decimal: `"(p,s)"`, integer: digits), `dataformat` and `allowed_values` are left out when empty: absent means `null` / `[]` (read them with `.get`).

## Rules

Each rule is a mapping that Python can walk directly (no SQL parsing):

| Key | Meaning |
|---|---|
| `then` | Condition that must hold for a valid record. |
| `when` | Optional. The rule applies only when this condition holds (needs `then`). |
| `note` | Source wording. Alone, it marks a requirement that cannot be written as a condition (logged as a warning). |

A condition is a leaf `{field, op, value}` or a combination `{all: [..]}` (AND), `{any: [..]}` (OR), `{not: ..}`.

| `op` | `value` |
|---|---|
| `is_null`, `not_null` | none |
| `in`, `not_in` | non-empty list |
| `between` | list of 2 |
| `eq`, `ne`, `lt`, `le`, `gt`, `ge`, `like` | one string or number |
| `length_eq`, `length_le`, `length_ge` | number (length of the field's text) |

`field` must be a field name from the same sheet (matched case-insensitively and rewritten to the exact name). Per-status flags are read as `R` = required (a `when` status `in` the R statuses, `then` `not_null`) and `O` = optional (no rule). A single `Required` column (Y/N or R/O, not per status; layout meaning `required_flag`) needs no legend: `Y`/`R` gives `{then: {field: <self>, op: not_null}}`, `N`/`O` gives no rule. Any other flag code the sheet uses is kept as a `note`. An unknown field or op, a missing `value`, or a malformed rule makes the request retry; if it keeps failing the target stays `complete: N`. The vocabulary is `RULE_OPS` in `src/synth/services/metadata.py`.

## Existing files and failures

- Output exists: skipped. Use `--force` to regenerate.
- Output exists with `complete: N` (an earlier run crashed or the file cannot be parsed): skipped with a warning that it is **incomplete**; use `--force`. There is no resume.
- If a run fails part-way, the partial file stays with `complete: N` and the log and console say which file is incomplete.
- With several targets, one failure does not stop the others; the exit code is 1 if any target failed.

Log: `logs/metadata_<client>_<timestamp>.log` (prompts and responses at DEBUG).

## Code

`src/synth/services/metadata.py` (`run_metadata`), command in `src/synth/cli.py`, LLM client in `src/synth/utils/llm.py`.
