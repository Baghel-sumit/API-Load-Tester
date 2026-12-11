import os
import socket
import threading
import time

import pytest

import loadtool.runner as runner
from loadtool.runner import K6Unavailable, check_k6, free_port, run_k6


@pytest.fixture
def script(tmp_path):
    p = tmp_path / "script.js"
    p.write_text("// test")
    return p


def test_check_k6_versions(fake_k6, monkeypatch):
    assert check_k6(fake_k6) == (0, 52, 0)
    monkeypatch.setenv("FAKE_VERSION", "k6 v2.4.0 (commit/devel, go1.27.4, darwin/arm64)")
    assert check_k6(fake_k6) == (2, 4, 0)


def test_check_k6_too_old(fake_k6, monkeypatch):
    monkeypatch.setenv("FAKE_VERSION", "k6 v0.45.1 (go1.20)")
    with pytest.raises(K6Unavailable, match="0.49"):
        check_k6(fake_k6)


def test_check_k6_unparseable(fake_k6, monkeypatch):
    monkeypatch.setenv("FAKE_VERSION", "something else")
    with pytest.raises(K6Unavailable):
        check_k6(fake_k6)


def test_check_k6_missing():
    with pytest.raises(K6Unavailable, match="brew install k6"):
        check_k6("/nonexistent/k6")


