# Synth web UI

A browser front end for the same pipeline as the CLI. Both use the same `clients/` folder, so a client set up in one
can be continued in the other.

With Confluence configured, client files are stored there; see [confluence.md](confluence.md).

## Run it locally

```powershell
pip install -e ".[web]"
cd web; npm install; npm run build; cd ..
synth-web create-user <name> --admin     # asks for a password (10+ characters)
synth-web serve                          # http://127.0.0.1:8000
```

Run from the project root (or pass `--home <folder>` / set `SYNTH_HOME`). That folder must hold `master_files/` and,
for the LLM steps, `.env` (see [onboard.md](onboard.md#4-debugging)).

Plain HTTP is for `127.0.0.1` only. The browser keeps the sign-in cookie for `http://localhost` / `127.0.0.1` only
when the cookie is not marked `Secure`, which is what `serve` does without a certificate or `--behind-proxy`.

## Using it

| Screen | What it does |
|---|---|
| Clients | Every client with the state of each pipeline step |
| Pipeline | Run each step; shows what is done, out of date, failed or waiting for review |
| Setup | Upload requirement workbooks, choose sheets, list pharmacy codes and inbound files (writes `config.yaml`) |
| Mapping | Review the field to master field mapping. Double-click to edit, tick rows and approve to clear review notes |
| Master data | Client-specific rows; a file without rows uses the shared `master_files/master_data` |
| Files | View, filter, edit and download `config.yaml`, test cases, context and metadata |
| Runs | History, live log, errors with a suggested fix, cancel, run again |
| Generated files | Filter by pharmacy code, file type, product, test case type, name and date; open, edit, download, delete and restore |
| Users | Administrators add, disable and reset users |

Rules:

- One run per client at a time; others queue. `SYNTH_MAX_RUNS` (default 2) limits runs across all clients.
- A client's files cannot be edited while it has a queued or running job.
- If two people edit the same file, the second save is refused and they reload.
- Cancelling a run can leave partial work, for example a mapping done for only some fields. Run it again
  (for mapping: **Map blank fields**).
- Saving Setup rewrites `config.yaml`; comments in that file are not kept.

## Editing files

Every column has a tick-list filter. Tick rows (the header box takes only the filtered rows) to **Set column value**,
**Duplicate** or **Delete**; rows hidden by a filter are never changed. Nothing is written until you save.

| File | What can be changed |
|---|---|
| `config.yaml` | The text itself; comments are kept. Workbook paths must be uploads or stay as they are |
| Generated files | Cells and rows. **Save** overwrites, **Save as copy** writes `<name>_edited_<time>.txt` |
| Validation data | As above; its `_testcase_map.txt` is renumbered when rows are deleted or duplicated |
| Test cases | Cells and rows. A new case gets the next TCID; category, field and result come from lists |
| Context | Cells and rows. Ids come from lists; choosing a scenario sets `scenarios_sequence` |
| Metadata | View only here; edit on the Mapping tab |

- **Delete** on the Generated files tab hides a file by renaming it to `<name>.deleted`; **Show deleted** lists those
  files and restores them. A validation file and its test case map are deleted and restored together.
- Edited generated files are not checked against the metadata again.
- Lines you do not touch are written back unchanged, so `-tc schema` files stay broken in the intended way.
- `testcase --force` and **Rebuild context** replace manual edits.
- Files over 20,000 rows can be viewed (first 20,000) and downloaded, not edited.

## Install on a Windows server

1. Install Python 3.11+ and Node.js, copy the project (for example to `D:\synth`), then:
   ```powershell
   cd D:\synth
   python -m venv .venv
   .venv\Scripts\pip install -e ".[web]"
   cd web; npm ci; npm run build; cd ..
   .venv\Scripts\synth-web create-user <name> --admin
   ```
2. Put `.env` in `D:\synth` and restrict the folder to administrators and the service account: it holds the LLM key,
   client requirements, generated data and logs with full prompts.
3. Get a certificate for the server name from IT, as PEM files.
4. Register the service with [NSSM](https://nssm.cc) (in an elevated prompt):
   ```powershell
   nssm install SynthWeb D:\synth\.venv\Scripts\synth-web.exe serve --host 0.0.0.0 --port 443 --certfile D:\synth\certs\server.pem --keyfile D:\synth\certs\server.key --home D:\synth
   nssm set SynthWeb AppStderr D:\synth\logs\service.log
   nssm set SynthWeb AppStdout D:\synth\logs\service.log
   nssm start SynthWeb
   ```
   Open the port in Windows Firewall. To use IIS or another reverse proxy for HTTPS instead, run
   `serve --behind-proxy` (listens on 127.0.0.1; the proxy must be on the same machine).

Run one instance only. The run queue lives in the server process; after a restart, unfinished runs show as
"Interrupted".

### Backup

Back up `clients\` and `synth_web.db` (users and run history). Neither is in git. With Confluence storage,
`clients\` holds only temporary copies, so `synth_web.db` is the file that matters. A nightly scheduled task:

```powershell
$dest = "E:\backup\synth\$(Get-Date -Format yyyyMMdd)"
New-Item -ItemType Directory -Force $dest | Out-Null
Copy-Item D:\synth\clients $dest -Recurse -Force
& D:\synth\.venv\Scripts\python.exe -c "import sqlite3,sys; sqlite3.connect(r'D:\synth\synth_web.db').backup(sqlite3.connect(sys.argv[1]))" "$dest\synth_web.db"
```

`logs\` (including `logs\web\`, one log per run) grows without limit; delete old files as needed.

## Development

```powershell
synth-web serve            # API on :8000
cd web; npm run dev        # UI with reload on http://localhost:5173, proxying /api
```

| Piece | Location |
|---|---|
| App, sign-in, run queue, pipeline status | `src/synth_web/` |
| API routes | `src/synth_web/routes/` |
| React app | `web/src/` |
| API tests | `test/test_web_api.py` |

Runs are `synth` CLI subprocesses; `SYNTH_LOG_FILE` tells each one where to log. Suggested fixes for errors are the
`HINTS` list in `routes/runs.py`. Command options must be listed in `COMMANDS` in the same file.
