# Synth – `generate` command

Fills the master-data fields of one inbound file. No LLM. All other fields are left blank for later steps.

```powershell
synth generate -c kiniksa -ph WSP -ft sp_status -p arcalyst
synth generate -c kiniksa -ph WSP -ft sp_status -p arcalyst --status-codes --force
```

| Option | Short | Meaning |
|---|---|---|
| `--client` | `-c` | Required. |
| `--pharmcode` | `-ph` | Optional, e.g. `WSP`. Omitted = every pharmacy configured under `ib` for the product/filetype (one output file each; failures are reported at the end). |
| `--filetype` | `-ft` | Required, e.g. `sp_status`. |
| `--product` | `-p` | Required, key under `ib` in config.yaml. Only selects the metadata file. |
| `--status-codes` | | Write statuscode/substatuscode (PD/NE01) instead of status/substatus names. |
| `--force` | `-f` | Deprecated, no effect (each run writes a new timestamped file). |
| `--testcase` | `-tc` | `validation`: write test case data instead of the normal file (see below). |

## `-tc validation` (test case data)
```powershell
synth generate -c jazz -ft factory -p modeyso -tc validation
```
Needs `testcase/<PH>_<ft>_<prod>_validation.txt` (from `synth testcase -v`). Runs the normal generate stages for valid base rows, then writes `output/<PH>_<ft>_<prod>_validation_<yyyymmddhhmmss>.txt` with **one row per test case** (PASS, REJECT and WARN alike): the case's field is overwritten with a concrete value the LLM extracts from `Rule_Violated` (spec: `master_files/testcases/validation_data.txt`; long values come as `repeat`/`count` so lengths are exact; a case may also set a dependent field). Case *i* uses base row *i mod n*. Columns = metadata fields only, so the file loads as-is. A second file `output/<PH>_<ft>_<prod>_validation_<ts>_testcase_map.txt` (same timestamp) maps data rows to test cases: `DataRow|TCID|Category|Field|Rule_Violated|Expected_Result` (`DataRow` = 1-based data row, header not counted). The sp_status context run counter is not updated.

Inputs: `metadata/inbound/<PH>_<ft>_<prod>.yaml` (must be `complete: Y`), `metadata/mapping/<PH>_<ft>_<prod>.yaml` (from `synth map`, must be `complete: Y`, see [map.md](map.md)) and `context/<PH>_context.txt`.
Log: `logs/generate_<client>_<timestamp>.log` (INFO shows inputs, run number and result; DEBUG adds one line per context row).
Output: `output/<PH>_<ft>_<prod>_<yyyymmddhhmmss>.txt` (run-time suffix; each run writes a new file), pipe-delimited, columns = metadata fields in position order, nothing extra.

## Stages
1. Load and validate inputs (metadata, mapping, context, patient_journey).
2. Plan: each field's `master_field` from the mapping (`generate_master.plan_fields`).
3. Resolve ids: context id column per entity, `instance` picks `payer_id_N` / `dxcode_N`; master rows are read once.
4. Populate mapped fields from master data / patient_journey (`generate_master.populate_field`).
5. sp_status computed fields (`generate_sp_status.py`, see below).
6. Write the file to `output/`, update the context run counter, log fields flagged `review: true` in the mapping (reported only, still populated).

## Rules
- One output row per `patient_journey` step of each context row's scenario (category = `scenario_code`, pharmcode ALL or the code). Error if the lowest journey id differs from `scenarios_sequence`.
- Ids `0-N` read `clients/<c>/master_data`, `1-N` read `master_files/master_data`; missing file/row is an error.
- Field values come from the field's `master_field` in the mapping file. `patients`, `prescriber`, `accounts`(pharm_id), `product` use their context id. Payer and dxcode fields use the mapping's `instance` -> `payer_id_1/2/3` / `dxcode_1/2` (without `instance`, the `Primary_/Secondary_/Tertiary_` or `Dx1/Dx2` name prefix; any other name is an error). Blank context id -> blank fields.
- `master_field: null` (even with candidates) and `caregiver.*` -> blank.
- `spPatientId` = context `patient_id` verbatim (e.g. `1-202`) for other filetypes; for `sp_status` see below. `patient_journey.pharmcode` = the context pharmcode.
- Dates are converted when `dataformat` is `yyyymmdd`/`yyyymmddhhmmss`; integer fields keep digits only; else raw.

