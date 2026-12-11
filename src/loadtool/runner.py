"""Find k6 and run it as a subprocess."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

K6_MIN = (0, 49, 0)
INSTALL_HELP = ("Install k6 with `brew install k6`, or see "
                "https://grafana.com/docs/k6/latest/set-up/install-k6/")
_VERSION_RE = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
GRACEFUL_STOP_TIMEOUT_S = 30


class K6Unavailable(Exception):
    pass


def check_k6(exe: str = "k6") -> tuple[int, int, int]:
    try:
        out = subprocess.run([exe, "version"], capture_output=True, text=True, timeout=30)
    except (FileNotFoundError, PermissionError):
        raise K6Unavailable(f"k6 not found ('{exe}'). {INSTALL_HELP}") from None
    m = _VERSION_RE.search(out.stdout + out.stderr)
    if out.returncode != 0 or not m:
        raise K6Unavailable(f"could not read k6 version from '{exe} version'. {INSTALL_HELP}")
    version = tuple(int(g) for g in m.groups())
    if version < K6_MIN:
        need = ".".join(map(str, K6_MIN))
        have = ".".join(map(str, version))
        raise K6Unavailable(f"k6 {have} is too old; need {need} or newer. {INSTALL_HELP}")
    return version  # type: ignore[return-value]


@dataclass
class K6Result:
    exit_code: int
    interrupted: bool
    raw_path: Path
    summary_path: Path
    dashboard_path: Path | None  # None when k6 skipped it (very short runs)


def _raise_interrupt(signum, frame):
    raise KeyboardInterrupt


def _wait(proc: subprocess.Popen, timeout: float | None = None) -> int:
    return proc.wait(timeout=timeout)


def run_k6(script_path: Path, out_dir: Path, exe: str = "k6") -> K6Result:
    out_dir = Path(out_dir)
    raw = out_dir / "raw.json.gz"
    summary = out_dir / "summary.json"
    dashboard = out_dir / "dashboard.html"
    env = {
        **os.environ,
        "K6_WEB_DASHBOARD": "true",
        "K6_WEB_DASHBOARD_PORT": "-1",  # export only; don't open a local web server
        "K6_WEB_DASHBOARD_EXPORT": str(dashboard),
    }
    cmd = [exe, "run", "--summary-export", str(summary), "--out", f"json={raw}", str(script_path)]
    # Own session: a terminal Ctrl-C reaches only us, and we forward exactly one
    # SIGINT so k6 stops gracefully and flushes its outputs (a second SIGINT
    # would make k6 abort without writing them).
    proc = subprocess.Popen(cmd, env=env, start_new_session=True)
    # Because k6 is in its own session, it would outlive us if we were killed
    # (CI job cancelled, terminal closed). Treat SIGTERM/SIGHUP like Ctrl-C.
    previous = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGHUP):
            previous[sig] = signal.signal(sig, _raise_interrupt)
    interrupted = False
    code = -1
    try:
        try:
            code = _wait(proc)
        except KeyboardInterrupt:
            interrupted = True
            proc.send_signal(signal.SIGINT)
            try:
                code = _wait(proc, GRACEFUL_STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                code = _wait(proc)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if proc.poll() is None:  # never leave k6 generating load behind us
            proc.kill()
            proc.wait()
    return K6Result(exit_code=code, interrupted=interrupted, raw_path=raw,
                    summary_path=summary,
                    dashboard_path=dashboard if dashboard.exists() else None)
