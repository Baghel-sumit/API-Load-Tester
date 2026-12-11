import gzip
import json
import os
import signal
import socket
import textwrap
from pathlib import Path

import pytest
from typer.testing import CliRunner

import loadtool.cli as cli
import loadtool.engine as engine
import loadtool.safety as safety
from loadtool.cli import pick_port
from loadtool.runner import K6Result

from helpers import authed_client

runner = CliRunner()


@pytest.fixture(autouse=True)
def no_user_config(tmp_path, monkeypatch):
    monkeypatch.setattr(safety, "USER_CONFIG", tmp_path / "no-user-config.yaml")


def api_file(tmp_path, host="dev.example.com", thresholds=""):
    p = tmp_path / "apis.yaml"
    p.write_text(textwrap.dedent(f"""
        defaults:
          base_url: https://{host}
          blocked_hosts: ["*.prod.example.com"]
        apis:
          - name: a
            method: GET
            url: /a
            headers: {{Authorization: "Bearer ${{TOKEN}}"}}
            {thresholds}
          - name: b
            method: GET
            url: /b
    """))
    return str(p)


def canned_raw(tmp_path, latencies=(10, 20, 30)):
    p = tmp_path / "canned.json.gz"
    lines = [json.dumps({"metric": "lt_req", "type": "Point", "data": {
        "time": "2026-12-11T12:00:00.000000+05:30", "value": v,
        "tags": {"api": "a", "status": "200", "err": "", "scenario": "api_0"}}}) for v in latencies]
    with gzip.open(p, "wt") as f:
        f.write("\n".join(lines) + "\n")
    return str(p)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN", "t0k3n")
    monkeypatch.setenv("FAKE_RAW", canned_raw(tmp_path))


def invoke(args, input=None):
    return runner.invoke(cli.app, [str(a) for a in args], input=input)


def only_subdir(d: Path) -> Path:
    subs = [p for p in d.iterdir() if p.is_dir()]
    assert len(subs) == 1, subs
    return subs[0]


def base_args(tmp_path, fake_k6, f=None):
    out = tmp_path / "results"
    return ["run", f or api_file(tmp_path), "--api", "a", "--rate", "10", "--duration", "5s",
            "--results-dir", out, "--k6", fake_k6], out


def test_happy_path_non_interactive(tmp_path, fake_k6, env):
    args, out = base_args(tmp_path, fake_k6)
    r = invoke(args + ["--yes"])
    assert r.exit_code == 0, r.output
    d = only_subdir(out)
    assert d.name.endswith("-a")
    assert (d / "script.js").exists() and (d / "report.json").exists()
    assert "${TOKEN}" in (d / "apis.yaml").read_text()
    assert "t0k3n" not in (d / "script.js").read_text() + (d / "apis.yaml").read_text()
    report = json.loads((d / "report.json").read_text())
    assert report["apis"][0]["requests"] == 3
    assert str(d) in r.output.replace("\n", "")


def test_missing_env_var_exit_2_before_k6(tmp_path, fake_k6, monkeypatch):
    monkeypatch.delenv("TOKEN", raising=False)
    args_file = tmp_path / "k6args.txt"
    monkeypatch.setenv("FAKE_ARGS_FILE", str(args_file))
    args, out = base_args(tmp_path, fake_k6)
    r = invoke(args + ["--yes"])
    assert r.exit_code == 2 and "TOKEN" in r.output
    assert not args_file.exists() and not out.exists()


def test_bad_placeholder_exit_2(tmp_path, fake_k6, env):
    p = tmp_path / "bad.yaml"
    p.write_text("apis: [{name: a, method: GET, url: 'https://h.test/{{nope}}'}]")
    args, _ = base_args(tmp_path, fake_k6, f=str(p))
    r = invoke(args + ["--yes"])
    assert r.exit_code == 2 and "nope" in r.output


def test_malformed_file_exit_2(tmp_path, fake_k6, env):
    p = tmp_path / "bad.yaml"
    p.write_text("apis: [{name: a")
    args, _ = base_args(tmp_path, fake_k6, f=str(p))
    assert invoke(args + ["--yes"]).exit_code == 2


def test_non_tty_missing_flags(tmp_path, env):
    r = invoke(["run", api_file(tmp_path), "--yes"])
    assert r.exit_code == 2 and "--api" in r.output and "--rate" in r.output
    assert "--duration" in r.output


def test_blocked_host_refused_and_override(tmp_path, fake_k6, env):
    f = api_file(tmp_path, host="api.prod.example.com")
    args, _ = base_args(tmp_path, fake_k6, f=f)
    r = invoke(args + ["--yes"])
    assert r.exit_code == 2 and "api.prod.example.com" in r.output
    assert invoke(args + ["--yes", "--allow-blocked-host"]).exit_code == 0