def test_run_k6_paths_and_exit(fake_k6, script, tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    args_file = tmp_path / "args.txt"
    monkeypatch.setenv("FAKE_ARGS_FILE", str(args_file))
    r = run_k6(script, out, exe=fake_k6)
    assert r.exit_code == 0 and not r.interrupted
    assert r.raw_path == out / "raw.json.gz" and r.raw_path.exists()
    assert r.summary_path == out / "summary.json" and r.summary_path.exists()
    assert r.dashboard_path == out / "dashboard.html"
    recorded = args_file.read_text()
    assert "dash=true" in recorded and "port=-1" in recorded
    assert f"export={out / 'dashboard.html'}" in recorded


def test_run_k6_no_dashboard_for_short_runs(fake_k6, script, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_NO_DASHBOARD", "1")
    assert run_k6(script, tmp_path, exe=fake_k6).dashboard_path is None


def test_run_k6_nonzero_exit(fake_k6, script, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_EXIT", "107")
    r = run_k6(script, tmp_path, exe=fake_k6)
    assert r.exit_code == 107 and not r.interrupted


def test_run_k6_interrupt_forwards_one_sigint(fake_k6, script, tmp_path, monkeypatch):
    signal_file = tmp_path / "sig.txt"
    monkeypatch.setenv("FAKE_SLEEP", "20")
    monkeypatch.setenv("FAKE_SIGNAL_FILE", str(signal_file))
    ready = tmp_path / "ready"
    monkeypatch.setenv("FAKE_READY_FILE", str(ready))
    real_wait = runner._wait
    calls = {"n": 0}

    def wait_then_ctrl_c(proc, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            deadline = time.time() + 10
            while not ready.exists() and time.time() < deadline:
                time.sleep(0.02)  # wait until the fake k6 has installed its SIGINT trap
            raise KeyboardInterrupt
        return real_wait(proc, timeout)

    monkeypatch.setattr(runner, "_wait", wait_then_ctrl_c)
    r = run_k6(script, tmp_path, exe=fake_k6)
    assert r.interrupted
    assert signal_file.read_text().strip() == "SIGINT"
    assert r.raw_path.exists()  # k6 got to flush its outputs


DRIVER = """
import sys
from pathlib import Path
from loadtool.runner import run_k6
r = run_k6(Path(sys.argv[1]), Path(sys.argv[2]), exe=sys.argv[3])
print("interrupted" if r.interrupted else "finished", flush=True)
"""


@pytest.mark.parametrize("sig", ["SIGTERM", "SIGHUP"])
def test_terminating_loadtool_stops_k6(fake_k6, script, tmp_path, monkeypatch, sig):
    import os, signal, subprocess, sys
    signal_file = tmp_path / "sig.txt"
    ready = tmp_path / "ready"
    env = {**os.environ, "FAKE_SLEEP": "20", "FAKE_SIGNAL_FILE": str(signal_file),
           "FAKE_READY_FILE": str(ready)}
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER)
    p = subprocess.Popen([sys.executable, str(driver), str(script), str(tmp_path), fake_k6],
                         env=env, stdout=subprocess.PIPE, text=True)
    deadline = time.time() + 10
    while not ready.exists() and time.time() < deadline:
        time.sleep(0.02)
    p.send_signal(getattr(signal, sig))
    out, _ = p.communicate(timeout=15)
    assert signal_file.read_text().strip() == "SIGINT"   # k6 was told to stop
    assert "interrupted" in out


def test_run_k6_extra_env_and_dashboard_port(fake_k6, script, tmp_path, monkeypatch):
    args_file = tmp_path / "args.txt"
    monkeypatch.setenv("FAKE_ARGS_FILE", str(args_file))
    monkeypatch.delenv("LT_TEST_TOKEN", raising=False)
    run_k6(script, tmp_path, exe=fake_k6, extra_env={"LT_TEST_TOKEN": "s3cret"}, dashboard_port=5665)
    rec = args_file.read_text()
    assert "token=s3cret" in rec and "port=5665" in rec and "host=127.0.0.1" in rec
    assert "LT_TEST_TOKEN" not in os.environ


def test_run_k6_stop_event(fake_k6, script, tmp_path, monkeypatch):
    sig, ready = tmp_path / "sig", tmp_path / "ready"
    monkeypatch.setenv("FAKE_SLEEP", "30")
    monkeypatch.setenv("FAKE_SIGNAL_FILE", str(sig))
    monkeypatch.setenv("FAKE_READY_FILE", str(ready))
    stop = threading.Event()
    box = {}
    t = threading.Thread(target=lambda: box.update(r=run_k6(script, tmp_path, exe=fake_k6, stop_event=stop)))
    t.start()
    _wait_ready(ready)
    stop.set()
    t.join(10)
    assert not t.is_alive() and box["r"].interrupted
    assert sig.read_text().strip() == "SIGINT"


def _wait_ready(ready):
    for _ in range(100):
        if ready.exists():
            return
        time.sleep(0.05)
    pytest.fail("fake k6 never became ready")


def test_run_k6_stop_event_kills_when_graceful_stop_times_out(fake_k6, script, tmp_path, monkeypatch):
    sig, ready = tmp_path / "sig", tmp_path / "ready"
    monkeypatch.setenv("FAKE_SLEEP", "30")
    monkeypatch.setenv("FAKE_IGNORE_INT", "1")
    monkeypatch.setenv("FAKE_SIGNAL_FILE", str(sig))
    monkeypatch.setenv("FAKE_READY_FILE", str(ready))
    monkeypatch.setattr(runner, "GRACEFUL_STOP_TIMEOUT_S", 0.5)
    stop = threading.Event()
    box = {}
    t = threading.Thread(target=lambda: box.update(r=run_k6(script, tmp_path, exe=fake_k6, stop_event=stop)))
    t.start()
    _wait_ready(ready)
    stop.set()
    t.join(10)
    assert not t.is_alive() and box["r"].interrupted
    assert sig.read_text().strip() == "SIGINT"


def test_run_k6_extra_env_cannot_override_managed_dashboard_keys(fake_k6, script, tmp_path, monkeypatch):
    args_file = tmp_path / "args.txt"
    monkeypatch.setenv("FAKE_ARGS_FILE", str(args_file))
    run_k6(script, tmp_path, exe=fake_k6, dashboard_port=5665,
           extra_env={"K6_WEB_DASHBOARD_HOST": "0.0.0.0", "K6_WEB_DASHBOARD_PORT": "1",
                      "K6_WEB_DASHBOARD_EXPORT": str(tmp_path / "evil.html")})
    rec = args_file.read_text()
    assert "host=127.0.0.1" in rec and "port=5665" in rec
    assert f"export={tmp_path / 'dashboard.html'}" in rec


def test_free_port_is_bindable():
    p = free_port()
    with socket.socket() as s:
        s.bind(("127.0.0.1", p))
