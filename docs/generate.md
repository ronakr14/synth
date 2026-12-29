# Synth - `generate` command

Builds inbound `sp_status` files. Plain `generate` and `-tc validation` need the LLM settings in `.env`; `-tc schema` uses no LLM. Without `-tc` the data is meant to be valid; with `-tc` it is deliberately invalid, for ingestion testing.

```powershell
synth generate -c <client> [-ph <pharmcode>] [-ft <filetype>] [-p <product>] [-i | -o] [-tc validation|schema]
synth generate -c kiniksa -ph WSP -ft sp_status -p arcalyst
synth generate -c kiniksa -ph WSP -ft sp_status -p arcalyst -tc schema
```

| Option | Short | Meaning |
|---|---|---|
| `--client` | `-c` | Required. |
| `--pharmcode` | `-ph` | Optional. Omitted = every pharmacy configured under `ib`. |
| `--filetype` | `-ft` | Optional. Only `sp_status` is supported: an explicit other value is an error, otherwise other filetypes are skipped with a warning. |
| `--product` | `-p` | Optional, key under `ib` in config.yaml. Omitted = all products. |
| `--inbound` | `-i` | Inbound files (default). |
| `--outbound` | `-o` | Not implemented yet. Cannot be combined with `-i` or `-tc`. |
| `--testcase` | `-tc` | `validation` or `schema` (below). `process` and `custom` are planned for the next phase. |

With several targets, every one is attempted and failures are reported at the end.

## Inputs
- `metadata/inbound/<PH>_<ft>_<prod>.txt` from `synth metadata`, including its mapping columns (`master_field`, `instance`, `mapping_note`).
- `context/<PH>_context.txt`: created automatically when missing (one row per journey scenario, reproducible per client and pharmcode). An existing file is kept; delete it to rebuild.
- `patient_journey.txt` and the master data (client file first, else `master_files/master_data`).
- For `-tc` only: `testcase/<PH>_<ft>_<prod>_validation.txt` from `synth testcase`. Without it generate stops and prints the command to run.

## Normal output
`output/<PH>_<ft>_<prod>_<yyyymmddhhmmss>.txt`, pipe-delimited, columns in metadata position order, one row per `patient_journey` step of each context row. The run counter `sp_status_run` in the context file goes up after the file is written (`-tc` runs do not change it).

## `-tc validation`
One row per test case. A valid row is taken (case *i* uses row *i mod n*) and the tested field or fields are overwritten.

The values are read **in code** when the case's `Rule_Violated` text matches a template of `testcase_rules.py` exactly. Only the remaining cases (mostly free-form conditional rules written by the LLM) are sent to the LLM in batches of 20 (`master_files/testcases/validation_data.txt`). No LLM settings are needed if nothing is left over. The log shows both counts. A failed LLM batch stops the target.

Files: `<label>_validation_<ts>.txt` (metadata columns only) and `<label>_validation_<ts>_testcase_map.txt` (`DataRow|TCID|Category|Field|Rule_Violated|Expected_Result`).

## `-tc schema`
No LLM: the record is **not checked against the metadata**, so it can have blank or invalid values besides the violation. Each file holds **one record** (the row with the most filled columns) and has one violation; `no_records` has none. files are `<label>_schema_<name>_<ts>.txt`.

| Name | Violation |
|---|---|
| `extra_column` | `Extra_Column` added at the end of the header and every row |
| `missing_column` | the middle column removed |
| `position_mismatch` | the middle column swapped with the next one (header and data) |
| `delimiter_mismatch` | the record has one extra `\|` |
| `no_records` | header only |

The log names the column changed for each file.

## Rules for the valid rows
- Scenario steps come from `patient_journey` (category = `scenario_code`, pharmcode ALL or the code). Error if the lowest journey id differs from `scenarios_sequence`.
- Ids `0-N` read `clients/<c>/master_data`, `1-N` read `master_files/master_data`.
- Payer and dxcode fields use the mapping's `instance`, else the `Primary_/Secondary_/Tertiary_` or `Dx1/Dx2` name prefix.
- `patient_journey.*` fields write the journey column the mapping names (`status` vs `statuscode`). A blank value there is an error: change the mapping or regenerate the journey (`discover -stf -cd` writes codes).
- Dates follow `dataformat`; `integer(n)` fields keep digits only; zip fields are padded to 5 digits.
- Computed in code: StatusDate, shipment fields, Rx fields, record/referral/HIPAA dates, random amounts, `spPatientId` (`<PH>_PAT_<patient_id>`) and `SpTransactionId` (`<PH>-<RUN>-TRANS-U-<seq>`, in StatusDate order). See `services/generate_sp_status.py`.

## LLM values (`services/generate_llm_values.py`)
Runs after the computed fields, using each field's description, datatype, dataformat, allowed values, rules and required statuses from the metadata.
- **Blank fields** (unmapped, not computed): the LLM gives a few values per field plus the statuses/substatuses the rules limit it to. `ACTIVE`/`SHIPMENT` rows get every such field. On other rows a field is filled only if the row's status marks it `Y` and the rules allow it; a field with no `Y` is filled on `ACTIVE`/`SHIPMENT` rows only. `Secondary_`/`Tertiary_`/`Dx2` fields are filled only where that payer or diagnosis exists, on every row type. Mapped and computed columns are not touched by this step. Each patient keeps one value.
- **Invalid values** (`services/value_check.py`: length, precision, date and number format, allowed values): each distinct bad value gets one replacement. A warning names the fields; check their mapping.
- Every LLM value is checked. If the LLM cannot give valid ones after its retries, nothing is written.

## Field-name matching
Computed fields are found by `field_key(name)` in `services/fieldnames.py` (case, `_`, `-` and spaces ignored, then `ALIASES`). For a new client spelling add one line to `ALIASES`.

Log: `logs/generate_<client>_<timestamp>.log`.
