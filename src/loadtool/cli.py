"""`loadtool run` — the command-line entry point."""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape

from loadtool import safety
from loadtool.config import ApiFile, ConfigError, load_api_file, parse_duration
from loadtool.plan import RunPlan, build_run_plan
from loadtool.report import aggregate, evaluate_thresholds, render, write_report_json
from loadtool.runner import K6Unavailable, check_k6, run_k6
from loadtool.script import generate_script
from loadtool.templates import missing_env, validate_placeholders

EXIT_OK, EXIT_BREACH, EXIT_USAGE, EXIT_K6, EXIT_INTERRUPTED = 0, 1, 2, 3, 130

app = typer.Typer(add_completion=False, help="Constant-rate API load testing driven by k6.")


@app.callback()
def main() -> None:
    """Constant-rate API load testing driven by k6."""


def _fail(console: Console, msg: str, code: int = EXIT_USAGE) -> typer.Exit:
    console.print(f"[bold red]Error:[/] {escape(msg)}", soft_wrap=True)
    return typer.Exit(code)


def _prompt_missing(api_file: ApiFile, apis, rate, duration):
    import questionary  # imported lazily: only needed interactively

    if not apis:
        apis = questionary.checkbox(
            "Which APIs?", choices=[a.name for a in api_file.apis],
            validate=lambda sel: bool(sel) or "Select at least one API").ask()
        if apis is None:
            raise KeyboardInterrupt
    if rate is None:
        ans = questionary.text(
            "Requests/second (total across selected APIs):", default="1000",
            validate=lambda s: (s.isdigit() and int(s) >= 1) or "Enter a whole number ≥ 1").ask()
        if ans is None:
            raise KeyboardInterrupt
        rate = int(ans)
    if duration is None:
        def _valid(s: str):
            try:
                parse_duration(s)
                return True
            except ConfigError:
                return "Use e.g. 90s, 2m, 1h"
        duration = questionary.text("Duration:", default="2m", validate=_valid).ask()
        if duration is None:
            raise KeyboardInterrupt
    return apis, rate, duration


def _results_dir(root: Path, plan: RunPlan) -> Path:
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


@app.command()
def run(
    api_file_path: Path = typer.Argument(..., metavar="API_FILE", help="YAML/JSON file listing the APIs."),
    api: Optional[list[str]] = typer.Option(None, "--api", help="API name to hit (repeatable)."),
    rate: Optional[int] = typer.Option(None, "--rate", help="Total requests/second across selected APIs."),
    duration: Optional[str] = typer.Option(None, "--duration", help="e.g. 90s, 2m, 1h."),
    connection: Optional[str] = typer.Option(None, "--connection", help="reuse | new"),
    max_vus: int = typer.Option(2000, "--max-vus", help="Overall k6 virtual-user budget."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    allow_blocked_host: bool = typer.Option(False, "--allow-blocked-host",
                                            help="Run even if a target matches blocked_hosts."),
    results_dir: Path = typer.Option(Path("results"), "--results-dir"),
    k6: str = typer.Option("k6", "--k6", help="Path to the k6 executable."),
) -> None:
    """Hit the selected APIs at a constant total rate and report the results."""
    console = Console(highlight=False)
    if not console.is_terminal:
        # CI logs / pipes: Rich would default to 80 columns and truncate the table.
        console = Console(highlight=False, width=220)
    try:
        # 1. Load and validate everything that can fail before any request.
        api_file = load_api_file(api_file_path)
        for a in api_file.apis:
            validate_placeholders(a)

        # 2. Ask for whatever wasn't given as a flag.
        if not api or rate is None or duration is None:
            if not sys.stdin.isatty():
                need = [f for f, v in (("--api", api), ("--rate", rate), ("--duration", duration))
                        if not v and v != 0]
                raise ConfigError(f"not running interactively; pass {', '.join(need)}")
            api, rate, duration = _prompt_missing(api_file, api, rate, duration)

        # 3. Plan.
        plan = build_run_plan(api_file, api, rate, parse_duration(duration),
                              connection_override=connection, vu_budget=max_vus)
        # Env vars are needed only by the APIs actually being hit (and must be
        # present before the blocked-host check resolves ${VAR} hosts).
        missing = missing_env([s.api for s in plan.scenarios], os.environ)
        if missing:
            raise ConfigError(f"environment variable(s) not set: {', '.join(missing)}")

        # 4. Blocked hosts.
        patterns = list(api_file.blocked_hosts) + safety.load_user_blocked_hosts(safety.USER_CONFIG)
        blocked = safety.blocked_targets(plan, patterns)
        if blocked and not allow_blocked_host:
            raise ConfigError(f"target host(s) {', '.join(blocked)} match blocked_hosts; "
                              "pass --allow-blocked-host if you really mean it")

        # 5. k6 present?
        check_k6(k6)
    except (ConfigError, K6Unavailable) as e:
        raise _fail(console, str(e))
    except KeyboardInterrupt:
        console.print("Aborted")
        raise typer.Exit(EXIT_OK)

    # 6. Confirm.
    for w in plan.warnings:
        console.print(f"[yellow]Warning: {escape(w)}[/]", soft_wrap=True)
    console.print(escape(safety.confirmation_text(plan)), soft_wrap=True)
    if not yes and not typer.confirm("Proceed?", default=False):
        console.print("Aborted")
        raise typer.Exit(EXIT_OK)

    # 7. Results folder.
    out = _results_dir(results_dir, plan)
    script_path = out / "script.js"
    script_path.write_text(generate_script(plan))
    (out / ("apis" + (api_file.path.suffix or ".yaml"))).write_text(api_file.source_text)

    # 8. Run.
    result = run_k6(script_path, out, exe=k6)

    # 9. Report.
    report = aggregate(result.raw_path, plan, interrupted=result.interrupted)
    breaches = evaluate_thresholds(report, plan)
    thresholds_set = any(s.api.thresholds.is_set() for s in plan.scenarios)
    render(report, breaches, console, thresholds_configured=thresholds_set)
    write_report_json(report, breaches, out / "report.json")
    console.print(f"Results saved in {out}", soft_wrap=True)
    if result.dashboard_path is not None:
        console.print(f"Charts: {result.dashboard_path}", soft_wrap=True)

    # 10. Exit code.
    if result.interrupted:
        raise typer.Exit(EXIT_INTERRUPTED)
    if result.exit_code != 0:
        console.print(f"[bold red]k6 exited with code {result.exit_code}[/]")
        raise typer.Exit(EXIT_K6)
    if breaches:
        raise typer.Exit(EXIT_BREACH)
    raise typer.Exit(EXIT_OK)
