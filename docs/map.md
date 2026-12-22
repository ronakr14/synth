# Synth – `map` command

`synth map` assigns each inbound field of a metadata file to a **master field** (`<table>.<column>` from `master_files/master_data/master_fields.txt`) using the LLM. Run it after `synth metadata`; `synth generate` needs its output.

```powershell
synth map -c kiniksa -ph WSP -ft sp_status -p arcalyst
synth map -c kiniksa -p arcalyst          # every filetype and pharmcode under ib for the product
synth map -c kiniksa --force              # regenerate everything
```

Options are the same as `metadata` (`-c`, `-p`, `-ft`, `-ph`, `--force`; inbound only).

## Behaviour
- Input: `metadata/inbound/<PH>_<ft>_<prod>.yaml`, which must exist and be `complete: Y`.
- Output: `clients/<client>/metadata/mapping/<PH>_<ft>_<prod>.yaml`. `metadata --force` never touches it.
- **An existing mapping file is skipped unless `--force`.** `--force` rewrites the whole file, so manual edits are lost.
- The file is written only after every batch succeeded (no partial files). One failing target does not stop the others; exit code 1 if any failed.
- Log: `logs/map_<client>_<timestamp>.log`.

## Output
```yaml
generated_at: "2026-12-17T13:12:51Z"
complete: Y
fields:                      # same order as the metadata file
  PatFirstName:
    master_field: patients.fname
    confidence: 0.98
    reason: Patient first name
  Primary_PayerName:
    master_field: payer.name
    instance: 1              # payer 1-3 / dxcode 1-2; only for those two tables
    confidence: 0.9
    review: true             # low confidence (< 0.8) or another field maps to the same target
    reason: ...
  SpTransactionId:
    master_field: null       # no master source (computed in code or left blank)
    confidence: 0.95
    reason: ...
```
`review: true` entries are listed on the console. Fix them by editing the file directly; it is the source of truth until the next `--force`.

## How it works
Fields are sent in batches of 15 with description, datatype, format, allowed values and rule notes, together with the whole master field list and sample values. The answer must contain every field of the batch, use only names from the master list, give `instance` for payer/dxcode (and only there) and a confidence between 0 and 1; otherwise the request is retried.

## Used by `generate`
`generate` reads `master_field` and `instance` from this file (a field with `master_field: null` is left blank). It stops with "Run 'map' first" if the file is missing or incomplete, and if the metadata has fields the mapping does not know.

Code: `src/synth/services/mapping.py` (`run_mapping`), command in `src/synth/cli.py`.