def test_user_config_blocked_hosts(tmp_path, fake_k6, env, monkeypatch):
    cfg = tmp_path / "user.yaml"
    cfg.write_text("blocked_hosts: [dev.example.com]")
    monkeypatch.setattr(safety, "USER_CONFIG", cfg)
    args, _ = base_args(tmp_path, fake_k6)
    assert invoke(args + ["--yes"]).exit_code == 2


def test_decline_confirmation(tmp_path, fake_k6, env):
    args, out = base_args(tmp_path, fake_k6)
    r = invoke(args, input="n\n")
    assert r.exit_code == 0 and "Aborted" in r.output
    assert "10/s × 5s = 50 requests" in r.output
    assert not out.exists()


def test_accept_confirmation(tmp_path, fake_k6, env):
    args, out = base_args(tmp_path, fake_k6)
    assert invoke(args, input="y\n").exit_code == 0
    assert only_subdir(out)


def test_k6_missing_exit_2(tmp_path, env):
    args, _ = base_args(tmp_path, "/nonexistent/k6")
    r = invoke(args + ["--yes"])
    assert r.exit_code == 2 and "brew install k6" in r.output


def test_warnings_shown(tmp_path, fake_k6, env):
    out = tmp_path / "results"
    r = invoke(["run", api_file(tmp_path), "--api", "a", "--rate", "1500", "--duration", "16m",
                "--results-dir", out, "--k6", fake_k6], input="n\n")
    assert "1000/s" in r.output and "15 minutes" in r.output


def test_threshold_breach_exit_1(tmp_path, fake_k6, env):
    f = api_file(tmp_path, thresholds="thresholds: {p95_ms: 5}")
    args, _ = base_args(tmp_path, fake_k6, f=f)
    r = invoke(args + ["--yes"])
    assert r.exit_code == 1 and "p95 30ms > 5ms" in r.output


def test_threshold_pass_message(tmp_path, fake_k6, env):
    f = api_file(tmp_path, thresholds="thresholds: {p95_ms: 500}")
    args, _ = base_args(tmp_path, fake_k6, f=f)
    r = invoke(args + ["--yes"])
    assert r.exit_code == 0 and "All thresholds passed" in r.output


def test_k6_failure_exit_3(tmp_path, fake_k6, env, monkeypatch):
    monkeypatch.setenv("FAKE_EXIT", "107")
    args, _ = base_args(tmp_path, fake_k6)
    r = invoke(args + ["--yes"])
    assert r.exit_code == 3 and "107" in r.output


def test_interrupted_exit_130(tmp_path, fake_k6, env, monkeypatch):
    raw = Path(canned_raw(tmp_path))

    def fake_run(script_path, out_dir, exe="k6", **kwargs):
        return K6Result(exit_code=0, interrupted=True, raw_path=raw,
                        summary_path=out_dir / "summary.json", dashboard_path=None)

    monkeypatch.setattr(engine, "run_k6", fake_run)
    args, out = base_args(tmp_path, fake_k6)
    r = invoke(args + ["--yes"])
    assert r.exit_code == 130 and "INTERRUPTED" in r.output
    assert (only_subdir(out) / "report.json").exists()


def test_mixed_connection_needs_flag(tmp_path, fake_k6, env):
    p = tmp_path / "mixed.yaml"
    p.write_text(textwrap.dedent("""
        apis:
          - {name: a, method: GET, url: https://h.test/a, connection: new}
          - {name: b, method: GET, url: https://h.test/b}
    """))
    out = tmp_path / "results"
    base = ["run", p, "--api", "a", "--api", "b", "--rate", "10", "--duration", "5s",
            "--results-dir", out, "--k6", fake_k6, "--yes"]
    assert invoke(base).exit_code == 2
    assert invoke(base + ["--connection", "new"]).exit_code == 0


def test_env_checked_only_for_selected_apis(tmp_path, fake_k6, env):
    p = tmp_path / "two.yaml"
    p.write_text(textwrap.dedent("""
        apis:
          - {name: a, method: GET, url: https://h.test/a}
          - {name: b, method: GET, url: https://h.test/b, headers: {X: "${OTHER_TOKEN}"}}
    """))
    args, _ = base_args(tmp_path, fake_k6, f=str(p))
    r = invoke(args + ["--yes"])
    assert r.exit_code == 0, r.output


