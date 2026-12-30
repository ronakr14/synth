# Synth – `discover` command

`synth discover` fills the client's master data that comes from the requirements Excel, using the LLM: the **products** (`product.txt`) and the **patient journeys** (`patient_journey.txt`).

Run it after `onboard` and after you have filled in `clients/<name>/config.yaml`. See [onboard.md](onboard.md) for setup. `onboard` already creates the header-only master files; `discover` re-creates any that are missing.

```powershell
synth discover -c <name>               # both steps (each skipped if its file already has rows)
synth discover -c <name> -p            # product only
synth discover -c <name> -st -cd       # patient journey only, with status codes
synth discover -c <name> -pf -stf      # regenerate both even if they have rows
```

| Option | Short | Meaning |
|---|---|---|
| `--client` | `-c` | Client name. `clients/<name>/master_data` must already exist (run `onboard` first). |
| `--product` | `-p` | Generate `product.txt`. Skipped if it already has rows. |
| `--product-force` | `-pf` | Generate `product.txt` even if it has rows. |
| `--status` | `-st` | Generate `patient_journey.txt`. Skipped if it already has rows. |
| `--status-force` | `-stf` | Generate `patient_journey.txt` even if it has rows. |
| `--code` | `-cd` | With `-st`/`-stf`: write `statuscode`/`substatuscode` from the status map sheet instead of status/substatus names. |

With no step flag (`-p -pf -st -stf`) both steps run. With any step flag, only the flagged steps run, in this order. If one fails, the command stops with exit code 1 and later steps do not run. A step that already finished keeps its output.

> The per-SP context files (`context/<SP>_context.txt`) used to be created here with `-sp`/`-spf`. That step is moving to `generate`.

## 1. What it does (at a glance)

```
config.yaml + Excel requirements
        │
        ▼
 Step 0  Check master files ──► clients/<name>/master_data/*.txt (headers only if missing)
 Step 1  Product discovery ───► master_data/product.txt        (uses LLM)
 Step 2  Patient journeys ────► master_data/patient_journey.txt (uses LLM)
```

### Step 0 – Make sure master files exist
`onboard` creates these files in `clients/<name>/master_data/`, each with only the header line copied from `master_files/master_data/`:

`prescriber.txt`, `accounts.txt`, `dxcode.txt`, `payer.txt`, `patient_journey.txt`, `product.txt`

`discover` runs the same check first, so clients onboarded earlier still work. A warning lists any files it had to create. Fill them in if the client needs its own values.

### Step 1 – Product discovery (`product.txt`)
Reads the sheet named by `product_details_sheet` in the main requirement Excel (`main_requirement`). It sends the sheet rows to the LLM, which extracts products. Valid rows are appended to `product.txt`.

- Columns: `id|product|ndc|quantity|daysupply|unitmeasure|transtype|medication`
- NDC must be 11 digits. `transtype` defaults to `COM`.
- If the sheet gives no value, `quantity` and `daysupply` default to `1` and `unitmeasure` to `tablet`.
- Existing rows are not duplicated.
- **Skipped** if `product.txt` already has data rows, unless `-pf`.

### Step 2 – Patient journeys (`patient_journey.txt`)
Reads the sheet named by `status_map_sheet`, which lists the valid status/substatus pairs and which SPs support each one. The LLM proposes patient journeys (sequences of statuses). The command validates them and keeps asking until every status/substatus pair is covered. Each request is for one pharmacy, and the run is capped at 20 requests or two per 12 pairs, whichever is higher. It then writes `patient_journey.txt` and `journey_roles.json`.

- **Client values are never changed.** Status and substatus are written exactly as in the sheet (outer spaces aside). Pairs that differ only in letter case stay separate; repeated pairs have their pharmacy flags combined. The LLM refers to pairs by id, so it cannot alter them.
- **Start and shipment pairs.** Journeys start with `PENDING/NEW`, and `ACTIVE/SHIPMENT` marks a shipment. A pharmacy without one of these gets the closest pair from its own list, chosen by the LLM and logged as a warning. `journey_roles.json` records the choice so `generate` treats it the same way. A pharmacy with only a shipment pair starts its journey with it; one with no `ACTIVE` pair gets only cancelled journeys.
- A value containing `|` or a line break stops the run; correct the sheet.

- Journeys are checked against structural rules before they are accepted. Invalid LLM output is retried.
- SP column names in the sheet must match `sp_pharmcodes` in `config.yaml`.
- **Skipped** if `patient_journey.txt` already has data rows, unless `-stf`. With `-stf` the file is replaced.

## 2. Inputs and outputs

| You provide | Where |
|---|---|
| Main requirement Excel path, `product_details_sheet`, `status_map_sheet`, `sp_pharmcodes` | `clients/<name>/config.yaml` |
| LLM settings (`FREELLM_BASE_URL`, `FREELLM_API_KEY`, `FREELLM_MODEL`) | `.env` or environment (see [onboard.md](onboard.md#4-debugging)) |
| Optional client-specific master data | `clients/<name>/master_data/*.txt` |

| It produces | Where |
|---|---|
| Master files (headers, products, journeys) | `clients/<name>/master_data/` |
| Run log | `logs/discover_<client>_<YYYYmmdd_HHMMSS>.log` |

## 3. Log and console

Log: `logs/discover_<client>_<YYYYmmdd_HHMMSS>.log` (LLM prompts and responses at DEBUG; the console shows INFO and above).

- Start: `discover start: client=... steps=product+journey force=none use_codes=False`.
- A WARNING lists any master files that were missing and re-created with headers only.
- Product step: sheet and columns read, the LLM request(s), then `product.txt: N new row(s) added` or why nothing was added (`use -pf to re-extract`).
- Journey step: `status_map` clean-up warnings (skipped rows), the start and shipment pair per pharmacy, `Request N of at most M: ... pair(s) uncovered`, then `patient_journey.txt: N row(s) written` or `unchanged` (`use -stf to regenerate`).
- A failure is logged as an ERROR with the reason, the command exits with code 1, and later steps do not run.

## 4. Common failures

| Message (summary) | Cause and fix |
|---|---|
| `Client master_data folder not found` | Client was not onboarded. Run `synth onboard` first. |
| Could not add product data | `config.yaml` still has placeholder values, the Excel or sheet is missing, or the LLM output was invalid. |
| LLM configuration problem | `FREELLM_*` settings are missing. Set them in `.env`. |
| Journeys do not cover these status_map pair(s) | The LLM could not cover every pair within the request cap. Re-run with `-stf`. |

## 5. For developers

| Piece | Location |
|---|---|
| Command and step orchestration | `src/synth/cli.py` (`discover`) |
| Master files: `ensure_master_files` (called by `onboard` and `discover`) | `src/synth/services/context.py` |
| Step 1: `run_discover` | `src/synth/services/discover.py` |
| Step 2: `run_journey` | `src/synth/services/journey.py` |
| LLM client | `src/synth/utils/llm.py` |

- Each service raises its own user-facing error (`DiscoverError`, `JourneyError`). The CLI logs the message and exits with code 1. Other exceptions are logged with a traceback.
- Files are written atomically (temp file, then replace), so a failed run does not leave a half-written file.
- Use `logging.getLogger("synth.<module>")` in new code, or nothing reaches the log file.
