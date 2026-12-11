"""Aggregate k6 raw output into a per-API report; thresholds; rendering."""
from __future__ import annotations

import gzip
import json
import math
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from rich.console import Console
from rich.table import Table

from loadtool.config import ApiSpec
from loadtool.plan import RunPlan

NO_POD = "(none)"
UNDER_DELIVERY_RATIO = 0.95


@dataclass
class PodRow:
    value: str
    requests: int
    share: float
    p95: float | None
    status_counts: dict[str, int]


@dataclass
class ApiReport:
    name: str
    target_rate: int
    achieved_rate: float
    requests: int
    dropped: int
    p50: float | None
    p90: float | None
    p95: float | None
    p99: float | None
    max: float | None
    status_counts: dict[str, int]
    network_errors: dict[str, int]
    errors: int
    error_rate: float
    pods: list[PodRow] | None


@dataclass
class Report:
    apis: list[ApiReport]
    total_rate: int
    duration_s: float
    connection: str
    pod_header: str | None
    interrupted: bool


def _percentile(sorted_vals: list[float], p: float) -> float | None:
    """Nearest-rank percentile."""
    if not sorted_vals:
        return None
    rank = max(1, math.ceil(p / 100 * len(sorted_vals)))
    return sorted_vals[rank - 1]


def _parse_time(text: str) -> float:
    # k6 emits RFC3339 with up to nanosecond precision; trim to microseconds.
    if "." in text:
        head, rest = text.split(".", 1)
        i = 0
        while i < len(rest) and rest[i].isdigit():
            i += 1
        text = f"{head}.{rest[:i][:6].ljust(6, '0')}{rest[i:]}"
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _is_error(status: str, api: ApiSpec) -> bool:
    code = int(status) if status.isdigit() else 0
    if code == 0:
        return True
    if api.expect_status is not None:
        return code not in api.expect_status
    return code >= 400


def _open(path: Path):
    return gzip.open(path, "rt") if path.suffix == ".gz" else open(path)


class _Acc:
    def __init__(self) -> None:
        self.count = 0
        self.values: list[float] = []  # latencies of requests that got an HTTP response
        self.status: dict[str, int] = defaultdict(int)
        self.net: dict[str, int] = defaultdict(int)
        self.errors = 0
        self.dropped = 0
        self.pod_counts: dict[str, int] = defaultdict(int)
        self.pods: dict[str, list[float]] = defaultdict(list)
        self.pod_status: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))


def aggregate(raw_path: Path, plan: RunPlan, interrupted: bool = False) -> Report:
    by_name = {s.api.name: s for s in plan.scenarios}
    accs = {s.api.name: _Acc() for s in plan.scenarios}
    t_min = t_max = None

    raw_path = Path(raw_path)
    if raw_path.exists():
        with _open(raw_path) as f:
            for line in f:
                if '"Point"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue  # a truncated last line after an interrupt
                metric = obj.get("metric")
                data = obj.get("data") or {}
                tags = data.get("tags") or {}
                if metric == "dropped_iterations":
                    key = tags.get("scenario")
                    try:
                        name = plan.by_key(key).api.name
                    except KeyError:
                        continue
                    accs[name].dropped += int(data.get("value", 0))
                    continue
                if metric != "lt_req":
                    continue
                name = tags.get("api")
                if name not in accs:
                    continue
                acc = accs[name]
                value = float(data.get("value", 0))
                status = str(tags.get("status", "0"))
                acc.count += 1
                got_response = status != "0"
                if got_response:
                    acc.values.append(value)
                    acc.status[status] += 1
                else:
                    # Network errors (refused, reset, timeout) have no meaningful
                    # latency; keep them out of the percentiles.
                    acc.net[str(tags.get("err") or "unknown")] += 1
                if _is_error(status, by_name[name].api):
                    acc.errors += 1
                if plan.pod_header is not None:
                    pod = tags.get("pod") or NO_POD
                    acc.pod_counts[pod] += 1
                    if got_response:
                        acc.pods[pod].append(value)
                    acc.pod_status[pod][status] += 1
                if "time" in data:
                    t = _parse_time(data["time"])
                    t_min = t if t_min is None else min(t_min, t)
                    t_max = t if t_max is None else max(t_max, t)

    if interrupted:
        span = (t_max - t_min) if t_min is not None else 0.0
        duration = max(1.0, span)
    else:
        duration = float(plan.duration_s)

    apis: list[ApiReport] = []
    for s in plan.scenarios:
        acc = accs[s.api.name]
        vals = sorted(acc.values)
        n = acc.count
        pods = None
        if plan.pod_header is not None:
            pods = [
                PodRow(value=pod, requests=cnt, share=cnt / n if n else 0.0,
                       p95=_percentile(sorted(acc.pods.get(pod, [])), 95),
                       status_counts=dict(sorted(acc.pod_status[pod].items())))
                for pod, cnt in acc.pod_counts.items()
            ]
            pods.sort(key=lambda r: (-r.requests, r.value == NO_POD, r.value))
        apis.append(ApiReport(
            name=s.api.name, target_rate=s.rate, achieved_rate=n / duration, requests=n,
            dropped=acc.dropped,
            p50=_percentile(vals, 50), p90=_percentile(vals, 90), p95=_percentile(vals, 95),
            p99=_percentile(vals, 99), max=vals[-1] if vals else None,
            status_counts=dict(sorted(acc.status.items())),
            network_errors=dict(sorted(acc.net.items())),
            errors=acc.errors, error_rate=acc.errors / n if n else 0.0, pods=pods))

    return Report(apis=apis, total_rate=plan.total_rate, duration_s=duration,
                  connection=plan.connection, pod_header=plan.pod_header,
                  interrupted=interrupted)


