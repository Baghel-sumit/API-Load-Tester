"""FastAPI app for ``loadtool ui``: one static page plus JSON endpoints.

Security model: the server only answers requests addressed to its own loopback
host:port (blocks DNS rebinding), every ``/api/*`` call needs both the HttpOnly
SameSite=Strict ``lt_key`` cookie and the ``X-Loadtool-Key`` header (a custom
header forces a CORS preflight we never grant), and writes carrying a foreign
``Origin`` are refused. Secret variable values only leave the server through
``POST /api/variables/reveal``.
"""
from __future__ import annotations

import secrets
from pathlib import Path
from typing import Mapping

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from loadtool.config import ConfigError
from loadtool.postman import ImportPreview, build_preview, env_values, render_yaml
from loadtool.store import CollectionStore, StoreError, VersionConflict
from loadtool.templates import env_vars_used
from loadtool.ui.variables import Variables

STATIC_DIR = Path(__file__).parent / "static"
COOKIE = "lt_key"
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
    apis: list[str]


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


def _preview(collection: dict, env: dict | None) -> ImportPreview:
    try:
        return build_preview(collection, env)
    except ConfigError:
        raise
    except (AttributeError, TypeError, KeyError, ValueError) as e:
        raise ConfigError(f"could not read Postman export: {e}") from None


def _env_values(env: dict) -> dict[str, str]:
    try:
        return env_values(env)
    except (AttributeError, TypeError, ValueError) as e:
        raise ConfigError(f"could not read Postman environment: {e}") from None


# ---- app ---------------------------------------------------------------------

def create_app(collections_dir: Path, results_dir: Path, k6: str, key: str, port: int,
               shell_env: Mapping[str, str]) -> FastAPI:
    app = FastAPI(title="loadtool", openapi_url=None, docs_url=None, redoc_url=None)
    store = CollectionStore(collections_dir)
    variables = Variables(shell_env)
    app.state.store = store
    app.state.variables = variables
    app.state.runs = None  # Task 8 attaches the RunManager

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
        cookie_ok = _same(request.cookies.get(COOKIE), key)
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
            resp.set_cookie(COOKIE, key, httponly=True, samesite="strict", path="/")
            return resp
        if not _same(request.cookies.get(COOKIE), key):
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
        return {"variables": [
            {"name": n, "set": variables.value(n) is not None, "source": variables.source(n)}
            for n in sorted(used_by(body.file, body.apis))]}

    @app.put("/api/variables", status_code=204)
    def set_variables(body: ValuesBody):
        variables.set_typed(body.values)
        return Response(status_code=204)

    @app.post("/api/variables/reveal")
    def reveal_variable(body: RevealBody):
        value = variables.value(body.name)
        if value is None:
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
        return _preview(body.collection, body.env).to_json()

    @app.post("/api/import")
    def import_collection(body: ImportBody):
        if not body.file.lower().endswith((".yaml", ".yml")):
            raise StoreError("imported collection file name must end in .yaml or .yml")
        preview = _preview(body.collection, body.env)
        file = store.write_new(body.file, render_yaml(preview, body.selected))
        variables.set_imported(preview.variables)
        return {"file": file}

    return app
