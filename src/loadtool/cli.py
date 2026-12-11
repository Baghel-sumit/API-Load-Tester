"""`loadtool run` and `loadtool ui` — the command-line entry points."""
from __future__ import annotations

import os
import secrets
import signal
import socket
import sys
import webbrowser
from pathlib import Path
from typing import Optional

import typer
import uvicorn
from rich.console import Console
from rich.markup import escape

from loadtool.config import ApiFile, ConfigError, load_api_file, parse_duration
from loadtool.engine import RunRequest, execute_run, prepare_run
from loadtool.report import render
from loadtool.runner import K6Unavailable, free_port
from loadtool.templates import validate_placeholders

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

        # 3. Plan, env, blocked hosts and k6 checks (shared with the UI).
        req = RunRequest(tuple(api), rate, duration, connection=connection, max_vus=max_vus,
                         allow_blocked_host=allow_blocked_host)
        prepared = prepare_run(api_file, req, os.environ, k6)
    except (ConfigError, K6Unavailable) as e:
        raise _fail(console, str(e))
    except KeyboardInterrupt:
        console.print("Aborted")
        raise typer.Exit(EXIT_OK)

    # 6. Confirm.
    for w in prepared.warnings:
        console.print(f"[yellow]Warning: {escape(w)}[/]", soft_wrap=True)
    console.print(escape(prepared.confirmation), soft_wrap=True)
    if not yes and not typer.confirm("Proceed?", default=False):
        console.print("Aborted")
        raise typer.Exit(EXIT_OK)

    # 7-9. Results folder, run, report.
    outcome = execute_run(api_file, prepared, results_dir, k6=k6)
    result, out, breaches = outcome.k6, outcome.out_dir, outcome.breaches
    render(outcome.report, breaches, console, thresholds_configured=outcome.thresholds_configured)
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


def pick_port(preferred: int) -> int:
    """``preferred`` if it can be bound on 127.0.0.1, else a free port (also for 0)."""
    if preferred:
        try:
            with socket.socket() as s:
                s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            pass
    return free_port()


def _sighup_to_sigterm(signum, frame) -> None:
    # Closing the terminal sends SIGHUP, which would kill Python and leave k6 (run from a
    # background thread, so the runner's own handlers aren't installed) generating load.
    # SIGTERM takes uvicorn's graceful shutdown path, whose app lifespan stops k6.
    os.kill(os.getpid(), signal.SIGTERM)


@app.command()
def ui(
    collections_dir: Path = typer.Argument(Path("collections"), metavar="[COLLECTIONS_DIR]",
                                           help="Folder of collection files (created if missing)."),
    port: int = typer.Option(8089, "--port", min=0, max=65535,
                             help="Port on 127.0.0.1 (a free one if taken; 0 = any)."),
    results_dir: Path = typer.Option(Path("results"), "--results-dir"),
    k6: str = typer.Option("k6", "--k6", help="Path to the k6 executable."),
    no_open: bool = typer.Option(False, "--no-open", help="Don't open a browser tab."),
) -> None:
    """Start the local web UI (127.0.0.1 only) and open it in the browser."""
    from loadtool.ui.app import create_app, stop_runs_for_exit  # FastAPI is only needed here

    collections_dir.mkdir(parents=True, exist_ok=True)
    key = secrets.token_urlsafe(24)
    chosen = pick_port(port)
    web = create_app(collections_dir, results_dir, k6, key=key, port=chosen,
                     shell_env=dict(os.environ))
    url = f"http://127.0.0.1:{chosen}/?key={key}"
    typer.echo(f"loadtool UI: {url}  (Ctrl-C to stop)")
    if not no_open:
        webbrowser.open(url)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _sighup_to_sigterm)
    try:
        uvicorn.run(web, host="127.0.0.1", port=chosen, log_level="warning")
    finally:
        # The app's lifespan normally stops a run on Ctrl-C; if uvicorn is forced out
        # (a second Ctrl-C, an error) k6 must still not be left generating load.
        stop_runs_for_exit(web.state.runs)
