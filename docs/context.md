# Synth – `context` command

`synth context` prepares everything a client needs before test data can be generated: the master data files and one **context file per specialty pharmacy (SP)**.

Run it after `onboard` and after you have filled in `clients/<name>/config.yaml`. See [onboard.md](onboard.md) for setup.

```powershell
synth context --client <name>
synth context --client <name> --force
```

| Option | Short | Meaning |
|---|---|---|
| `--client` | `-c` | Client name. `clients/<name>/master_data` must already exist (run `onboard` first). |
| `--force` | `-f` | Redo every step even when its output already has data. Without it, finished steps are skipped. |

## 1. What it does (at a glance)

```
config.yaml + Excel requirements
        │
        ▼
 Step 1  Check master files ──► clients/<name>/master_data/*.txt (headers only if missing)
 Step 2  Product discovery ───► master_data/product.txt        (uses LLM)
 Step 3  Patient journeys ────► master_data/patient_journey.txt (uses LLM)
 Step 4  Context files ───────► context/<SP>_context.txt        (no LLM)
```

The steps run in this order. If one fails, the command stops with exit code 1 and later steps do not run. Steps that already finished keep their output.

## 2. The steps

### Step 1 – Make sure master files exist
Looks in `clients/<name>/master_data/` for these files:

`prescriber.txt`, `accounts.txt`, `dxcode.txt`, `payer.txt`, `patient_journey.txt`, `product.txt`

Any missing file is created with **only the header line**, copied from `master_files/master_data/` at the project root. A warning lists the files it created. Fill them in if the client needs its own values.

### Step 2 – Product discovery (`product.txt`)
Reads the sheet named by `product_details_sheet` in the main requirement Excel (`main_requirement`). It sends the sheet rows to the LLM, which extracts products. Valid rows are appended to `product.txt`.

- Columns: `id|product|ndc|quantity|daysupply|unitmeasure|transtype|medication`
- NDC must be 11 digits. `transtype` defaults to `COM`.
- Existing rows are not duplicated.
- **Skipped** if `product.txt` already has data rows, unless `--force`.

### Step 3 – Patient journeys (`patient_journey.txt`)
Reads the sheet named by `status_map_sheet`, which lists the valid status/substatus pairs and which SPs support each one. The LLM proposes patient journeys (sequences of statuses). The command validates them and keeps asking until every status/substatus pair is covered, with at most 20 LLM requests per run. It then writes `patient_journey.txt`.

- Journeys are checked against structural rules before they are accepted. Invalid LLM output is retried.
- SP column names in the sheet must match `sp_pharmcodes` in `config.yaml`.
- **Skipped** if `patient_journey.txt` already has data rows, unless `--force`. With `--force` the file is replaced.

### Step 4 – Context files (`context/<SP>_context.txt`)
For every code in `sp_pharmcodes`, writes `clients/<name>/context/<CODE>_context.txt`. This step does **not** use the LLM.

- **One row per scenario.** A scenario is a journey category that is valid for that SP (the journey `pharmcode` is `ALL` or the SP code).
- Each row gets a unique random patient from `master_files/master_data/patients.txt`.
- It also gets random IDs from the prescriber, accounts (matching the SP code), payer, dxcode, product and caregiver files. The client's file is used first; if it is empty, the root file is used.
- **ID prefix shows the source.** `0-` means the id comes from the client's `master_data`; `1-` means it comes from the root `master_files/master_data` (e.g. `0-17` vs `1-17`). Patients are always `1-`. `pharm_id` is decided per SP code: `0-` if the client `accounts.txt` has accounts for that code, otherwise `1-`.
- Some fields are blank on purpose to vary the data: `payer_id_2` (75% blank), `payer_id_3` (blank whenever payer 2 is blank, otherwise 50%) and `dxcode_2` (75% blank).
- **Repeatable.** The random seed is `<client>:<SP code>`, so the same inputs give the same file.
- **All or nothing.** Nothing is written unless every file can be built.
- **Skipped** per SP if its file exists, unless `--force`.

Output columns:

```
id|pharmcode|patient_id|sequence|scenario_code|scenarios_sequence|prescriber_id|
pharm_id|payer_id_1|payer_id_2|payer_id_3|dxcode_1|dxcode_2|caregiver_id|product_id
```

`sequence` is always `0`. There is no transaction id column; for sp_status `generate` adds a `sp_status_run` column (the run counter used in `SpTransactionId`, see [generate.md](generate.md)).

## 3. Inputs and outputs

| You provide | Where |
|---|---|
| Main requirement Excel path, `product_details_sheet`, `status_map_sheet`, `sp_pharmcodes` | `clients/<name>/config.yaml` |
| LLM settings (`FREELLM_BASE_URL`, `FREELLM_API_KEY`, `FREELLM_MODEL`) | `.env` or environment (see [onboard.md](onboard.md#4-debugging)) |
| Optional client-specific master data | `clients/<name>/master_data/*.txt` |

| It produces | Where |
|---|---|
| Master files (headers, products, journeys) | `clients/<name>/master_data/` |
| One context file per SP | `clients/<name>/context/<CODE>_context.txt` |
| Run log | `logs/context_<client>_<YYYYmmdd_HHMMSS>.log` |

## 4. Common failures

| Message (summary) | Cause and fix |
|---|---|
| `Client master_data folder not found` | Client was not onboarded. Run `synth onboard` first. |
| Could not add product data | `config.yaml` still has placeholder values, the Excel or sheet is missing, or the LLM output was invalid. |
| LLM configuration problem | `FREELLM_*` settings are missing. Set them in `.env`. |
| Journeys do not cover these status_map pair(s) | The LLM could not cover every pair within 20 requests. Re-run with `--force`. |
| `'sp_pharmcodes' must be a non-empty list` | Fill in `sp_pharmcodes` in `config.yaml`. |
| No accounts with code `X` | Add accounts with that code to `accounts.txt` (client or root). |
| Only N patients / caregivers but M needed | Master data has fewer unique IDs than the SP has scenarios. Add more rows. |

## 5. For developers

| Piece | Location |
|---|---|
| Command and step orchestration | `src/synth/cli.py` (`context`) |
| Step 1: `ensure_master_files` | `src/synth/services/context.py` |
| Step 2: `run_discover` | `src/synth/services/discover.py` |
| Step 3: `run_journey` | `src/synth/services/journey.py` |
| Step 4: `run_context_files` | `src/synth/services/context_files.py` |
| LLM client | `src/synth/utils/llm.py` |

- Each service raises its own user-facing error (`DiscoverError`, `JourneyError`, `ContextError`). The CLI logs the message and exits with code 1. Other exceptions are logged with a traceback.
- Files are written atomically (temp file, then replace), so a failed run does not leave a half-written file.
- Use `logging.getLogger("synth.<module>")` in new code, or nothing reaches the log file.
