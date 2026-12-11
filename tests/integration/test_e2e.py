"""End-to-end: the real CLI drives real k6 against a local mock server."""
import json
import shutil
import textwrap
from pathlib import Path

import pytest
from typer.testing import CliRunner

import loadtool.cli as cli
import loadtool.safety as safety

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("k6") is None, reason="k6 not installed"),
]


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(safety, "USER_CONFIG", tmp_path / "none.yaml")
    monkeypatch.setenv("TOKEN", "e2e-token")


def write_api_file(tmp_path, base_url):
    p = tmp_path / "apis.yaml"
    p.write_text(textwrap.dedent(f"""
        defaults:
          base_url: {base_url}
          pod_header: x-pod-name
        apis:
          - name: ok
            method: GET
            url: /ok
          - name: fail
            method: GET
            url: /fail
            thresholds: {{error_rate: 0.01}}
          - name: echo
            method: POST
            url: /echo
            headers: {{Authorization: "Bearer ${{TOKEN}}", Content-Type: application/json}}
            body:
              reference_id: "{{{{uuid}}}}"
              n: "{{{{random_int:1:5}}}}"
              ts: "{{{{timestamp_ms}}}}"
              label: "order-{{{{uuid}}}}"
    """))
    return p


def run_cli(tmp_path, f, api, rate, duration):
    out = tmp_path / "results"
    r = CliRunner().invoke(cli.app, ["run", str(f), "--api", api, "--rate", str(rate),
                                     "--duration", duration, "--yes", "--results-dir", str(out)])
    return r, out


def only_subdir(d: Path) -> Path:
    subs = [p for p in d.iterdir() if p.is_dir()]
    assert len(subs) == 1
    return subs[0]


def test_e2e_rate_and_pods(tmp_path, server):
    base, _ = server
    r, out = run_cli(tmp_path, write_api_file(tmp_path, base), "ok", 20, "3s")
    assert r.exit_code == 0, r.output
    d = only_subdir(out)
    rep = json.loads((d / "report.json").read_text())["apis"][0]
    assert 50 <= rep["requests"] <= 70 and rep["dropped"] == 0
    assert rep["status_counts"] == {"200": rep["requests"]} and rep["error_rate"] == 0
    shares = {p["value"]: p["share"] for p in rep["pods"]}
    assert set(shares) == {"pod-a", "pod-b"} and abs(shares["pod-a"] - 0.5) < 0.1
    assert (d / "raw.json.gz").exists() and (d / "summary.json").exists()


def test_e2e_threshold_breach(tmp_path, server):
    base, _ = server
    r, _ = run_cli(tmp_path, write_api_file(tmp_path, base), "fail", 10, "2s")
    assert r.exit_code == 1, r.output
    assert "error rate 100.00% > 1.00%" in r.output


def test_e2e_placeholders_and_env(tmp_path, server):
    base, state = server
    r, _ = run_cli(tmp_path, write_api_file(tmp_path, base), "echo", 20, "2s")
    assert r.exit_code == 0, r.output
    bodies = state.bodies
    assert len(bodies) >= 30
    ids = [b["reference_id"] for b in bodies]
    assert len(set(ids)) == len(ids)
    assert all(isinstance(b["n"], int) and 1 <= b["n"] <= 5 for b in bodies)
    assert all(isinstance(b["ts"], int) and b["ts"] > 1_700_000_000_000 for b in bodies)
    assert all(b["label"].startswith("order-") and len(b["label"]) == len("order-") + 36
               for b in bodies)
    assert state.auth == {"Bearer e2e-token"}


def test_e2e_new_connection_mode(tmp_path, server):
    base, _ = server
    out = tmp_path / "results"
    r = CliRunner().invoke(cli.app, ["run", str(write_api_file(tmp_path, base)), "--api", "ok",
                                     "--rate", "10", "--duration", "2s", "--connection", "new",
                                     "--yes", "--results-dir", str(out)])
    assert r.exit_code == 0, r.output
    rep = json.loads((only_subdir(out) / "report.json").read_text())
    assert rep["connection"] == "new" and rep["apis"][0]["requests"] >= 15


def test_e2e_target_down(tmp_path):
    f = write_api_file(tmp_path, "http://127.0.0.1:1")
    r, out = run_cli(tmp_path, f, "ok", 5, "2s")
    assert r.exit_code == 0, r.output   # no thresholds on 'ok'
    rep = json.loads((only_subdir(out) / "report.json").read_text())["apis"][0]
    assert rep["requests"] >= 5 and rep["error_rate"] == 1.0 and rep["network_errors"]
