"""Start, watch and cancel pipeline runs."""
from __future__ import annotations

import json
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from synth_web.auth import User, current_user
from synth_web.jobs import log_path, output_capture_path
from synth_web.workspace import client_dir

router = APIRouter(prefix="/api")

# command -> (boolean options, text options, required text options)
COMMANDS: dict[str, tuple[dict[str, str], dict[str, str], tuple[str, ...]]] = {
    "discover": (
        {"product": "-p", "product_force": "-pf", "status": "-st", "status_force": "-stf", "code": "-cd"}, {}, (),
    ),
    "metadata": ({"force": "--force", "map": "--map"}, {"product": "-p", "filetype": "-ft", "pharmcode": "-ph"}, ()),
    "testcase": ({"force": "--force"}, {"product": "-p", "filetype": "-ft", "pharmcode": "-ph"}, ("product", "filetype")),
    "generate": ({}, {"product": "-p", "filetype": "-ft", "pharmcode": "-ph", "testcase": "-tc"}, ()),
}
_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

_LOG_LINE = re.compile(r"^\d{4}-\d\d-\d\d [\d:,]+ \| (\w+)\s*\| ([\w.]+) \| (.*)$")
MAX_CHUNK = 512 * 1024

# first match wins: (pattern in an error message, what to do about it)
HINTS = (
    (r"Changed both in Confluence and locally", "Someone changed the same file in both places. An administrator must run 'synth sync' with --keep-local or --keep-confluence on the server."),
    (r"is not in Confluence", "The client's page is missing in Confluence. Ask an administrator to upload it with 'synth sync --keep-local'."),
    (r"CERTIFICATE_VERIFY_FAILED|HTTP 401|HTTP 403", "Confluence refused the server's sign-in. Ask an administrator to check the Confluence settings and token in .env."),
    (r"Confluence|is busy", "Saving to or reading from Confluence did not work. Run it again in a moment; nothing is lost."),
    (r"context file looks stale", "The patient journeys changed. On the Files tab choose 'Rebuild context', then generate again."),
    (r"has no value in '(status|substatus)' ", "Open the Mapping tab and clear or correct the master field of the field named above. It may not be a patient journey field at all."),
    (r"discover -stf -cd", "On the Pipeline tab run Discover again with 'Regenerate journeys' and 'Write status codes instead of names' (under Advanced)."),
    (r"LLM configuration problem|Missing LLM settings", "The server's LLM settings are missing or wrong. Ask an administrator to check the .env file."),
    (r"LLM (failed|request)|APIConnectionError|RateLimitError|APITimeoutError", "The AI service did not answer properly. Wait a moment and run it again."),
    (r"Test case file not found", "Build the test cases first, then generate."),
    (r"Metadata file not found|not complete", "Build the metadata first."),
    (r"--map", "Run the field mapping, then review it."),
    (r"header", "Check the header row of the requirement sheet against the expected headers in the log, fix the Excel file and upload it again."),
    (r"[Ss]heet .* not found", "Pick the correct sheet on the Setup page."),
    (r"config\.yaml|not filled in", "Complete the Setup page."),
    (r"do not cover", "Run Discover again with 'Regenerate journeys'."),
    (r"Permission|being used by another process", "A file is open or locked on the server. Close it and run again."),
)


class RunRequest(BaseModel):
    command: str
    options: dict[str, bool | str | None] = {}


def build_argv(command: str, options: dict) -> list[str]:
    """CLI arguments for the request; 400 on anything that is not a known option with a plain value."""
    if command not in COMMANDS:
        raise HTTPException(400, f"Unknown command '{command}'")
    flags, values, required = COMMANDS[command]
    argv: list[str] = []
    for key, value in options.items():
        if key in flags and isinstance(value, bool):
            if value:
                argv.append(flags[key])
        elif key in values and (value is None or isinstance(value, str)):
            if value:
                if not _VALUE.fullmatch(value):
                    raise HTTPException(400, f"Invalid value for {key}")
                argv += [values[key], value]
        else:
            raise HTTPException(400, f"Unknown option '{key}' for {command}")
    missing = [k for k in required if not options.get(k)]
    if missing:
        raise HTTPException(400, f"{command} needs: {', '.join(missing)}")
    return argv


