"""FastAPI app for ``loadtool ui``: one static page plus JSON endpoints.

Security model: the server only answers requests addressed to its own loopback
host:port (blocks DNS rebinding), every ``/api/*`` call needs both the HttpOnly
SameSite=Strict ``lt_key_<port>`` cookie and the ``X-Loadtool-Key`` header (a custom
header forces a CORS preflight we never grant), and writes carrying a foreign
``Origin`` are refused. Secret variable values only leave the server through
``POST /api/variables/reveal``, and only for variables this session typed or loaded,
or that some collection's API uses (never an arbitrary shell variable).
"""
from __future__ import annotations

import asyncio
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, Mapping

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, PlainTextResponse,
                               RedirectResponse, Response)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from loadtool.config import ApiFile, ConfigError
from loadtool.curl import parse_curl
from loadtool.engine import BlockedHostError, PreparedRun, RunRequest, prepare_run
from loadtool.postman import ImportPreview, build_preview, env_values, render_yaml
from loadtool.store import CollectionStore, StoreError, VersionConflict
from loadtool.templates import env_vars_used
from loadtool.ui.runs import (InvalidRunId, RunBusy, RunManager, RunNotFound, dashboard_path,
                              list_past_runs, read_past_run)
from loadtool.ui.variables import Variables

STATIC_DIR = Path(__file__).parent / "static"
COOKIE_PREFIX = "lt_key_"  # + port: cookies ignore ports, so two `loadtool ui`s must not share one
KEY_HEADER = "x-loadtool-key"
OPEN_URL_TEXT = 'Open the URL printed by "loadtool ui".'


# ---- request bodies ----------------------------------------------------------

class NewCollection(BaseModel):
    name: str


class ApiBody(BaseModel):
    version: str
    api: dict
    force: bool = False


class DefaultsBody(BaseModel):
    version: str
    defaults: dict
    force: bool = False


class NeededBody(BaseModel):
    file: str
    apis: list[str] | None = None  # None: every valid API of the collection


class ValuesBody(BaseModel):
    values: dict[str, str]


class RevealBody(BaseModel):
    name: str


class PostmanEnvBody(BaseModel):
    file: str
    env: dict


class PreviewBody(BaseModel):
    collection: dict
    env: dict | None = None


class ImportBody(BaseModel):
    collection: dict
    env: dict | None = None
    file: str
    selected: list[int]


class CurlBody(BaseModel):
    file: str
    curl: str


class RunBody(BaseModel):
    file: str
    apis: list[str]
    rate: Any = None  # validated by _rate for a clear message
    duration: str
    connection: Literal["reuse", "new"] | None = None


class StartRunBody(RunBody):
    # What the confirm dialog showed: the run starts only if the fresh plan still matches.
    confirmed_hosts: list[str]
    confirmed_blocked_hosts: list[str]


# ---- helpers -----------------------------------------------------------------

def _same(given: str | None, key: str) -> bool:
    if given is None:
        return False
    return secrets.compare_digest(given.encode("utf-8", "replace"), key.encode("utf-8"))


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _validation_message(exc: RequestValidationError) -> str:
    parts = []
    for err in exc.errors():
        if err.get("type") == "json_invalid":
            parts.append("request body is not valid JSON")
            continue
        loc = ".".join(str(p) for p in err.get("loc", ()) if p not in ("body", "query", "path"))
        parts.append(f"{loc}: {err.get('msg')}" if loc else str(err.get("msg")))
    return "; ".join(parts) or "invalid request"


def _preview(collection: dict, env: dict | None, taken: set[str]) -> ImportPreview:
    try:
        return build_preview(collection, env, taken)
    except ConfigError:
        raise
    except (AttributeError, TypeError, KeyError, ValueError) as e:
        raise ConfigError(f"could not read Postman export: {e}") from None


def _env_values(env: dict) -> dict[str, str]:
    try:
        return env_values(env)
    except (AttributeError, TypeError, ValueError) as e:
        raise ConfigError(f"could not read Postman environment: {e}") from None


RATE_MESSAGE = "rate must be a whole number ≥ 1"
HOSTS_CHANGED = "The target hosts changed since you confirmed — review the run again."
STOPPING_MESSAGE = "Stopping the run in progress…"
DASHBOARD_CSP = "sandbox allow-scripts"


def _rate(value: Any) -> int:
    # ASCII digits only: str.isdigit() accepts e.g. "²", which int() rejects
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(RATE_MESSAGE)
    return value


def stop_runs_for_exit(runs: RunManager) -> None:
    """Stop a run in progress (gracefully, so its partial report is written) before exiting."""
    if runs.status()["state"] == "running":
        print(STOPPING_MESSAGE, flush=True)
    runs.shutdown()


# ---- app ---------------------------------------------------------------------

