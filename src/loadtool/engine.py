"""Shared run pipeline: validate -> plan -> checks -> script -> k6 -> report.

Used by both the CLI and the web UI so the two cannot drift.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Mapping

from loadtool import safety
from loadtool.config import ApiFile, ConfigError, parse_duration
from loadtool.plan import RunPlan, build_run_plan
from loadtool.report import Report, aggregate, evaluate_thresholds, write_report_json
from loadtool.runner import K6Result, check_k6, run_k6
from loadtool.script import generate_script
from loadtool.templates import missing_env, validate_placeholders


class BlockedHostError(ConfigError):
    def __init__(self, hosts: list[str]):
        self.hosts = list(hosts)
        super().__init__(f"target host(s) {', '.join(self.hosts)} match blocked_hosts; "
                         "pass --allow-blocked-host if you really mean it")


@dataclass(frozen=True)
class RunRequest:
    selected: tuple[str, ...]
    rate: int
    duration: str
    connection: str | None = None
    max_vus: int = 2000
    allow_blocked_host: bool = False


@dataclass(frozen=True)
class PreparedRun:
    plan: RunPlan
    confirmation: str
    warnings: tuple[str, ...]
    hosts: tuple[str, ...]
    blocked_hosts: tuple[str, ...]


@dataclass(frozen=True)
class RunOutcome:
    out_dir: Path
    report: Report
    breaches: list[str]
    thresholds_configured: bool
    k6: K6Result


def prepare_run(api_file: ApiFile, req: RunRequest, env: Mapping[str, str], k6: str = "k6") -> PreparedRun:
    wanted = set(req.selected)
    for a in api_file.apis:
        if a.name in wanted:
            validate_placeholders(a)
    plan = build_run_plan(api_file, list(req.selected), req.rate, parse_duration(req.duration),
                          connection_override=req.connection, vu_budget=req.max_vus)
    # Env vars are needed only by the APIs actually being hit (and must be
    # present before the blocked-host check resolves ${VAR} hosts).
    missing = missing_env([s.api for s in plan.scenarios], env)
    if missing:
        raise ConfigError(f"environment variable(s) not set: {', '.join(missing)}")

    patterns = list(api_file.blocked_hosts) + safety.load_user_blocked_hosts(safety.USER_CONFIG)
    blocked = safety.blocked_targets(plan, patterns, env)
    if blocked and not req.allow_blocked_host:
        raise BlockedHostError(blocked)

    check_k6(k6)
    return PreparedRun(
        plan=plan,
        confirmation=safety.confirmation_text(plan, env),
        warnings=tuple(plan.warnings),
        hosts=tuple(safety.target_hosts(plan, env)),
        blocked_hosts=tuple(blocked),
    )


def make_results_dir(root: Path, plan: RunPlan) -> Path:
    names = "+".join(s.api.name for s in plan.scenarios)
    names = re.sub(r"[^A-Za-z0-9_.+-]", "_", names)[:60]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    d = root / f"{stamp}-{names}"
    n = 1
    while d.exists():
        n += 1
        d = root / f"{stamp}-{names}-{n}"
    d.mkdir(parents=True)
    return d


def execute_run(api_file: ApiFile, prepared: PreparedRun, results_root: Path, k6: str = "k6",
                extra_env: Mapping[str, str] | None = None, dashboard_port: int = -1,
                stop_event: threading.Event | None = None,
                on_started: Callable[[Path], None] | None = None,
                run_k6_fn: Callable[..., K6Result] = run_k6) -> RunOutcome:
    plan = prepared.plan
    out = make_results_dir(results_root, plan)
    if on_started is not None:
        on_started(out)
    script_path = out / "script.js"
    script_path.write_text(generate_script(plan))
    (out / ("apis" + (api_file.path.suffix or ".yaml"))).write_text(api_file.source_text)

    # Only pass the optional knobs when set, so a minimal runner stand-in
    # (as used by the CLI tests) keeps working.
    opts: dict = {}
    if extra_env:
        opts["extra_env"] = extra_env
    if dashboard_port != -1:
        opts["dashboard_port"] = dashboard_port
    if stop_event is not None:
        opts["stop_event"] = stop_event
    result = run_k6_fn(script_path, out, exe=k6, **opts)
    report = aggregate(result.raw_path, plan, interrupted=result.interrupted)
    breaches = evaluate_thresholds(report, plan)
    thresholds_set = any(s.api.thresholds.is_set() for s in plan.scenarios)
    write_report_json(report, breaches, out / "report.json", thresholds_configured=thresholds_set)
    return RunOutcome(out, report, breaches, thresholds_set, result)
