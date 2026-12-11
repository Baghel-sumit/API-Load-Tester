import json
import re
import shutil
import subprocess

import pytest

from helpers import make_api, make_file
from loadtool.plan import build_run_plan
from loadtool.script import generate_script

PLAN_TWO = build_run_plan(make_file(make_api("a", weight=3), make_api("b", weight=1)),
                          ["a", "b"], 1000, 120)


def options_of(js):
    return json.loads(re.search(r"^export const options = (.*);$", js, re.M).group(1))


def apis_of(js):
    return json.loads(re.search(r"^const APIS = (.*);$", js, re.M).group(1))


def test_scenarios_match_plan():
    o = options_of(generate_script(PLAN_TWO))
    assert o["scenarios"]["api_0"] == {
        "executor": "constant-arrival-rate", "rate": 750, "timeUnit": "1s",
        "duration": "120s", "preAllocatedVUs": 188, "maxVUs": 1500,
        "exec": "api_0", "tags": {"api": "a"}}
    assert o["scenarios"]["api_1"]["rate"] == 250
    assert o["noConnectionReuse"] is False and o["noVUConnectionReuse"] is False
    assert o["discardResponseBodies"] is True


def test_new_connection_mode():
    plan = build_run_plan(make_file(make_api("a", connection="new")), ["a"], 10, 5)
    o = options_of(generate_script(plan))
    assert o["noConnectionReuse"] is True and o["noVUConnectionReuse"] is True


def test_secrets_not_resolved(monkeypatch):
    monkeypatch.setenv("TOKEN", "s3cr3t-value")
    plan = build_run_plan(make_file(make_api("a", headers={"Authorization": "Bearer ${TOKEN}"})),
                          ["a"], 10, 5)
    js = generate_script(plan)
    assert "s3cr3t-value" not in js and "${TOKEN}" in js


def test_apis_table():
    api = make_api("a", method="POST", headers={"X": "1"}, body={"id": "{{uuid}}"}, timeout_s=5.0)
    plan = build_run_plan(make_file(api, pod_header="x-pod-name"), ["a"], 10, 5)
    assert apis_of(generate_script(plan))["api_0"] == {
        "name": "a", "method": "POST", "url": "https://h.test/a", "headers": {"X": "1"},
        "body": {"id": "{{uuid}}"}, "timeout_ms": 5000, "pod_header": "x-pod-name"}


def test_exec_functions_and_metric():
    js = generate_script(PLAN_TWO)
    assert "export function api_0()" in js and "export function api_1()" in js
    assert 'new Trend("lt_req", true)' in js


@pytest.mark.skipif(shutil.which("k6") is None, reason="k6 not installed")
def test_k6_accepts_script(tmp_path):
    (tmp_path / "s.js").write_text(generate_script(PLAN_TWO))
    r = subprocess.run(["k6", "inspect", str(tmp_path / "s.js")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_url_not_a_system_tag():
    opts = options_of(generate_script(PLAN_TWO))
    assert "url" not in opts["systemTags"]
    assert {"scenario", "status", "name", "method"} <= set(opts["systemTags"])


def test_js_runtime_knows_timestamp_s():
    assert 'name === "timestamp_s"' in generate_script(PLAN_TWO)