def create_app(collections_dir: Path, results_dir: Path, k6: str, key: str, port: int,
               shell_env: Mapping[str, str]) -> FastAPI:
    store = CollectionStore(collections_dir)
    variables = Variables(shell_env)
    runs = RunManager(results_dir, k6)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            yield
        finally:  # Ctrl-C on `loadtool ui`: stop k6 gracefully so the partial report is written
            await asyncio.to_thread(stop_runs_for_exit, runs)

    app = FastAPI(title="loadtool", openapi_url=None, docs_url=None, redoc_url=None,
                  lifespan=lifespan)
    app.state.store = store
    app.state.variables = variables
    app.state.runs = runs

    cookie = f"{COOKIE_PREFIX}{port}"
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    origins = {f"http://{h}" for h in hosts}

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.headers.get("host") not in hosts:
            return PlainTextResponse("invalid Host header", status_code=400)
        origin = request.headers.get("origin")
        if request.method != "GET" and origin is not None and origin not in origins:
            return _error(403, "cross-origin request rejected")
        path = request.url.path
        if path.startswith("/static/") or path == "/":
            return await call_next(request)  # "/" does its own key/cookie handling
        cookie_ok = _same(request.cookies.get(cookie), key)
        if path == "/api" or path.startswith("/api/"):
            if not (cookie_ok and _same(request.headers.get(KEY_HEADER), key)):
                return _error(403, "missing or wrong key")
        elif not cookie_ok:  # e.g. /files/* (run dashboards)
            return PlainTextResponse(OPEN_URL_TEXT, status_code=403)
        return await call_next(request)

    # -- error mapping (VersionConflict subclasses StoreError: register it first)
    @app.exception_handler(VersionConflict)
    async def _conflict(request: Request, exc: VersionConflict):
        return _error(409, str(exc))

    @app.exception_handler(StoreError)
    async def _store_error(request: Request, exc: StoreError):
        return _error(422, str(exc))

    @app.exception_handler(BlockedHostError)
    async def _blocked(request: Request, exc: BlockedHostError):
        return JSONResponse({"error": str(exc), "blocked_hosts": exc.hosts}, status_code=422)

    @app.exception_handler(RunBusy)
    async def _busy(request: Request, exc: RunBusy):
        return _error(409, str(exc))

    @app.exception_handler(RunNotFound)
    async def _no_run(request: Request, exc: RunNotFound):
        return _error(404, str(exc))

    @app.exception_handler(InvalidRunId)
    async def _bad_run_id(request: Request, exc: InvalidRunId):
        return _error(422, str(exc))

    @app.exception_handler(ConfigError)
    async def _config_error(request: Request, exc: ConfigError):
        return _error(422, str(exc))

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError):
        return _error(422, _validation_message(exc))

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        return _error(exc.status_code, str(exc.detail))

    # -- page --------------------------------------------------------------
    @app.get("/", include_in_schema=False)
    def index(request: Request):
        given = request.query_params.get("key")
        if given is not None and _same(given, key):
            resp = RedirectResponse("/", status_code=303)
            resp.set_cookie(cookie, key, httponly=True, samesite="strict", path="/")
            return resp
        if not _same(request.cookies.get(cookie), key):
            return PlainTextResponse(OPEN_URL_TEXT, status_code=403)
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8").replace("{{KEY}}", key)
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    # -- collections -------------------------------------------------------
    @app.get("/api/collections")
    def list_collections():
        return store.list()

    @app.post("/api/collections")
    def create_collection(body: NewCollection):
        return {"file": store.create(body.name)}

    @app.get("/api/collections/{file}")
    def read_collection(file: str):
        return store.read(file)

    @app.post("/api/collections/{file}/apis")
    def add_api(file: str, body: ApiBody):
        return {"version": store.save_api(file, None, body.api, body.version, body.force)}

    @app.put("/api/collections/{file}/apis/{index}")
    def update_api(file: str, index: int, body: ApiBody):
        return {"version": store.save_api(file, index, body.api, body.version, body.force)}

    @app.delete("/api/collections/{file}/apis/{index}")
    def delete_api(file: str, index: int, version: str, force: bool = False):
        return {"version": store.delete_api(file, index, version, force)}

    @app.put("/api/collections/{file}/defaults")
    def save_defaults(file: str, body: DefaultsBody):
        return {"version": store.save_defaults(file, body.defaults, body.version, body.force)}

    # -- variables ---------------------------------------------------------
    def used_by(file: str, names: list[str] | None = None) -> set[str]:
        apis = [a for a in store.load(file).apis
                if a is not None and (names is None or a.name in names)]
        return env_vars_used(apis)

    @app.post("/api/variables/needed")
    def needed_variables(body: NeededBody):
        apis = [a for a in store.load(body.file).apis
                if a is not None and (body.apis is None or a.name in body.apis)]
        users = {n: [a.name for a in apis if n in env_vars_used([a])]
                 for n in sorted(env_vars_used(apis))}
        return {"variables": [
            {"name": n, "set": variables.value(n) is not None, "source": variables.source(n),
             "apis": names}
            for n, names in users.items()]}

    @app.put("/api/variables", status_code=204)
    def set_variables(body: ValuesBody):
        variables.set_typed(body.values)
        return Response(status_code=204)

    def used_by_any_collection() -> set[str]:
        names: set[str] = set()
        for entry in store.list():
            try:
                names |= used_by(entry["file"])
            except (StoreError, ConfigError, OSError, UnicodeDecodeError):
                continue  # a broken or vanished file names nothing
        return names

    def taken_var_names() -> set[str]:
        # Names a new imported secret must not get: an in-memory value would outrank (or
        # replace) the value a collection, this session or the launching shell relies on.
        return used_by_any_collection() | variables.session_names() | set(shell_env)

    @app.post("/api/variables/reveal")
    def reveal_variable(body: RevealBody):
        # Only variables the UI deals with: never an arbitrary var from the launching shell.
        value = variables.value(body.name)
        known = body.name in variables.session_names() or body.name in used_by_any_collection()
        if value is None or not known:
            return _error(404, f"variable {body.name} is not set")
        return {"value": value}

    @app.post("/api/variables/postman-env")
    def load_postman_env(body: PostmanEnvBody):
        used = used_by(body.file)
        values = {n: v for n, v in _env_values(body.env).items() if n in used and v != ""}
        variables.set_imported(values)
        return {"loaded": len(values)}

    # -- Postman import ----------------------------------------------------
    @app.post("/api/import/preview")
    def import_preview(body: PreviewBody):
        return _preview(body.collection, body.env, taken_var_names()).to_json()

    @app.post("/api/import")
    def import_collection(body: ImportBody):
        if not body.file.lower().endswith((".yaml", ".yml")):
            raise StoreError("imported collection file name must end in .yaml or .yml")
        # same taken names as the preview, so the file gets the names the user saw
        preview = _preview(body.collection, body.env, taken_var_names())
        file = store.write_new(body.file, render_yaml(preview, body.selected))
        variables.set_imported(preview.variables)
        return {"file": file}

    # -- cURL import -------------------------------------------------------
    @app.post("/api/import/curl")
    def import_curl(body: CurlBody):
        # Returns the API mapping (for the editor; nothing is written) and only the *names*
        # of the variables holding the command's secrets: values stay in memory (reveal).
        collection = store.load(body.file)
        if collection.file_error:
            raise ConfigError(collection.file_error)
        base_url = collection.defaults.get("base_url")
        session = variables.session_names()
        result = parse_curl(
            body.curl,
            base_url=base_url if isinstance(base_url, str) else None,
            existing_names=[a["name"] for a in collection.raw_apis
                            if isinstance(a, dict) and isinstance(a.get("name"), str)],
            known_values={n: v for n in session if (v := variables.value(n)) is not None},
            taken_vars=taken_var_names())
        variables.set_imported(result.variables)
        return {"api": result.api, "variables": sorted(result.variables),
                "warnings": result.warnings}

    # -- runs --------------------------------------------------------------
    def prepare(body: RunBody, allow_blocked_host: bool) -> tuple[ApiFile, PreparedRun]:
        rate = _rate(body.rate)
        collection = store.load(body.file)
        if collection.file_error:
            raise ConfigError(collection.file_error)
        api_file = collection.api_file()
        env = {**shell_env, **variables.env_for(env_vars_used(api_file.apis))}
        req = RunRequest(tuple(body.apis), rate, body.duration, body.connection,
                         allow_blocked_host=allow_blocked_host)
        return api_file, prepare_run(api_file, req, env, k6)

    @app.post("/api/runs/plan")
    def plan_run(body: RunBody):
        # allow_blocked_host=True so the confirm dialog can show the block instead of an error
        _, prepared = prepare(body, allow_blocked_host=True)
        return {"confirmation": prepared.confirmation, "warnings": list(prepared.warnings),
                "hosts": list(prepared.hosts), "blocked_hosts": list(prepared.blocked_hosts)}

    @app.post("/api/runs", status_code=202)
    def start_run(body: StartRunBody):
        # Re-plan from what's on disk now, then run only what the user confirmed.
        api_file, prepared = prepare(body, allow_blocked_host=True)
        if set(prepared.hosts) != set(body.confirmed_hosts):
            return _error(409, HOSTS_CHANGED)
        if not set(prepared.blocked_hosts) <= set(body.confirmed_blocked_hosts):
            raise BlockedHostError(list(prepared.blocked_hosts))
        needed = env_vars_used(s.api for s in prepared.plan.scenarios)
        return {"id": runs.start(api_file, prepared, variables.env_for(needed))}

    @app.get("/api/runs/current")
    def current_run():
        return runs.status()

    @app.post("/api/runs/current/stop")
    def stop_run():
        return {"stopping": runs.stop()}

    @app.get("/api/runs")
    def past_runs():
        return list_past_runs(results_dir)

    @app.get("/api/runs/{run_id}")
    def past_run(run_id: str):
        return read_past_run(results_dir, run_id)

    @app.get("/files/{run_id}/dashboard.html")
    def run_dashboard(run_id: str):
        # k6's report embeds collection strings (names, URLs, maybe from Postman imports).
        # Sandboxed to an opaque origin, its scripts can't use our cookie to read the key
        # from "/" or call /api/*. (The k6 report needs no storage, so it still renders.)
        return FileResponse(dashboard_path(results_dir, run_id), media_type="text/html",
                            headers={"Content-Security-Policy": DASHBOARD_CSP})

    return app
