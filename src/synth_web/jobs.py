"""Runs CLI commands as subprocesses: one active run per client, a global cap on concurrent runs."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from fastapi import HTTPException

from synth_web.db import Database, now

RUN_LOG_DIR = Path("logs") / "web"
ACTIVE = ("queued", "running")


def log_path(run_id: int) -> Path:
    """The synth log file of a run."""
    return RUN_LOG_DIR / f"run_{run_id}.log"


def output_capture_path(run_id: int) -> Path:
    """stdout/stderr of a run: catches what fails before logging is set up."""
    return RUN_LOG_DIR / f"run_{run_id}.out"


class JobManager:
    """Queue and runner. Edits to a client's files go through ``editing`` so they never overlap a run."""

    def __init__(self, db: Database, max_concurrent: int = 2) -> None:
        self.db = db
        self.max_concurrent = max_concurrent
        self._lock = threading.RLock()
        self._processes: dict[int, subprocess.Popen] = {}
        self._running: dict[int, str] = {}  # run id -> client
        self._closed = False
        db.execute("UPDATE runs SET status = 'interrupted', finished = ? WHERE status IN ('queued', 'running')", now())

    def active_run(self, client: str) -> dict[str, Any] | None:
        return self.db.one(
            "SELECT * FROM runs WHERE client = ? AND status IN ('queued', 'running') ORDER BY id LIMIT 1", client
        )

    @contextmanager
    def editing(self, client: str) -> Iterator[None]:
        """Hold while writing a client's files; 409 if the client has a queued or running job."""
        with self._lock:
            run = self.active_run(client)
            if run:
                raise HTTPException(409, f"A '{run['command']}' run is {run['status']} for this client. Wait for it to finish or cancel it.")
            yield

    def command_line(self, client: str, command: str, argv: list[str]) -> list[str]:
        return [sys.executable, "-m", "synth.cli", command, "-c", client, *argv]

    def submit(self, client: str, command: str, argv: list[str], username: str) -> int:
        with self._lock:
            run_id = self.db.execute(
                "INSERT INTO runs (client, command, args, status, username, created) VALUES (?, ?, ?, 'queued', ?, ?)",
                client, command, json.dumps(argv), username, now(),
            )
            self._dispatch()
        return run_id

    def cancel(self, run_id: int) -> None:
        with self._lock:
            run = self.db.one("SELECT status FROM runs WHERE id = ?", run_id)
            if not run or run["status"] not in ACTIVE:
                raise HTTPException(409, "Run is not queued or running")
            self.db.execute("UPDATE runs SET status = 'cancelled', finished = ? WHERE id = ?", now(), run_id)
            process = self._processes.get(run_id)
            if process:
                process.kill()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self.db.execute("UPDATE runs SET status = 'interrupted', finished = ? WHERE status IN ('queued', 'running')", now())
            for process in self._processes.values():
                process.kill()

    def _dispatch(self) -> None:
        """Start queued runs while there is capacity. Caller holds the lock."""
        if self._closed:
            return
        for run in self.db.query("SELECT * FROM runs WHERE status = 'queued' ORDER BY id"):
            if len(self._running) >= self.max_concurrent:
                return
            # a cancelled process still counts until it has exited
            if run["client"] in self._running.values():
                continue
            self._start(run)

    def _start(self, run: dict[str, Any]) -> None:
        run_id = run["id"]
        RUN_LOG_DIR.mkdir(parents=True, exist_ok=True)
        # run ids restart if the database is replaced; never append to an older run's log
        log_path(run_id).unlink(missing_ok=True)
        env = {**os.environ, "SYNTH_LOG_FILE": str(log_path(run_id)), "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}
        argv = self.command_line(run["client"], run["command"], json.loads(run["args"]))
        try:
            with output_capture_path(run_id).open("wb") as capture:
                process = subprocess.Popen(argv, env=env, stdout=capture, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        except OSError as exc:
            output_capture_path(run_id).write_text(f"Could not start the run: {exc}", encoding="utf-8")
            self.db.execute("UPDATE runs SET status = 'failed', finished = ? WHERE id = ?", now(), run_id)
            return
        self._processes[run_id] = process
        self._running[run_id] = run["client"]
        self.db.execute("UPDATE runs SET status = 'running', started = ? WHERE id = ?", now(), run_id)
        threading.Thread(target=self._wait, args=(run_id, process), daemon=True).start()

    def _wait(self, run_id: int, process: subprocess.Popen) -> None:
        code = process.wait()
        with self._lock:
            self._processes.pop(run_id, None)
            self._running.pop(run_id, None)
            if self._closed:
                return
            self.db.execute(
                "UPDATE runs SET exit_code = ?, "
                "status = CASE WHEN status = 'running' THEN ? ELSE status END, "
                "finished = COALESCE(finished, ?) WHERE id = ?",
                code, "succeeded" if code == 0 else "failed", now(), run_id,
            )
            self._dispatch()
