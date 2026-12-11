import json
import threading
import time

import pytest

from loadtool import safety
from loadtool.engine import RunRequest, prepare_run
from loadtool.ui.app import create_app
from loadtool.ui.runs import RunBusy, RunManager, list_past_runs, read_past_run
from helpers import authed_client, make_api, make_file, wait_state


@pytest.fixture(autouse=True)
def no_user_config(tmp_path, monkeypatch):
    monkeypatch.setattr(safety, "USER_CONFIG", tmp_path / "missing-config.yaml")


@pytest.fixture
def cols(tmp_path):
    d = tmp_path / "cols"
    d.mkdir()
    return d


@pytest.fixture
def c(tmp_path, cols, fake_k6):
    app = create_app(cols, tmp_path / "res", fake_k6, "K", 8089, {})
    with authed_client(app) as client:
        yield client


@pytest.fixture
def f(cols):
    (cols / "t.yaml").write_text("apis:\n- {name: a, method: GET, url: 'https://h.test/a'}\n")
    return "t.yaml"


@pytest.fixture
def blocked_f(cols):
    (cols / "b.yaml").write_text("defaults:\n  blocked_hosts: [api.pidge.in]\n"
                                 "apis:\n- {name: a, method: GET, url: 'https://api.pidge.in/a'}\n")
    return "b.yaml"


def wait_ready(ready, timeout=10):
    end = time.time() + timeout
    while not ready.exists():
        if time.time() > end:
            pytest.fail(f"fake k6 never signalled ready ({ready})")
        time.sleep(0.05)


def run_body(file, **kw):
    return {"file": file, "apis": ["a"], "rate": 10, "duration": "5s", "connection": None,
            "confirmed_hosts": ["h.test"], "confirmed_blocked_hosts": [], **kw}


# ---- brief tests -------------------------------------------------------------

def test_plan_then_run_to_finish(c, f):
    body = {"file": f, "apis": ["a"], "rate": 10, "duration": "5s", "connection": None}
    p = c.post("/api/runs/plan", json=body).json()
    assert "Total: 10/s, 50 requests" in p["confirmation"] and p["blocked_hosts"] == []
    assert c.post("/api/runs", json={**body, "confirmed_hosts": p["hosts"],
                                     "confirmed_blocked_hosts": p["blocked_hosts"]}).status_code == 202
    s = wait_state(c, "finished")
    assert s["report"]["total_rate"] == 10 and s["folder"]
    past = c.get("/api/runs").json()
    assert past[0]["id"] == s["folder"] and past[0]["status"] == "done"


