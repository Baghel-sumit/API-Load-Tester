"""End-to-end: a run started through the UI API drives real k6; secrets stay out of results."""
import gzip
import shutil

import pytest

import loadtool.safety as safety
from helpers import authed_client, wait_state
from loadtool.ui.app import create_app

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("k6") is None, reason="k6 not installed"),
]


def test_ui_run_against_mock_server(server, tmp_path, monkeypatch):
    base, state = server
    monkeypatch.setattr(safety, "USER_CONFIG", tmp_path / "none.yaml")
    cols = tmp_path / "cols"
    cols.mkdir()
    (cols / "m.yaml").write_text(
        f"defaults:\n  base_url: {base}\n  pod_header: X-Pod-Name\n"
        "apis:\n- {name: ok, method: GET, url: '/ok?t=${SECRET}'}\n"
        "- {name: post, method: POST, url: /p, headers: {Authorization: '${SECRET}'}, body: {id: '{{uuid}}'}}\n")
    c = authed_client(create_app(cols, tmp_path / "res", "k6", "K", 8089, {}))
    c.put("/api/variables", json={"values": {"SECRET": "tok-123"}})
    body = {"file": "m.yaml", "apis": ["ok", "post"], "rate": 20, "duration": "3s", "connection": None}
    plan = c.post("/api/runs/plan", json=body).json()
    assert c.post("/api/runs", json={**body, "confirmed_hosts": plan["hosts"],
                                     "confirmed_blocked_hosts": plan["blocked_hosts"]}).status_code == 202
    s = wait_state(c, "finished", timeout=60)
    reps = {a["name"]: a for a in s["report"]["apis"]}
    assert reps["ok"]["requests"] > 0 and reps["post"]["requests"] > 0
    assert {p["value"] for p in reps["ok"]["pods"]} == {"pod-a", "pod-b"}
    assert "tok-123" in state.auth
    folder = tmp_path / "res" / s["folder"]
    files = list(folder.iterdir())
    assert files
    for f in files:
        data = gzip.decompress(f.read_bytes()) if f.suffix == ".gz" else f.read_bytes()
        assert b"tok-123" not in data, f.name