## sp_status special fields (computed in code, not from metadata)
- `spPatientId` = `<PH>_PAT_<patient_id>`; `HubPatientId` = `HUB_PAT_<patient_id>` only when `patients.source` is Hub, else blank.
- `RecordGenerationDate` = run time (metadata dataformat). `TransSeq` = `0`.
- `SpTransactionId` = `<PH>-<RUN>-TRANS-U-<seq>` (e.g. `WSP-1-TRANS-U-1`). `<seq>` is one sequence over the whole file, starting at 1. `<RUN>` is the run number for this pharmcode + filetype, kept in the context file column `<filetype>_run` (e.g. `sp_status_run`; added on first run, max over rows + 1, written to every row only after the output file was written). `synth context --force` resets it.
- `StatusDate`: per patient, the row with the max SpTransactionId gets the run time; going backwards, an ACTIVE/SHIPMENT row is its own `DaySupply` days before the next row, any other row is 1 day before the next row. (Compares status names; do not use `--status-codes` with sp_status.)
- Shipment fields (set after StatusDate; status names compared): on ACTIVE/SHIPMENT and ACTIVE/MATERIALS rows `MaterialsSent` = `Y` and `ShipDate` = the row's StatusDate in ShipDate's metadata dataformat. On ACTIVE/SHIPMENT rows only: `productLot` = `LT` + 6 digits derived from NDC + ship month; `shipCarrier` = one of DHL/UPS/FEDEX/USPS fixed per patient; `shipTrackingNum` = carrier format (UPS `1Z`+16 alnum, FEDEX 12 digits, USPS 22 digits, DHL 10 digits), unique per shipment. All hash-derived (deterministic). Other rows blank.
- Rx fields (after StatusDate; status names compared): `RxDate` = min StatusDate (date part, RxDate's dataformat) over all rows of the patient with that NDC, filled on DENIED and ACTIVE rows. On ACTIVE rows only: `RxNumber` = `<PH>_RX_<patient_id>_<RxDate>_<seq>` (`<seq>` = Rx index per patient+NDC, 1-based), `RxRefills` = 11, `RxFill` = number of ACTIVE/SHIPMENT rows before the row (0 = first dispense), `RefillRemaining` = `RxRefills - RxFill`. `DAW` = `0` on every row (overrides the metadata "LEAVE BLANK").
- Payer/claim fields (status names compared): `Medicare` on ACTIVE rows = `Y` if any of Primary/Secondary/Tertiary_PayerType is Medicare, else `N`. `PARequirements` = one of `Prior authorization required` / `Step therapy required` / `No PA required`, picked by hash of Primary_PayerName + type, blank without a primary payer. `<Primary|Secondary|Tertiary>_PBM_PlanID` = `(BIN + PCN + GroupId + spPatientId)[:10]` (no separator), blank when the slot's BIN/PCN/GroupId are all blank. `PlanPaidAmt`, `PatCopay`, `CopayAssistAmount`, `OthPayerAmt` on ACTIVE rows = hash-seeded `100.00`-`999.99`. `Dosage` on ACTIVE/SHIPMENT rows = `<n>x per week`, n in 1-5, fixed per patient.
- `XferPharmName` (receiving pharmacy; the mapping to `accounts.name` is ignored for sp_status): blank except on `TRANSFER_SP` / `TRANSFER_HUB` rows (not `TRANSFER_INTERNAL`), where it is a pharmacy name from the accounts master (client + root) different from the patient's own pharmacy, picked by hash of patient_id (one value per patient).
- `HipaaAuthDate` = Jan 1 of the current year when `HipaaAuthStatus` = Y, else blank.
- Any field with `zip` in its name is left-padded with 0 to 5 digits.
- `ContactName` = prescriber first name.