def test_one_run_at_a_time_and_stop(c, f, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_SLEEP", "30"); monkeypatch.setenv("FAKE_SIGNAL_FILE", str(tmp_path / "sig"))
    body = run_body(f)
    assert c.post("/api/runs", json=body).status_code == 202
    s = wait_state(c, "running"); assert s["dashboard_url"].startswith("http://127.0.0.1:")
    assert c.post("/api/runs", json=body).status_code == 409
    assert c.post("/api/runs/current/stop").json() == {"stopping": True}
    assert wait_state(c, "finished")["report"]["interrupted"] is True


def test_shutdown_stops_running_k6(tmp_path, fake_k6, monkeypatch):
    sig, ready = tmp_path / "sig", tmp_path / "ready"
    monkeypatch.setenv("FAKE_SLEEP", "30"); monkeypatch.setenv("FAKE_SIGNAL_FILE", str(sig))
    monkeypatch.setenv("FAKE_READY_FILE", str(ready))
    f = make_file(make_api("a"))
    prepared = prepare_run(f, RunRequest(("a",), 10, "5s"), env={}, k6=fake_k6)
    m = RunManager(tmp_path / "res", fake_k6)
    m.start(f, prepared, {})
    wait_ready(ready)
    m.shutdown(timeout=10)
    assert sig.read_text().strip() == "SIGINT"
    s = m.status()
    assert s["state"] == "finished" and s["report"]["interrupted"] is True
    assert (tmp_path / "res" / s["folder"] / "report.json").exists()


@pytest.mark.parametrize("body,msg", [
    ({"rate": "abc"}, "rate"), ({"rate": 0}, "rate"), ({"duration": "5x"}, "invalid duration"),
    ({"apis": []}, "no APIs selected"), ({"apis": ["nope"]}, "unknown api 'nope'")])
def test_bad_run_input_is_422(c, f, body, msg):
    r = c.post("/api/runs/plan", json={"file": f, "apis": ["a"], "rate": 10, "duration": "5s", "connection": None, **body})
    assert r.status_code == 422 and msg in r.json()["error"]


def test_blocked_host_needs_override(c, blocked_f):
    body = run_body(blocked_f, confirmed_hosts=["api.pidge.in"])
    assert c.post("/api/runs/plan", json=body).json()["blocked_hosts"] == ["api.pidge.in"]
    r = c.post("/api/runs", json=body); assert r.status_code == 422 and r.json()["blocked_hosts"] == ["api.pidge.in"]
    # the old blanket flag no longer overrides anything
    r = c.post("/api/runs", json={**body, "allow_blocked_host": True})
    assert r.status_code == 422 and r.json()["blocked_hosts"] == ["api.pidge.in"]
    assert c.post("/api/runs", json={**body, "confirmed_blocked_hosts": ["api.pidge.in"]}).status_code == 202


def test_a_different_blocked_host_than_confirmed_is_422(c, blocked_f):
    body = run_body(blocked_f, confirmed_hosts=["api.pidge.in"], confirmed_blocked_hosts=["other.pidge.in"])
    r = c.post("/api/runs", json=body)
    assert r.status_code == 422 and r.json()["blocked_hosts"] == ["api.pidge.in"]
    assert c.get("/api/runs/current").json()["state"] == "idle"


HOSTS_CHANGED = "The target hosts changed since you confirmed — review the run again."


def test_hosts_changed_between_plan_and_run_is_409(c, cols, f):
    p = c.post("/api/runs/plan", json=run_body(f)).json()
    assert p["hosts"] == ["h.test"]
    (cols / f).write_text("apis:\n- {name: a, method: GET, url: 'https://elsewhere.test/a'}\n")
    r = c.post("/api/runs", json=run_body(f, confirmed_hosts=p["hosts"]))
    assert r.status_code == 409 and r.json() == {"error": HOSTS_CHANGED}
    assert c.get("/api/runs/current").json()["state"] == "idle"


def test_confirmed_hosts_compare_order_insensitive(c, cols):
    (cols / "two.yaml").write_text("apis:\n- {name: a, method: GET, url: 'https://a.test/a'}\n"
                                   "- {name: b, method: GET, url: 'https://b.test/b'}\n")
    body = run_body("two.yaml", apis=["a", "b"])
    hosts = c.post("/api/runs/plan", json=body).json()["hosts"]
    assert sorted(hosts) == ["a.test", "b.test"]
    r = c.post("/api/runs", json={**body, "confirmed_hosts": list(reversed(hosts))})
    assert r.status_code == 202
    wait_state(c, "finished")


@pytest.mark.parametrize("missing", ["confirmed_hosts", "confirmed_blocked_hosts"])
def test_confirmed_fields_required_to_start(c, f, missing):
    body = run_body(f)
    del body[missing]
    r = c.post("/api/runs", json=body)
    assert r.status_code == 422 and missing in r.json()["error"]
    assert c.get("/api/runs/current").json()["state"] == "idle"


@pytest.mark.parametrize("bad", ["..", "../x", "a/b"])
def test_past_run_traversal(c, bad):
    assert c.get(f"/api/runs/{bad}").status_code in (404, 422)


# ---- status shape and run lifecycle --------------------------------------------

def test_idle_status_and_stop_when_idle(c):
    s = c.get("/api/runs/current").json()
    assert s == {"state": "idle", "id": None, "apis": [], "rate": None, "duration_s": None,
                 "hosts": [], "started_at": None, "elapsed_s": None, "dashboard_url": None,
                 "folder": None, "report": None, "error": None}
    assert c.post("/api/runs/current/stop").json() == {"stopping": False}


def test_running_status_fields(c, f, monkeypatch, tmp_path):
    ready = tmp_path / "ready"
    monkeypatch.setenv("FAKE_SLEEP", "30"); monkeypatch.setenv("FAKE_SIGNAL_FILE", str(tmp_path / "sig"))
    monkeypatch.setenv("FAKE_READY_FILE", str(ready))
    before = time.time()
    run_id = c.post("/api/runs", json=run_body(f)).json()["id"]
    s = wait_state(c, "running")
    assert s["id"] == run_id and s["apis"] == ["a"] and s["rate"] == 10 and s["duration_s"] == 5
    assert s["hosts"] == ["h.test"] and before - 1 <= s["started_at"] <= time.time()
    assert s["elapsed_s"] >= 0 and s["report"] is None and s["error"] is None
    wait_ready(ready)
    s = c.get("/api/runs/current").json()
    assert s["folder"] and (tmp_path / "res" / s["folder"]).is_dir()
    c.post("/api/runs/current/stop")
    s = wait_state(c, "finished")
    assert s["dashboard_url"] is None and s["error"] is None and s["elapsed_s"] >= 0
    assert (tmp_path / "sig").read_text().strip() == "SIGINT"


def test_k6_nonzero_exit_marks_run_failed(c, f, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_EXIT", "107")
    assert c.post("/api/runs", json=run_body(f)).status_code == 202
    s = wait_state(c, "failed")
    assert s["error"] == "k6 exited with code 107 (see the terminal for k6's output)"
    assert s["folder"] and s["report"] is not None and s["report"]["total_rate"] == 10
    saved = json.loads((tmp_path / "res" / s["folder"] / "report.json").read_text())
    assert saved["k6_exit_code"] == 107
    past = c.get("/api/runs").json()
    assert past[0]["id"] == s["folder"] and past[0]["status"] == "k6 failed"
    assert c.get(f"/api/runs/{s['folder']}").json()["status"] == "k6 failed"


def test_interrupted_run_with_nonzero_exit_is_not_failed(c, f, monkeypatch, tmp_path):
    ready = tmp_path / "ready"
    monkeypatch.setenv("FAKE_EXIT", "105"); monkeypatch.setenv("FAKE_SLEEP", "30")
    monkeypatch.setenv("FAKE_SIGNAL_FILE", str(tmp_path / "sig")); monkeypatch.setenv("FAKE_READY_FILE", str(ready))
    assert c.post("/api/runs", json=run_body(f)).status_code == 202
    wait_ready(ready)
    c.post("/api/runs/current/stop")
    s = wait_state(c, "finished")
    assert s["error"] is None and s["report"]["interrupted"] is True
    assert c.get("/api/runs").json()[0]["status"] == "interrupted"


def test_k6_failing_to_start_marks_run_failed(tmp_path, fake_k6):
    f = make_file(make_api("a"))
    prepared = prepare_run(f, RunRequest(("a",), 10, "5s"), env={}, k6=fake_k6)
    m = RunManager(tmp_path / "res", str(tmp_path / "no-such-k6"))
    m.start(f, prepared, {})
    m.shutdown(timeout=10)
    s = m.status()
    assert s["state"] == "failed" and "no-such-k6" in s["error"]
    assert s["report"] is None and s["dashboard_url"] is None
    # a failed run doesn't block the next one
    m2_id = m.start(f, prepared, {})
    assert m2_id != s["id"]
    m.shutdown(timeout=10)


def test_start_while_running_raises_busy(tmp_path, fake_k6, monkeypatch):
    monkeypatch.setenv("FAKE_SLEEP", "30"); monkeypatch.setenv("FAKE_SIGNAL_FILE", str(tmp_path / "sig"))
    f = make_file(make_api("a"))
    prepared = prepare_run(f, RunRequest(("a",), 10, "5s"), env={}, k6=fake_k6)
    m = RunManager(tmp_path / "res", fake_k6)
    m.start(f, prepared, {})
    with pytest.raises(RunBusy):
        m.start(f, prepared, {})
    assert m.stop() is True
    m.shutdown(timeout=10)
    assert m.stop() is False


def test_concurrent_starts_only_one_wins(tmp_path, fake_k6, monkeypatch):
    monkeypatch.setenv("FAKE_SLEEP", "30"); monkeypatch.setenv("FAKE_SIGNAL_FILE", str(tmp_path / "sig"))
    f = make_file(make_api("a"))
    prepared = prepare_run(f, RunRequest(("a",), 10, "5s"), env={}, k6=fake_k6)
    m = RunManager(tmp_path / "res", fake_k6)
    results, barrier = [], threading.Barrier(8)

    def go():
        barrier.wait()
        try:
            results.append(m.start(f, prepared, {}))
        except RunBusy:
            results.append("busy")

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads: t.start()
    for t in threads: t.join()
    m.shutdown(timeout=10)
    assert results.count("busy") == 7


def test_variables_reach_k6_but_not_responses_or_results(c, cols, tmp_path, monkeypatch):
    args = tmp_path / "args"
    monkeypatch.setenv("FAKE_ARGS_FILE", str(args))
    (cols / "s.yaml").write_text("apis:\n- {name: a, method: GET, url: 'https://h.test/a',"
                                 " headers: {Authorization: '${LT_TEST_TOKEN}'}}\n")
    assert c.post("/api/runs/plan", json=run_body("s.yaml")).status_code == 422  # not set yet
    c.put("/api/variables", json={"values": {"LT_TEST_TOKEN": "tok-secret-123"}})
    plan = c.post("/api/runs/plan", json=run_body("s.yaml"))
    assert plan.status_code == 200 and "tok-secret-123" not in plan.text
    assert c.post("/api/runs", json=run_body("s.yaml")).status_code == 202
    s = wait_state(c, "finished")
    assert "token=tok-secret-123" in args.read_text()  # extra_env reached k6
    assert "tok-secret-123" not in c.get("/api/runs/current").text
    assert "tok-secret-123" not in c.get("/api/runs").text
    assert "tok-secret-123" not in c.get(f"/api/runs/{s['folder']}").text
    for p in (tmp_path / "res" / s["folder"]).iterdir():
        assert b"tok-secret-123" not in p.read_bytes(), p.name


def test_shell_env_used_for_prepare(tmp_path, cols, fake_k6, monkeypatch):
    (cols / "s.yaml").write_text("apis:\n- {name: a, method: GET, url: 'https://${HOST_VAR}/a'}\n")
    app = create_app(cols, tmp_path / "res", fake_k6, "K", 8089, {"HOST_VAR": "shell.test"})
    with authed_client(app) as c:
        p = c.post("/api/runs/plan", json=run_body("s.yaml"))
        assert p.status_code == 200 and p.json()["hosts"] == ["shell.test"]


@pytest.mark.parametrize("rate", ["abc", "²", "١٠", 0, -3, 1.5, True, None])
def test_rate_message(c, f, rate):
    r = c.post("/api/runs", json=run_body(f, rate=rate))
    assert r.status_code == 422 and r.json() == {"error": "rate must be a whole number ≥ 1"}


@pytest.mark.parametrize("body", [
    {"connection": "sometimes"}, {"duration": None}, {"apis": "a"}, {"file": None}])
def test_request_model_errors_are_422_error(c, f, body):
    r = c.post("/api/runs/plan", json={**run_body(f), **body})
    assert r.status_code == 422 and set(r.json()) == {"error"}


def test_unknown_or_bad_collection_is_422(c):
    assert c.post("/api/runs/plan", json=run_body("nope.yaml")).status_code == 422
    assert c.post("/api/runs/plan", json=run_body("../x.yaml")).status_code == 422


def test_plan_reports_warnings_and_connection(c, cols):
    (cols / "w.yaml").write_text("apis:\n- {name: a, method: GET, url: 'https://h.test/a', connection: new}\n")
    p = c.post("/api/runs/plan", json=run_body("w.yaml", connection="reuse")).json()
    assert "Connection: reuse" in p["confirmation"]
    assert set(p) == {"confirmation", "warnings", "hosts", "blocked_hosts"}
    assert p["hosts"] == ["h.test"] and isinstance(p["warnings"], list)


def test_409_message(c, f, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_SLEEP", "30"); monkeypatch.setenv("FAKE_SIGNAL_FILE", str(tmp_path / "sig"))
    assert c.post("/api/runs", json=run_body(f)).status_code == 202
    r = c.post("/api/runs", json=run_body(f))
    assert r.status_code == 409 and r.json() == {"error": "a run is already in progress"}


def test_app_shutdown_stops_run(tmp_path, cols, f, fake_k6, monkeypatch, capsys):
    sig, ready = tmp_path / "sig", tmp_path / "ready"
    monkeypatch.setenv("FAKE_SLEEP", "30"); monkeypatch.setenv("FAKE_SIGNAL_FILE", str(sig))
    monkeypatch.setenv("FAKE_READY_FILE", str(ready))
    app = create_app(cols, tmp_path / "res", fake_k6, "K", 8089, {})
    with authed_client(app) as c:
        assert c.post("/api/runs", json=run_body(f)).status_code == 202
        wait_ready(ready)
    # leaving the client ran the lifespan shutdown
    assert sig.read_text().strip() == "SIGINT"
    assert "Stopping the run in progress…" in capsys.readouterr().out
    s = app.state.runs.status()
    assert s["state"] == "finished" and s["report"]["interrupted"] is True


# ---- past runs ------------------------------------------------------------------

def write_run(root, name, *, interrupted=False, breaches=(), thresholds=False, apis=("a",), rate=10,
              **extra):
    d = root / name
    d.mkdir(parents=True)
    (d / "report.json").write_text(json.dumps({
        "apis": [{"name": n} for n in apis], "total_rate": rate, "duration_s": 5.0,
        "interrupted": interrupted, "breaches": list(breaches), "thresholds_configured": thresholds,
        **extra}))
    return d


def test_list_past_runs_status_order_and_skips(tmp_path):
    root = tmp_path / "res"
    write_run(root, "20261210-090000-a", thresholds=True)
    write_run(root, "20261211-100000-a+b", apis=("a", "b"), rate=20)
    write_run(root, "20261211-110000-a", breaches=["a: p95 too high"], thresholds=True)
    write_run(root, "20261211-120000-a", interrupted=True, breaches=["x"], thresholds=True)
    write_run(root, "20261211-123000-a", k6_exit_code=255, thresholds=True)
    write_run(root, "20261211-124000-a", k6_exit_code=0, thresholds=True)
    (root / "20261211-130000-a").mkdir()  # no report.json
    (root / "20261211-140000-a").mkdir(); (root / "20261211-140000-a" / "report.json").write_text("{oops")
    (root / "stray.txt").write_text("x")
    runs = list_past_runs(root)
    assert [r["id"] for r in runs] == ["20261211-124000-a", "20261211-123000-a", "20261211-120000-a",
                                       "20261211-110000-a", "20261211-100000-a+b", "20261210-090000-a"]
    assert [r["status"] for r in runs] == ["pass", "k6 failed", "interrupted", "breach", "done", "pass"]
    assert runs[4] == {"id": "20261211-100000-a+b", "time": "2026-12-11T10:00:00",
                       "apis": ["a", "b"], "rate": 20, "duration_s": 5.0, "status": "done"}


def test_list_past_runs_missing_dir(tmp_path):
    assert list_past_runs(tmp_path / "nope") == []


def test_read_past_run(tmp_path):
    root = tmp_path / "res"
    write_run(root, "20261211-100000-a", interrupted=True)
    r = read_past_run(root, "20261211-100000-a")
    assert r["id"] == "20261211-100000-a" and r["status"] == "interrupted"
    assert r["report"]["interrupted"] is True and r["report"]["total_rate"] == 10


@pytest.mark.parametrize("bad", ["..", "../x", "a/b", "a\\b", ".hidden", "", "x\0y", "missing"])
def test_read_past_run_rejects(tmp_path, bad):
    root = tmp_path / "res"
    root.mkdir()
    (tmp_path / "x").mkdir(); (tmp_path / "x" / "report.json").write_text("{}")
    with pytest.raises(ValueError):
        read_past_run(root, bad)


def test_past_run_endpoints(c, tmp_path):
    write_run(tmp_path / "res", "20261211-100000-a", thresholds=True)
    assert c.get("/api/runs").json()[0]["status"] == "pass"
    r = c.get("/api/runs/20261211-100000-a")
    assert r.status_code == 200 and r.json()["report"]["thresholds_configured"] is True
    r = c.get("/api/runs/20261211-999999-a")
    assert r.status_code == 404 and "error" in r.json()
    r = c.get("/api/runs/.hidden")
    assert r.status_code in (404, 422) and "error" in r.json()


def test_dashboard_file(c, tmp_path):
    d = write_run(tmp_path / "res", "20261211-100000-a")
    assert c.get("/files/20261211-100000-a/dashboard.html").status_code == 404
    (d / "dashboard.html").write_text("<html>dash</html>")
    r = c.get("/files/20261211-100000-a/dashboard.html")
    assert r.status_code == 200 and "dash" in r.text and r.headers["content-type"].startswith("text/html")
    assert r.headers["content-security-policy"] == "sandbox allow-scripts"
    assert c.get("/files/.hidden/dashboard.html").status_code in (404, 422)
    c.cookies.clear()
    assert c.get("/files/20261211-100000-a/dashboard.html").status_code == 403


def test_rate_accepts_ascii_digit_string(c, f):
    assert c.post("/api/runs/plan", json=run_body(f, rate=" 12 ")).status_code == 200


def test_thread_start_failure_rolls_back_to_idle(tmp_path, fake_k6, monkeypatch):
    f = make_file(make_api("a"))
    prepared = prepare_run(f, RunRequest(("a",), 10, "5s"), env={}, k6=fake_k6)
    m = RunManager(tmp_path / "res", fake_k6)

    def boom(self):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as mp:
        mp.setattr(threading.Thread, "start", boom)
        with pytest.raises(RuntimeError):
            m.start(f, prepared, {})
    assert m.status()["state"] == "idle" and m.stop() is False
    m.start(f, prepared, {})  # not blocked by the failed attempt
    m.shutdown(timeout=10)
    assert m.status()["state"] == "finished"
