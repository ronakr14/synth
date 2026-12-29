# Synth – Onboarding

Synth is a CLI that generates synthetic test data for client file feeds.

> **Status (as of 2026-12-25):** `onboard`, `discover`, `metadata` (including mapping), `generate` and `testcase` are implemented. `verify` is planned. Moving the per-pharmcode context files (`context/<SP>_context.txt`) from the old `context` command into `generate` is in progress.

## 1. Setup (Windows, PowerShell)

Requires Python 3.11+ (the repo's `.venv` uses 3.15).

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -e .
```

`-e` (editable) means code changes take effect without reinstalling.

To keep client files in Confluence, see [confluence.md](confluence.md).

## 2. Use it

```powershell
synth --help
synth onboard --client <name>
```

| Option | Short | Meaning |
|---|---|---|
| `--client` | `-c` | Client name; becomes the folder `clients/<name>/`. |

`onboard` creates `clients/<name>/` with these sub-folders: `metadata`, `master_data`, `master_rules`, `context`, `output`, `testcase`. `master_data` starts with header-only `prescriber.txt`, `accounts.txt`, `dxcode.txt`, `payer.txt`, `patient_journey.txt` and `product.txt` (headers copied from `master_files/master_data/`). It also writes a `config.yaml` to fill in:

| Key | Fill with |
|---|---|
| `ib_requirement` / `ob_requirement` | Path to the inbound / outbound Excel requirements |
| `main_requirement` | Path to the main requirements Excel |
| `product_details_sheet` | Sheet name in the main requirement that lists products |
| `status_map_sheet` | Sheet name in the main requirement with status/substatus combinations and per-SP availability (used by `discover` to generate `patient_journey.txt`) |
| `sp_pharmcodes` | List of specialty-pharmacy codes (must match the SP column names in the status map sheet) |

It fails (exit code 1) if `clients/<name>` already exists. To redo, delete that folder. If a master file cannot be created (for example the root header file in `master_files/master_data/` is missing), the error is logged, the other files are still created, and `discover` retries the missing ones. The placeholder values (`add ...`) in `config.yaml` are rejected by later commands until you replace them; `ib:` (product -> filetype -> pharmcode -> sheet, used by `metadata`/`generate`) is added by hand, see [metadata.md](metadata.md).

Run from the project root: all paths (`clients/`, `logs/`) are relative to the current directory.

### Pipeline (see `docs/commands.txt`)

`onboard` → `discover` → `metadata` → `generate` / `testcase` → `verify` (planned)

| Command | Purpose | Doc |
|---|---|---|
| `onboard` | Folder structure, `config.yaml`, header-only master files | this page |
| `discover` | Products and patient journeys (LLM) | [discover.md](discover.md) |
| `metadata` | Field metadata YAML from the inbound Excel requirements (LLM) | [metadata.md](metadata.md) |
| `generate` | Fill master-data fields of an inbound file | [generate.md](generate.md) |
| `verify` | Verify generated data against test cases (planned) | – |
| `testcase` | Generate ingestion-specific test cases from the metadata | [testcase.md](testcase.md) |
| `sync` | Fetch and save a client's files in Confluence | [confluence.md](confluence.md) |

## 3. Project layout

```
src/synth/cli.py                          Typer app + commands (entry point: `synth`)
src/synth/utils/logging_setup.py          Per-run logging
src/synth/utils/llm.py                    OpenAI-compatible LLM client (retries, usage summary)
src/synth/services/onboard.py             onboard
src/synth/services/context.py             missing master files (header only); used by onboard and discover
src/synth/services/discover.py            discover: product.txt from the product sheet (LLM)
src/synth/services/journey.py             discover: patient_journey.txt from the status map (LLM)
src/synth/services/context_files.py       context/<SP>_context.txt (to be called from generate)
src/synth/services/metadata.py            metadata (LLM)
src/synth/services/mapping.py             metadata stage 2: field -> master field (LLM)
src/synth/services/generate*.py           generate (no LLM); generate_sp_status.py = computed sp_status fields
master_files/master_data/                 Root master data (pipe-delimited) used when a client has no own rows,
                                          plus master_fields.txt (targets for the metadata mapping stage)
clients/                                  Created by `onboard`, one folder per client
logs/                                     One log file per run
docs/                                     Documentation
```

## 4. Debugging

**Logs.** Every command writes `logs/<command>_<client>_<YYYYmmdd_HHMMSS>.log` with DEBUG and above. The console shows INFO and above on stderr. `logs/` is git-ignored because it can hold prompts and client data.

**Logger names.** Handlers are attached to the logger named `synth`. Use `logging.getLogger("synth.<module>")` in new code. A logger with any other name writes nothing to the log file or console. Each log line is `time | level | logger | message`; every LLM request is tagged `[<id>]` so its attempts, token usage and full prompt/response (DEBUG) can be found together.

**Run in the debugger.** `cli.py` ends with `if __name__ == "__main__": app()`, so you can run it directly:

```powershell
python -m synth.cli onboard -c demo
```

In VS Code, set a breakpoint in `cli.py` and launch with that module and those args.

**LLM settings (used by `discover` and `metadata`).** It reads `.env` (found from the current directory upward) and the environment. Existing environment variables win over `.env`.

| Variable | Required | Default |
|---|---|---|
| `FREELLM_BASE_URL` | yes | – |
| `FREELLM_API_KEY` | yes | – |
| `FREELLM_MODEL` | yes | – |
| `LLM_TIMEOUT_S` | no | 180 |
| `LLM_MAX_ATTEMPTS` | no | 3 |

`.env` is git-ignored. Never commit it.
