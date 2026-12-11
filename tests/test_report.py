import gzip
import json

import pytest
from rich.console import Console

from helpers import make_api, make_file
from loadtool.config import Thresholds
from loadtool.plan import build_run_plan
from loadtool.report import aggregate, evaluate_thresholds, render, write_report_json

PLAN_A = build_run_plan(make_file(make_api("a")), ["a"], 10, 120)


def ts(sec: float) -> str:
    whole = int(sec)
    micro = int(round((sec - whole) * 1e6))
    return f"2026-12-11T12:00:{whole:02d}.{micro:06d}+05:30"


def req(value, status="200", err="", api="a", t=0.0, pod=None):
    tags = {"api": api, "status": status, "err": err, "group": "", "scenario": "api_0"}
    if pod is not None:
        tags["pod"] = pod
    return {"metric": "lt_req", "type": "Point", "data": {"time": ts(t), "value": value, "tags": tags}}


def dropped(n, scenario="api_0"):
    return {"metric": "dropped_iterations", "type": "Point",
            "data": {"time": ts(0), "value": n, "tags": {"scenario": scenario}}}


def write_points(tmp_path, points, gz=True):
    p = tmp_path / ("raw.json.gz" if gz else "raw.json")
    lines = [json.dumps({"type": "Metric", "data": {"name": "lt_req"}, "metric": "lt_req"})]
    lines += [json.dumps(pt) for pt in points]
    # unrelated built-in metric points must be ignored
    lines.append(json.dumps({"metric": "http_reqs", "type": "Point",
                             "data": {"time": ts(0), "value": 1, "tags": {}}}))
    data = "\n".join(lines) + "\n"
    if gz:
        with gzip.open(p, "wt") as f:
            f.write(data)
    else:
        p.write_text(data)
    return p


def basic_points():
    statuses = ["200"] * 8 + ["500", "0"]
    return [req(i + 1, status=s, err="1211" if s == "0" else "", t=i * 0.1)
            for i, s in enumerate(statuses)]


def test_basic_aggregation(tmp_path):
    r = aggregate(write_points(tmp_path, basic_points()), PLAN_A).apis[0]
    assert r.name == "a" and r.target_rate == 10
    assert r.requests == 10 and (r.p50, r.p90, r.max) == (5, 9, 9)  # status-0 point excluded
    assert r.status_counts == {"200": 8, "500": 1} and r.network_errors == {"1211": 1}
    assert r.errors == 2 and r.error_rate == pytest.approx(0.2)
    assert r.achieved_rate == pytest.approx(10 / 120)
    assert r.pods is None and r.dropped == 0


def test_plain_json_accepted(tmp_path):
    assert aggregate(write_points(tmp_path, basic_points(), gz=False), PLAN_A).apis[0].requests == 10


def test_dropped_mapped_by_scenario(tmp_path):
    rep = aggregate(write_points(tmp_path, basic_points() + [dropped(3), dropped(4)]), PLAN_A)
    assert rep.apis[0].dropped == 7


def test_expect_status_overrides_error_rule(tmp_path):
    plan = build_run_plan(make_file(make_api("a", expect_status=(201,))), ["a"], 10, 60)
    path = write_points(tmp_path, [req(1, status="201"), req(1, status="200")])
    assert aggregate(path, plan).apis[0].errors == 1


def test_pod_rows(tmp_path):
    plan = build_run_plan(make_file(make_api("a"), pod_header="x-pod-name"), ["a"], 10, 60)
    pts = [req(10, pod="p1"), req(20, pod="p1"), req(30, pod="p1", status="503"),
           req(5, pod="p2"), req(5)]
    pods = aggregate(write_points(tmp_path, pts), plan).apis[0].pods
    assert [(p.value, p.requests) for p in pods] == [("p1", 3), ("p2", 1), ("(none)", 1)]
    assert pods[0].share == pytest.approx(0.6) and pods[0].p95 == 30
    assert pods[0].status_counts == {"200": 2, "503": 1}


def test_target_down_all_network_errors(tmp_path):
    path = write_points(tmp_path, [req(0, status="0", err="1212") for _ in range(5)])
    rep = aggregate(path, PLAN_A)
    r = rep.apis[0]
    assert r.error_rate == 1.0 and r.status_counts == {} and r.network_errors == {"1212": 5}
    render(rep, [], Console(record=True, width=200))  # must not raise


def test_no_requests_at_all(tmp_path):
    rep = aggregate(write_points(tmp_path, []), PLAN_A)
    r = rep.apis[0]
    assert r.requests == 0 and r.p95 is None and r.error_rate == 0.0
    c = Console(record=True, width=200)
    render(rep, [], c)
    assert "-" in c.export_text()


def test_missing_raw_file_gives_empty_report(tmp_path):
    assert aggregate(tmp_path / "nope.json.gz", PLAN_A).apis[0].requests == 0