def evaluate_thresholds(report: Report, plan: RunPlan) -> list[str]:
    specs = {s.api.name: s.api for s in plan.scenarios}
    breaches: list[str] = []
    for r in report.apis:
        th = specs[r.name].thresholds
        if not th.is_set():
            continue
        if r.requests == 0:
            breaches.append(f"{r.name}: no requests completed")
            continue
        if th.p95_ms is not None and r.p95 is not None and r.p95 > th.p95_ms:
            breaches.append(f"{r.name}: p95 {r.p95:.0f}ms > {th.p95_ms:.0f}ms")
        if th.error_rate is not None and r.error_rate > th.error_rate:
            breaches.append(f"{r.name}: error rate {r.error_rate:.2%} > {th.error_rate:.2%}")
        if r.dropped > 0:
            breaches.append(f"{r.name}: {r.dropped} requests dropped")
    return breaches


def _ms(v: float | None) -> str:
    return "-" if v is None else f"{v:.0f}"


def _counts(d: dict[str, int]) -> str:
    return ", ".join(f"{k}×{v}" for k, v in d.items()) or "-"


def render(report: Report, breaches: list[str], console: Console,
           thresholds_configured: bool = False) -> None:
    head = (f"Connection: {report.connection}   Target total: {report.total_rate}/s   "
            f"Duration: {report.duration_s:.0f}s")
    if report.interrupted:
        head += "   [bold red]INTERRUPTED (partial results)[/]"
    console.print(head)

    t = Table(title="Results per API")
    for col in ("API", "Target/s", "Achieved/s", "Requests", "Dropped", "p50 ms", "p90 ms",
                "p95 ms", "p99 ms", "max ms", "Error rate", "Status codes", "Network errors"):
        t.add_column(col, justify="left" if col in ("API", "Status codes", "Network errors") else "right")
    for r in report.apis:
        dropped = f"[bold red]{r.dropped}[/]" if r.dropped else "0"
        t.add_row(r.name, str(r.target_rate), f"{r.achieved_rate:.1f}", str(r.requests), dropped,
                  _ms(r.p50), _ms(r.p90), _ms(r.p95), _ms(r.p99), _ms(r.max),
                  f"{r.error_rate:.2%}", _counts(r.status_counts), _counts(r.network_errors))
    console.print(t)

    for r in report.apis:
        if r.pods is None:
            continue
        pt = Table(title=f"{r.name}: requests by {report.pod_header}")
        for col in (report.pod_header or "pod", "Requests", "Share", "p95 ms", "Status codes"):
            pt.add_column(col)
        for p in r.pods:
            pt.add_row(p.value, str(p.requests), f"{p.share:.1%}", _ms(p.p95), _counts(p.status_counts))
        console.print(pt)

    if any(r.dropped for r in report.apis):
        console.print("[bold red]Some requests were dropped: k6 could not keep up with the target "
                      "rate (raise --max-vus or check the server's latency).[/]")
    if not report.interrupted:
        for r in report.apis:
            if r.achieved_rate < UNDER_DELIVERY_RATIO * r.target_rate:
                console.print(f"[bold red]{r.name}: achieved {r.achieved_rate:.1f}/s is below "
                              f"target {r.target_rate}/s — the requested load was not delivered.[/]")
    for b in breaches:
        console.print(f"[bold red]✗ {b}[/]")
    if thresholds_configured and not breaches:
        console.print("[bold green]All thresholds passed[/]")


def write_report_json(report: Report, breaches: list[str], path: Path,
                      thresholds_configured: bool = False, k6_exit_code: int = 0) -> None:
    data = asdict(report)
    data["breaches"] = list(breaches)
    data["thresholds_configured"] = thresholds_configured
    data["k6_exit_code"] = k6_exit_code
    Path(path).write_text(json.dumps(data, indent=2))