def _run_or_404(request: Request, run_id: int) -> dict:
    run = request.app.state.db.one("SELECT * FROM runs WHERE id = ?", run_id)
    if not run:
        raise HTTPException(404, "Run not found")
    return {**run, "args": json.loads(run["args"])}


def _errors(run_id: int, status: str) -> list[dict]:
    """ERROR lines of a failed run, each with a suggested next action when one is known."""
    if status not in ("failed", "succeeded"):
        return []
    messages: list[str] = []
    path = log_path(run_id)
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            match = _LOG_LINE.match(line)
            if match and match[1] in ("ERROR", "CRITICAL"):
                messages.append(match[3])
    if status == "failed" and not messages:
        capture = output_capture_path(run_id)
        tail = capture.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-8:] if capture.is_file() else []
        messages = ["\n".join(tail)] if tail else ["The run failed without an error message."]
    result = []
    for message in messages[-10:]:
        hint = next((text for pattern, text in HINTS if re.search(pattern, message)), None)
        result.append({"message": message, "hint": hint})
    return result


@router.post("/clients/{client}/runs")
def start_run(client: str, body: RunRequest, request: Request, user: User = Depends(current_user)) -> dict:
    client_dir(client)
    argv = build_argv(body.command, body.options)
    return {"id": request.app.state.jobs.submit(client, body.command, argv, user.username)}


@router.get("/clients/{client}/runs")
def list_runs(client: str, request: Request, _: User = Depends(current_user)) -> list[dict]:
    client_dir(client)
    rows = request.app.state.db.query("SELECT * FROM runs WHERE client = ? ORDER BY id DESC LIMIT 50", client)
    return [{**r, "args": json.loads(r["args"])} for r in rows]


@router.get("/runs/{run_id}")
def get_run(run_id: int, request: Request, _: User = Depends(current_user)) -> dict:
    run = _run_or_404(request, run_id)
    return {**run, "errors": _errors(run_id, run["status"])}


@router.get("/runs/{run_id}/log")
def get_log(
    run_id: int, request: Request, offset: int = 0, level: str = "INFO", debug: bool = False,
    _: User = Depends(current_user),
) -> dict:
    """Log lines from byte ``offset``. ``level`` is the level of the previous chunk's last record, because
    continuation lines (prompts, tracebacks) belong to the record above them."""
    _run_or_404(request, run_id)
    path = log_path(run_id)
    lines: list[dict] = []
    if not path.is_file():
        return {"lines": lines, "offset": 0, "level": level, "more": False}
    with path.open("rb") as fh:
        fh.seek(max(offset, 0))
        chunk = fh.read(MAX_CHUNK)
    end = chunk.rfind(b"\n") + 1
    if not end and len(chunk) == MAX_CHUNK:
        end = len(chunk)  # one enormous line
    for text in chunk[:end].decode("utf-8", errors="replace").splitlines():
        match = _LOG_LINE.match(text)
        if match:
            level, text = match[1], f"{match[3]}"
        if debug or level != "DEBUG":
            lines.append({"level": level, "text": text})
    return {"lines": lines, "offset": max(offset, 0) + end, "level": level, "more": len(chunk) == MAX_CHUNK}


@router.post("/runs/{run_id}/rerun")
def rerun(run_id: int, request: Request, user: User = Depends(current_user)) -> dict:
    """Start the same command with the same arguments again."""
    run = _run_or_404(request, run_id)
    client_dir(run["client"])
    return {"id": request.app.state.jobs.submit(run["client"], run["command"], run["args"], user.username)}


@router.post("/runs/{run_id}/cancel")
def cancel_run(run_id: int, request: Request, _: User = Depends(current_user)) -> dict:
    _run_or_404(request, run_id)
    request.app.state.jobs.cancel(run_id)
    return {}
