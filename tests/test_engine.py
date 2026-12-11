import json

import pytest

import loadtool.safety as safety
from helpers import make_api, make_file
from loadtool.config import ConfigError
from loadtool.engine import BlockedHostError, RunRequest, execute_run, prepare_run


@pytest.fixture(autouse=True)
def no_user_config(tmp_path, monkeypatch):
    monkeypatch.setattr(safety, "USER_CONFIG", tmp_path / "no-user-config.yaml")


def test_prepare_uses_given_env_for_missing_vars(tmp_path, fake_k6, monkeypatch):
    monkeypatch.setenv("TOKEN", "from-shell")
    f = make_file(make_api("a", headers={"Authorization": "${TOKEN}"}))
    with pytest.raises(ConfigError, match="TOKEN"):
        prepare_run(f, RunRequest(("a",), 10, "5s"), env={}, k6=fake_k6)
    assert prepare_run(f, RunRequest(("a",), 10, "5s"), env={"TOKEN": "x"}, k6=fake_k6).plan.total_rate == 10


def test_prepare_blocked_host(tmp_path, fake_k6):
    f = make_file(make_api("a", url="https://api.pidge.in/x"), blocked_hosts=["api.pidge.in"])
    with pytest.raises(BlockedHostError) as e:
        prepare_run(f, RunRequest(("a",), 10, "5s"), env={}, k6=fake_k6)
    assert e.value.hosts == ["api.pidge.in"]
    p = prepare_run(f, RunRequest(("a",), 10, "5s", allow_blocked_host=True), env={}, k6=fake_k6)
    assert p.blocked_hosts == ("api.pidge.in",) and "Total: 10/s, 50 requests" in p.confirmation


def test_execute_run_writes_report_and_passes_env(tmp_path, fake_k6, monkeypatch):
    args_file = tmp_path / "args.txt"
    monkeypatch.setenv("FAKE_ARGS_FILE", str(args_file))
    f = make_file(make_api("a"))
    prepared = prepare_run(f, RunRequest(("a",), 10, "5s"), env={}, k6=fake_k6)
    started = []
    out = execute_run(f, prepared, tmp_path / "results", k6=fake_k6,
                      extra_env={"LT_TEST_TOKEN": "t"}, on_started=started.append)
    assert started == [out.out_dir] and (out.out_dir / "script.js").exists()
    data = json.loads((out.out_dir / "report.json").read_text())
    assert data["thresholds_configured"] is False and "breaches" in data
    assert "token=t" in args_file.read_text()