def test_env_var_base_url_cannot_bypass_blocked_hosts(tmp_path, fake_k6, env, monkeypatch):
    monkeypatch.setenv("BASE_URL", "https://api.prod.example.com")
    p = tmp_path / "envhost.yaml"
    p.write_text(textwrap.dedent("""
        defaults: {blocked_hosts: ["*.prod.example.com"]}
        apis: [{name: a, method: GET, url: "${BASE_URL}/a"}]
    """))
    args, out = base_args(tmp_path, fake_k6, f=str(p))
    r = invoke(args + ["--yes"])
    assert r.exit_code == 2 and "api.prod.example.com" in r.output and not out.exists()


def test_report_table_not_truncated_when_not_a_terminal(tmp_path, fake_k6, env):
    args, _ = base_args(tmp_path, fake_k6)
    r = invoke(args + ["--yes"])
    assert "Error rate" in r.output and "Network errors" in r.output and "Achieved/s" in r.output


# ---- loadtool ui ------------------------------------------------------------------


def test_pick_port_falls_back_when_taken():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); s.listen()
        taken = s.getsockname()[1]
        assert pick_port(taken) != taken


def test_pick_port_keeps_free_preferred_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
    assert pick_port(free) == free


def test_pick_port_zero_picks_a_real_port():
    assert pick_port(0) > 0


@pytest.fixture
def ui_calls(monkeypatch):
    calls = {"signals": {}}
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kw: calls.update(kw, app=app))
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: calls.update(url=url))
    monkeypatch.setattr(cli.signal, "signal", lambda sig, h: calls["signals"].__setitem__(sig, h))
    return calls


def test_ui_command_starts_server(tmp_path, ui_calls):
    calls = ui_calls
    r = CliRunner().invoke(cli.app, ["ui", str(tmp_path / "cols"), "--port", "0"])
    assert r.exit_code == 0 and (tmp_path / "cols").is_dir()
    assert calls["host"] == "127.0.0.1" and calls["url"].startswith("http://127.0.0.1:") and "?key=" in calls["url"]
    assert calls["url"] in r.output


def test_ui_command_uses_the_chosen_port_everywhere(tmp_path, ui_calls):
    calls = ui_calls
    r = CliRunner().invoke(cli.app, ["ui", str(tmp_path / "cols"), "--port", "0",
                                     "--results-dir", str(tmp_path / "res")])
    assert r.exit_code == 0, r.output
    port = calls["port"]
    assert port > 0 and calls["url"].startswith(f"http://127.0.0.1:{port}/?key=")
    assert f"loadtool UI: {calls['url']}  (Ctrl-C to stop)" in r.output
    # create_app got the same concrete port: its Host check accepts it and the key works
    key = calls["url"].split("?key=", 1)[1]
    c = authed_client(calls["app"], key=key, port=port)
    assert c.get("/api/collections").json() == []
    assert c.get("/").status_code == 200


def test_ui_no_open(tmp_path, ui_calls):
    r = CliRunner().invoke(cli.app, ["ui", str(tmp_path / "cols"), "--port", "0", "--no-open"])
    assert r.exit_code == 0, r.output
    assert "url" not in ui_calls and "?key=" in r.output


def test_ui_sighup_becomes_sigterm(tmp_path, ui_calls, monkeypatch):
    r = CliRunner().invoke(cli.app, ["ui", str(tmp_path / "cols"), "--port", "0", "--no-open"])
    assert r.exit_code == 0, r.output
    handler = ui_calls["signals"][signal.SIGHUP]
    killed = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    handler(signal.SIGHUP, None)
    assert killed == [(os.getpid(), signal.SIGTERM)]


@pytest.mark.parametrize("port", ["-1", "65536", "99999999999999999999"])
def test_ui_port_out_of_range_is_a_usage_error(tmp_path, ui_calls, port):
    r = CliRunner().invoke(cli.app, ["ui", str(tmp_path / "cols"), "--port", port, "--no-open"])
    assert r.exit_code == 2, r.output
    assert "Invalid value" in r.output and "Traceback" not in r.output
    assert "port" not in ui_calls  # uvicorn never started


def test_ui_stops_the_run_even_if_uvicorn_exits_abruptly(tmp_path, ui_calls, monkeypatch):
    from loadtool.ui.runs import RunManager

    stopped = []
    monkeypatch.setattr(RunManager, "shutdown", lambda self, timeout=40: stopped.append(self))

    def boom(app, **kw):
        ui_calls.update(app=app)
        raise KeyboardInterrupt  # e.g. a second Ctrl-C forcing uvicorn out

    monkeypatch.setattr(cli.uvicorn, "run", boom)
    r = CliRunner().invoke(cli.app, ["ui", str(tmp_path / "cols"), "--port", "0", "--no-open"])
    assert r.exit_code != 0
    assert stopped == [ui_calls["app"].state.runs]
