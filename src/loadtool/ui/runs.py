"""One-at-a-time background runs for the UI, plus reading past runs from results/.

Nothing here holds or returns variable values: ``extra_env`` goes straight to
``execute_run`` (and from there only into k6's process environment), and status
and past-run data come from the plan and report.json, which contain none.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Mapping

from loadtool.config import ApiFile
from loadtool.engine import PreparedRun, execute_run
from loadtool.runner import free_port


class RunBusy(Exception):
    def __init__(self) -> None:
        super().__init__("a run is already in progress")


class InvalidRunId(ValueError):
    pass


class RunNotFound(ValueError):
    pass


_IDLE = {"state": "idle", "id": None, "apis": [], "rate": None, "duration_s": None,
         "hosts": [], "started_at": None, "ended_at": None, "port": None, "folder": None,
         "report": None, "error": None}


class RunManager:
    """Runs at most one k6 run at a time in a daemon thread.

    All state lives in ``self._run`` and is only touched under ``self._lock``, so
    request threads can call ``status()`` while the run thread updates it.
    """

    def __init__(self, results_dir: Path, k6: str):
        self._results = Path(results_dir)
        self._k6 = k6
        self._lock = threading.Lock()
        self._run: dict = dict(_IDLE)
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def start(self, api_file: ApiFile, prepared: PreparedRun, extra_env: Mapping[str, str]) -> str:
        with self._lock:
            if self._run["state"] == "running":
                raise RunBusy()
            run_id = uuid.uuid4().hex[:12]
            port = free_port()
            stop = threading.Event()
            plan = prepared.plan
            self._run = {**_IDLE, "state": "running", "id": run_id,
                         "apis": [s.api.name for s in plan.scenarios],
                         "rate": plan.total_rate, "duration_s": plan.duration_s,
                         "hosts": list(prepared.hosts), "started_at": time.time(), "port": port}
            self._stop = stop
            thread = threading.Thread(
                target=self._work, args=(run_id, api_file, prepared, dict(extra_env), port, stop),
                name=f"loadtool-run-{run_id}", daemon=True)
            try:
                thread.start()
            except BaseException:
                self._run, self._stop = dict(_IDLE), None  # never stuck "running" without a thread
                raise
            self._thread = thread
        return run_id

    def _update(self, run_id: str, **fields) -> None:
        with self._lock:
            if self._run["id"] == run_id:
                self._run.update(fields)

    def _work(self, run_id: str, api_file: ApiFile, prepared: PreparedRun,
              extra_env: dict[str, str], port: int, stop: threading.Event) -> None:
        result: dict = {"state": "failed", "error": "run ended unexpectedly"}
        try:
            outcome = execute_run(
                api_file, prepared, self._results, self._k6, extra_env=extra_env,
                dashboard_port=port, stop_event=stop,
                on_started=lambda out: self._update(run_id, folder=out.name))
            report = json.loads((outcome.out_dir / "report.json").read_text())
            code = outcome.k6.exit_code
            if code != 0 and not outcome.k6.interrupted:
                # same rule as `loadtool run` (exit 3): k6 itself failed, e.g. the dashboard
                # port was taken; its (likely empty) report is kept for the record
                result = {"state": "failed", "report": report,
                          "error": f"k6 exited with code {code} (see the terminal for k6's output)"}
            else:
                result = {"state": "finished", "error": None, "report": report}
        except Exception as e:  # never leave the run stuck in "running"
            result = {"state": "failed", "error": str(e) or type(e).__name__}
        finally:
            self._update(run_id, ended_at=time.time(), **result)

    def status(self) -> dict:
        with self._lock:
            run = dict(self._run)
        running = run["state"] == "running"
        elapsed = None
        if run["started_at"] is not None:
            end = time.time() if running else (run["ended_at"] or run["started_at"])
            elapsed = round(max(0.0, end - run["started_at"]), 1)
        return {
            "state": run["state"], "id": run["id"], "apis": run["apis"], "rate": run["rate"],
            "duration_s": run["duration_s"], "hosts": run["hosts"],
            "started_at": run["started_at"], "elapsed_s": elapsed,
            "dashboard_url": f"http://127.0.0.1:{run['port']}" if running else None,
            "folder": run["folder"],
            "report": run["report"] if run["state"] in ("finished", "failed") else None,
            "error": run["error"] if run["state"] == "failed" else None,
        }

    def stop(self) -> bool:
        with self._lock:
            if self._run["state"] != "running" or self._stop is None:
                return False
            self._stop.set()
            return True

    def shutdown(self, timeout: float = 40) -> None:
        """Stop a running k6 (one SIGINT, so the partial report is written) and wait for it."""
        self.stop()
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)


# ---- past runs -------------------------------------------------------------------

def _run_dir(results_dir: Path, run_id: str) -> Path:
    if (not isinstance(run_id, str) or not run_id or "/" in run_id or "\\" in run_id
            or ".." in run_id or run_id.startswith(".") or "\0" in run_id):
        raise InvalidRunId("invalid run id")
    return Path(results_dir) / run_id


def _time(folder: str) -> str | None:
    try:
        return datetime.strptime(folder[:15], "%Y%m%d-%H%M%S").isoformat()
    except ValueError:
        return None


def _status(report: dict) -> str:
    if report.get("interrupted"):
        return "interrupted"
    if report.get("k6_exit_code"):
        return "k6 failed"
    if report.get("breaches"):
        return "breach"
    return "pass" if report.get("thresholds_configured") else "done"


def _read_report(folder: Path) -> dict | None:
    try:
        data = json.loads((folder / "report.json").read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _item(folder: Path, report: dict) -> dict:
    return {
        "id": folder.name, "time": _time(folder.name),
        "apis": [a.get("name") for a in report.get("apis") or [] if isinstance(a, dict)],
        "rate": report.get("total_rate"), "duration_s": report.get("duration_s"),
        "status": _status(report),
    }


def list_past_runs(results_dir: Path) -> list[dict]:
    """Runs with a readable report.json, newest first."""
    root = Path(results_dir)
    if not root.is_dir():
        return []
    items = []
    for folder in root.iterdir():
        if folder.name.startswith(".") or not folder.is_dir():
            continue
        report = _read_report(folder)
        if report is not None:
            items.append(_item(folder, report))
    return sorted(items, key=lambda i: (i["time"] or "", i["id"]), reverse=True)


def read_past_run(results_dir: Path, run_id: str) -> dict:
    """A past run's list item plus its full report. ValueError for a bad or unknown id."""
    folder = _run_dir(results_dir, run_id)
    report = _read_report(folder) if folder.is_dir() else None
    if report is None:
        raise RunNotFound(f"run '{run_id}' not found")
    return {**_item(folder, report), "report": report}


def dashboard_path(results_dir: Path, run_id: str) -> Path:
    """The run's exported k6 dashboard. ValueError for a bad id, RunNotFound if absent."""
    path = _run_dir(results_dir, run_id) / "dashboard.html"
    if not path.is_file():
        raise RunNotFound(f"no dashboard for run '{run_id}'")
    return path