def test_interrupted_uses_observed_span(tmp_path):
    rep = aggregate(write_points(tmp_path, [req(1, t=0), req(1, t=4)]), PLAN_A, interrupted=True)
    assert rep.interrupted and rep.duration_s == pytest.approx(4)
    assert rep.apis[0].achieved_rate == pytest.approx(0.5)


def test_interrupted_span_minimum_one_second(tmp_path):
    rep = aggregate(write_points(tmp_path, [req(1, t=0)]), PLAN_A, interrupted=True)
    assert rep.duration_s == 1


def test_multiple_apis_grouped(tmp_path):
    plan = build_run_plan(make_file(make_api("a"), make_api("b")), ["a", "b"], 10, 60)
    pts = [req(1, api="a"), req(2, api="b"), req(3, api="b")]
    rep = aggregate(write_points(tmp_path, pts + [dropped(2, "api_1")]), plan)
    assert [(r.name, r.requests, r.dropped, r.target_rate) for r in rep.apis] == [
        ("a", 1, 0, 5), ("b", 2, 2, 5)]


def threshold_report(tmp_path):
    plan = build_run_plan(
        make_file(make_api("a", thresholds=Thresholds(p95_ms=5, error_rate=0.1)),
                  pod_header="x-pod-name"),
        ["a"], 10, 60)
    # 20 requests: 1..20 ms -> nearest-rank p95 = 19 ms; 4 errors = 20%
    pts = [req(i, status="500" if i <= 4 else "200", pod="p1") for i in range(1, 21)]
    rep = aggregate(write_points(tmp_path, pts + [dropped(2)]), plan)
    return rep, plan


def test_thresholds(tmp_path):
    rep, plan = threshold_report(tmp_path)
    assert evaluate_thresholds(rep, plan) == [
        "a: p95 19ms > 5ms", "a: error rate 20.00% > 10.00%", "a: 2 requests dropped"]


def test_no_thresholds_no_breaches_even_if_dropped(tmp_path):
    rep = aggregate(write_points(tmp_path, basic_points() + [dropped(3)]), PLAN_A)
    assert evaluate_thresholds(rep, PLAN_A) == []


def test_render_mentions_key_facts(tmp_path):
    rep, plan = threshold_report(tmp_path)
    c = Console(record=True, width=200)
    render(rep, ["a: 2 requests dropped"], c)
    out = c.export_text()
    assert "reuse" in out and "a: 2 requests dropped" in out and "x-pod-name" in out
    assert "p1" in out


def test_render_interrupted_banner(tmp_path):
    rep = aggregate(write_points(tmp_path, [req(1)]), PLAN_A, interrupted=True)
    c = Console(record=True, width=200)
    render(rep, [], c)
    assert "INTERRUPTED" in c.export_text()


def test_write_report_json(tmp_path):
    rep, _ = threshold_report(tmp_path)
    write_report_json(rep, ["x"], tmp_path / "r.json")
    data = json.loads((tmp_path / "r.json").read_text())
    assert data["apis"][0]["name"] == "a" and data["breaches"] == ["x"]
    assert data["apis"][0]["pods"][0]["value"] == "p1"


def test_network_errors_excluded_from_latency(tmp_path):
    pts = [req(100), req(200), req(0, status="0", err="1212"), req(30000, status="0", err="1050")]
    r = aggregate(write_points(tmp_path, pts), PLAN_A).apis[0]
    assert (r.p50, r.max) == (100, 200) and r.requests == 4 and r.errors == 2


def test_target_down_latency_is_none(tmp_path):
    path = write_points(tmp_path, [req(0, status="0", err="1212") for _ in range(5)])
    r = aggregate(path, PLAN_A).apis[0]
    assert r.p50 is None and r.p95 is None and r.max is None


def test_pod_p95_excludes_network_errors(tmp_path):
    plan = build_run_plan(make_file(make_api("a"), pod_header="x-pod-name"), ["a"], 10, 60)
    pts = [req(10, pod="p1"), req(0, status="0", err="1212")]
    pods = {p.value: p for p in aggregate(write_points(tmp_path, pts), plan).apis[0].pods}
    assert pods["p1"].p95 == 10 and pods["(none)"].p95 is None


def test_under_delivery_warned(tmp_path):
    # target 10/s for 120s = 1200 expected; only 10 requests arrived
    c = Console(record=True, width=200)
    render(aggregate(write_points(tmp_path, basic_points()), PLAN_A), [], c)
    assert "below target" in c.export_text()


def test_no_under_delivery_warning_when_on_target(tmp_path):
    plan = build_run_plan(make_file(make_api("a")), ["a"], 5, 2)
    c = Console(record=True, width=200)
    render(aggregate(write_points(tmp_path, [req(1) for _ in range(10)]), plan), [], c)
    assert "below target" not in c.export_text()


def test_zero_requests_with_thresholds_is_breach(tmp_path):
    plan = build_run_plan(make_file(make_api("a", thresholds=Thresholds(p95_ms=5))), ["a"], 10, 60)
    rep = aggregate(write_points(tmp_path, []), plan)
    assert evaluate_thresholds(rep, plan) == ["a: no requests completed"]
