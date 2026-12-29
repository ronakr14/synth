# Synth – Confluence storage

With Confluence configured, each client's files live there. `clients/<name>/` is a temporary copy that the CLI and
web console share and keep in step for you. Without `CONFLUENCE_ROOT_PAGE_ID`, Synth works with local folders only.

## Settings (`.env`)

| Variable | Required | Meaning |
|---|---|---|
| `CONFLUENCE_ROOT_PAGE_ID` | yes | ID of the folder that holds the client pages (despite the name, a folder ID) |
| `CONFLUENCE_BASE_URL` | yes | `https://<site>.atlassian.net` |
| `CONFLUENCE_EMAIL` | yes | Account that owns the token |
| `CONFLUENCE_API_TOKEN` | yes | Scoped API token. It expires, at most 365 days after creation |
| `CONFLUENCE_CLOUD_ID` | no | Read from the site if empty |
| `CONFLUENCE_SPACE_KEY` | no | Space of the root folder, default `PROM` |

Token scopes: `read:space`, `read:page`, `write:page`, `read:hierarchical-content`, `read:content-details`,
`read:attachment`, `write:attachment`, `delete:attachment` (each ending `:confluence`).

Anyone who can view the pages can read the client's requirements and data.

## Layout

A client `<name>` is the page `synth-<name>` directly in the root folder.

| Page | Attachments (local folder) |
|---|---|
| `synth-<name>` | requirement `.xlsx` (`requirements/`) |
| `synth-<name> - Setup` | `config.yaml`, `master_data__*`, `master_rules__*` |
| `synth-<name> - Metadata` | `metadata/inbound/` |
| `synth-<name> - Test cases` | `testcase/` |
| `synth-<name> - Output` | `output/` |
| `synth-<name> - Context` | `context/` |

Each page shows a list of its files; click one to preview it. Pages created by hand or earlier get the list at the
next `synth sync`, only if the page is empty.

Synth writes only to these pages. It never changes folders or deletes pages. Shared `master_files/`, `logs/` and
`synth_web.db` stay on the machine.

## Using it

- `synth onboard -c <name>` creates the pages. The other commands fetch first and save afterwards.
- To add or replace a requirement workbook, attach it to `synth-<name>` (or upload it on the web Setup page).
  `config.yaml` refers to it as `clients/<name>/requirements/<file>.xlsx`.
- To edit a file by hand: `synth sync -c <name>` (keeps a local copy), edit it, then run `synth sync -c <name>` again.
- To move an existing local client to Confluence: `synth sync -c <name> --keep-local`. Workbooks that `config.yaml`
  references elsewhere on disk are copied into `requirements/` and the paths updated.
- Deleting a file from a local copy also removes its attachment at the next sync (it goes to the space trash).

## When something goes wrong

| Message | What to do |
|---|---|
| Changed both in Confluence and locally | `synth sync -c <name> --keep-local` or `--keep-confluence` |
| Not saved to Confluence; the local copy is kept | Nothing is lost. The next command, page view or `synth sync` saves it |
| Client is busy | Another run or edit holds it. Try again when it finishes |
| HTTP 401 `scope does not match` | The token lacks a scope listed above |
| HTTP 401 or 403 otherwise | Token expired or the account cannot edit the pages |

## Temporary copies

- The CLI removes a copy it created once everything is saved. A folder that was already there stays.
- The web server removes copies unused for `SYNTH_CACHE_TTL_MIN` minutes (default 60).
- A copy with unsaved changes, a conflict or a file Synth does not manage is never removed.
- Web pages check Confluence at most every 30 seconds; **Refresh from Confluence** checks at once.
