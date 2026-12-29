# Synth – `metadata` command

`synth metadata` reads the field layout sheets of a client's requirement Excel and writes one pipe-delimited metadata text file per pharmacy / file type / product (**stage 1**), then maps each field to a master field inside the same file (**stage 2**, `sp_status` only). Only **inbound** (`-i`) exists so far.

```powershell
synth metadata -c kiniksa -ph WSP -ft sp_status -i
synth metadata -c kiniksa -p arcalyst          # every filetype and pharmcode under ib for the product
synth metadata -c kiniksa --force              # regenerate everything under ib (both stages)
synth metadata -c kiniksa --map                # stage 2 only, on existing files: map fields with blank mapping columns
synth metadata -c kiniksa --map --force        # stage 2 only, remap every field
```

| Option | Short | Meaning |
|---|---|---|
| `--client` | `-c` | Client name (required). |
| `--product` | `-p` | Product key under `ib` in `config.yaml`. Omitted = all products. |
| `--filetype` | `-ft` | File type key (e.g. `sp_status`). Omitted = all. |
| `--pharmcode` | `-ph` | Pharmacy code (e.g. `WSP`). Omitted = all. |
| `--inbound` | `-i` | Inbound requirements (default). |
| `--outbound` | `-o` | Not implemented yet; exits with an error. Cannot be combined with `-i`. |
| `--force` | `-f` | Regenerate files that already exist (both stages). With `--map`: remap every field, overwriting manual edits to the mapping columns. |
| `--map` | `-m` | Run only stage 2 on existing metadata files. A missing file fails that target (run `metadata` without `--map` first). Without `--force` only fields whose five mapping columns are all blank are sent. |

Values are matched case-insensitively and exactly. An unknown product, filetype or pharmcode stops the run and lists the valid values.

**Before you run:** `onboard` the client, fill in `ib_requirement` and the `ib:` section of `config.yaml` (see [onboard.md](onboard.md)), and set the `FREELLM_*` variables in `.env` (see [onboard.md](onboard.md#4-debugging)). `metadata` does not depend on `discover`.

## How it works

1. `config.yaml`: `ib_requirement` is the workbook; `ib: product -> filetype -> PHARMCODE -> sheet name` selects the sheets. `-c` alone runs every product / filetype / pharmcode; `-p`, `-ft`, `-ph` filter.
2. Phase 1 sends the first rows to the LLM, which reports the header row, first field row and what each column means. If it cannot determine the header (not confident, any ambiguity, or a needed column missing), that target **stops with an error that lists the expected headers**; fix the header row in the Excel and run again. There is no whole-sheet fallback (long sheets would not fit in one LLM request).
3. Phase 2 sends the field rows in batches (a field is never split across batches). Every row sent must be accounted for in the answer, as part of a field or as a skipped row; otherwise the request is retried.
4. Fields from all batches are collected; `position` is assigned by the program in sheet order. The output file is written once at the end, after it is verified.

### Expected headers

- Field (the field name), Description, Data Format / Values, Comments / Conditional Requirements (optional)
- Non-status filetypes: one `Required` column.
- Status filetypes: one column per status: PENDING, DENIED, CANCELLED, ACTIVE, DISCONTINUED, ONHOLD (a status with no column is written as `N` with a warning).

Status filetypes are `sp_status, sp_dispense, hub_status, hub_dispense` (`STATUS_FILETYPES` in `metadata.py`); every other filetype, including `spp` and `hub`, is non-status.

### Flags

| Flag cell (case-insensitive) | Value |
|---|---|
| `R`, `CR`, `Y`, `Yes`, `Required` | `Y` |
| `NR`, `RIA`, `O`, `N`, `No` | `N` |

A blank cell is `N` (warning). Any other flag stops the target and names the flag; add it to `TRUE_FLAGS` / `FALSE_FLAGS` in `metadata.py`.

## Output

`clients/<client>/metadata/inbound/<PHARMCODE>_<filetype>_<product>.txt`

A pipe-delimited UTF-8 text file: one header line, then one line per field in sheet order.

Status filetypes (`sp_status`, ...):

```
field_name|description|position|datatype|dataformat|allowed_values|active|pending|denied|cancelled|discontinue|onhold|rules|category|master_field|instance|confidence|mapping_note
```

Every other filetype:

```
field_name|description|position|datatype|dataformat|allowed_values|required|rules|category|master_field|instance|confidence|mapping_note
```

- `description`: the field's description from the requirement, as one line; empty if none.
- `position`: ordinal position in the layout, assigned by the program.
- `datatype`: `string(len)`, `integer(digits)` or `decimal(p,s)`; defaults when the length is not stated: `string(25)`, `integer(3)`, `decimal(3,2)`.
- `dataformat`: as given in the requirement, else empty.
- `allowed_values`: one string, values separated by `;` (empty if none).
- `active` ... `onhold` / `required`: the strings `Y` or `N` (not booleans).
- `rules`: one plain English string; substatus dependencies are written here.
- Newlines/tabs inside a cell become a space; a literal `|` becomes `/` (with a warning in the log).

The last five columns are the stage 2 mapping and are blank until a field is mapped (and for every filetype other than `sp_status`).

## Stage 2: mapping to master fields

Runs after stage 1 for `sp_status` files (other filetypes keep blank mapping columns). Each field is assigned a **master field** (`<table>.<column>` from `master_files/master_data/master_fields.txt`) by the LLM.

| Column | Meaning |
|---|---|
| `category` | Derived from the master table, not by the LLM: patients -> `patient`, prescriber -> `prescriber`, product -> `product`, dxcode -> `diagnosis`, accounts -> `pharmacy`, payer -> `payer`, patient_journey -> `journey`, caregiver -> `caregiver`. |
| `master_field` | `<table>.<column>`. Blank = no master source (computed or blank in `generate`). |
| `instance` | payer 1-3 / dxcode 1-2; blank for every other table. |
| `confidence` | 0-1. |
| `mapping_note` | `REVIEW: ...` when confidence < 0.8, another field maps to the same target, or the audit pass added it; the reasons are listed on the console after the run. |

- Fields are sent in **batches of 10**: for each inbound field only `field_name` and `description` (just the name when the description is blank), plus the whole master list with sample values. Datatype, format, allowed values and rules are not sent. The file is rewritten after every batch.
- A batch that still fails after retries is skipped: its fields keep what they had (blank, or the previous mapping), a warning names them and the exit code is 1. Run `--map` again to retry only the blank ones.
- **Audit pass:** the fields left unmapped are sent again with the master columns that nothing maps to yet (id/uuid and `*_restrict` columns excluded). Only an answer naming one of those columns is accepted, written with `REVIEW: added by audit pass`.
- Without `--force`, `--map` sends only fields whose five mapping columns are all blank (so a field deliberately left unmapped is sent again). `--force` redoes every field and overwrites manual edits.
- Manual edits are kept until the next `--force`: fix `master_field`/`instance`, or blank the columns of a field to leave it unmapped. If you change `master_field`, update (or blank) `category`.
- A file written before the mapping or description columns existed is accepted by `--map`, which adds the columns (descriptions stay blank until `metadata --force`, so those fields are mapped on name alone).

## Existing files and failures

- The file is written once, after every field is extracted and checked. A failed run writes nothing and leaves any existing file untouched.
- Output exists: skipped. Use `--force` to regenerate, or `--map` to rerun stage 2 only.
- Output exists but is unreadable or its header is not one of the two above: skipped with a warning; use `--force`.
- With several targets, one failure does not stop the others; the exit code is 1 if any target failed.

## Log and console

Log: `logs/metadata_<client>_<YYYYmmdd_HHMMSS>.log` (prompts and responses at DEBUG; the console shows INFO and above).

- Start: one line with the client, filters, `force` and `map_only`, then the list of targets.
- Per target: `--- <label> -> <output>`, then layout review, one line per batch, and `complete, N field(s)`; a skipped target says why and which flag to use (`--force`, `--map`).
- Stage 2: `<label>: stage 2 maps N of M field(s)`, one line per mapping batch, then the audit pass result.
- End: `REVIEW <label>: <field> -> <master_field>` warnings for mappings to check, `FAILED <label>: <reason>` errors, and a final `generated / skipped / review` count. The exit code is 1 if any target failed.

## Code

`src/synth/services/metadata.py` (`run_metadata`, stage 1), `src/synth/services/mapping.py` (`map_target`, stage 2), command in `src/synth/cli.py`, LLM client in `src/synth/utils/llm.py`.
