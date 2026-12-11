"""Postman Collection v2.1 import: map a export to a preview, then to loadtool YAML.

Secret values never leave ``ImportPreview.variables`` (server memory): the YAML and
``to_json()`` only ever carry ``${VAR}`` references.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import Iterable

import yaml

from loadtool.config import METHODS, ConfigError
from loadtool.store import _slug

_VAR = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
SECRET_NAME = re.compile(r"(?i)authorization|token|api[-_]?key|secret|cookie")
_DYNAMIC = {
    "$guid": "{{uuid}}",
    "$randomUUID": "{{uuid}}",
    "$timestamp": "{{timestamp_s}}",
    "$randomInt": "{{random_int:0:1000}}",
}
_BASE = re.compile(r"^(\$\{[A-Z0-9_]+\})(/|$)")


@dataclass
class ImportItem:
    id: int
    source_name: str
    name: str
    method: str
    url: str
    api: dict | None
    warnings: list[str]
    skipped: bool


@dataclass
class ImportPreview:
    collection_name: str
    suggested_file: str
    base_url: str | None
    items: list[ImportItem]
    variables: dict[str, str]
    script_count: int

    def to_json(self) -> dict:
        data = asdict(self)
        data["variables"] = sorted(self.variables)
        return data


def var_name(postman_name: str) -> str:
    name = re.sub(r"[^A-Za-z0-9]+", "_", postman_name.strip()).upper()
    return "_" + name if name[:1].isdigit() else name


def env_values(env_json: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for v in env_json.get("values") or []:
        if isinstance(v, dict) and v.get("enabled", True) and v.get("key"):
            out[var_name(str(v["key"]))] = "" if v.get("value") is None else str(v["value"])
    return out


class SecretMapper:
    """Maps literal secrets to ${AUTH_TOKEN…} variables; names in ``taken`` are never reused."""

    def __init__(self, variables: dict[str, str], taken: Iterable[str] = ()):
        self.variables = variables
        self.taken = set(taken)

    def sub(self, text: str, field_name: str, warnings: list[str]) -> str:
        def repl(m: re.Match) -> str:
            key = m.group(1)
            if key.startswith("$"):
                if key in _DYNAMIC:
                    return _DYNAMIC[key]
                warnings.append(f"{field_name}: {{{{{key}}}}} replaced with {{{{uuid}}}}")
                return "{{uuid}}"
            return "${" + var_name(key) + "}"
        return _VAR.sub(repl, text)

    def secret(self, value: str) -> str:
        """Store a literal secret as a variable (same value -> same name) and return ${NAME}."""
        for k, v in self.variables.items():
            if k.startswith("AUTH_TOKEN") and v == value:
                return "${" + k + "}"
        name, n = "AUTH_TOKEN", 1
        while name in self.variables or name in self.taken:
            n += 1
            name = f"AUTH_TOKEN_{n}"
        self.variables[name] = value
        return "${" + name + "}"

    def value(self, raw: str, field_name: str, warnings: list[str], secret: bool = False) -> str:
        if secret and raw and "{{" not in raw:
            return self.secret(raw)
        return self.sub(raw, field_name, warnings)


def _auth_params(auth: dict) -> dict[str, str]:
    block = auth.get(auth.get("type", ""))
    if isinstance(block, dict):
        return {str(k): "" if v is None else str(v) for k, v in block.items()}
    return {str(p.get("key")): "" if p.get("value") is None else str(p["value"])
            for p in block or [] if isinstance(p, dict)}


def _count_scripts(events) -> int:
    n = 0
    for e in events or []:
        if not isinstance(e, dict) or e.get("listen") not in ("prerequest", "test"):
            continue
        exec_ = (e.get("script") or {}).get("exec")
        if isinstance(exec_, str):
            exec_ = [exec_]
        if any(str(line).strip() for line in exec_ or []):
            n += 1
    return n


def hide_query_secrets(url: str, mapper: "SecretMapper") -> str:
    """Replace literal values of secret-named query params with ${AUTH_TOKEN…}."""
    base, sep, query = url.partition("?")
    if not sep:
        return url
    query, hsep, frag = query.partition("#")
    parts = []
    for param in query.split("&"):
        key, eq, value = param.partition("=")
        if eq and value and SECRET_NAME.search(key) and "{{" not in value and "${" not in value:
            param = f"{key}={mapper.secret(value)}"
        parts.append(param)
    return base + "?" + "&".join(parts) + hsep + frag


def _slug_name(parts: list[str]) -> str:
    return re.sub(r"[^a-z0-9]+", "_", "_".join(parts).lower()).strip("_") or "request"


def build_preview(collection_json: dict, env_json: dict | None = None,
                  taken: Iterable[str] = ()) -> ImportPreview:
    """``taken``: names a new secret variable must not get (already in use elsewhere)."""
    info = collection_json.get("info") or {}
    schema = str(info.get("schema", ""))
    if "v2.1.0" not in schema and "v2.0.0" not in schema:
        raise ConfigError("only Postman Collection v2.1 exports are supported; re-export as v2.1")

    variables: dict[str, str] = {}
    for v in collection_json.get("variable") or []:
        if isinstance(v, dict) and v.get("key") and not v.get("disabled"):
            variables[var_name(str(v["key"]))] = "" if v.get("value") is None else str(v["value"])
    if env_json:
        variables.update(env_values(env_json))

    mapper = SecretMapper(variables, taken)
    items: list[ImportItem] = []
    used: set[str] = set()
    scripts = [0]

    def walk(nodes, folders: list[str], inherited_auth):
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            auth = node.get("auth", inherited_auth) if "auth" in node else inherited_auth
            if "item" in node:
                scripts[0] += _count_scripts(node.get("event"))
                walk(node["item"], folders + [str(node.get("name", ""))], auth)
            else:
                scripts[0] += _count_scripts(node.get("event"))
                request = node.get("request")
                items.append(_map_item(node, request if isinstance(request, dict) else {},
                                       folders, auth))

    def unique(base: str) -> str:
        cand, n = base, 1
        while cand in used:
            n += 1
            cand = f"{base}_{n}"
        used.add(cand)
        return cand

    def _map_item(node: dict, request: dict, folders: list[str], inherited) -> ImportItem:
        title = str(node.get("name", ""))
        warnings: list[str] = []
        name = unique(_slug_name(folders + [title]))
        method = str(request.get("method") or "GET").upper()
        auth = request.get("auth", inherited) if "auth" in request else inherited

        url_raw = request.get("url")
        if isinstance(url_raw, dict):
            url_raw = url_raw.get("raw")
        url = ""
        skip: str | None = None
        if not url_raw or not isinstance(url_raw, str):
            skip = "no URL"
        else:
            url = mapper.sub(hide_query_secrets(url_raw.strip(), mapper), "url", warnings)
            if not re.match(r"(https?://|\$\{|/)", url):
                url = "https://" + url
                warnings.append("url: no scheme, prefixed https://")
        if skip is None and method not in METHODS:
            skip = f"method {method} not supported"

        headers: dict[str, str] = {}
        for h in request.get("header") or []:
            if not isinstance(h, dict) or h.get("disabled") or not h.get("key"):
                continue
            key = str(h["key"])
            headers[key] = mapper.value(str(h.get("value") or ""), f"header {key}", warnings,
                                        secret=bool(SECRET_NAME.search(key)))

        if isinstance(auth, dict) and auth.get("type") not in (None, "noauth"):
            p, kind = _auth_params(auth), auth["type"]
            if kind == "bearer":
                token = mapper.value(p.get("token", ""), "auth", warnings, secret=True)
                if token:
                    headers.setdefault("Authorization", f"Bearer {token}")
            elif kind == "apikey" and p.get("key"):
                value = mapper.value(p.get("value", ""), "auth", warnings, secret=True)
                if p.get("in", "header") == "query":
                    if url:
                        url += ("&" if "?" in url else "?") + f"{p['key']}={value}"
                else:
                    headers.setdefault(p["key"], value)
            else:
                warnings.append(f"auth type '{kind}' not imported")

        body = None
        raw_body = request.get("body")
        if skip is None and isinstance(raw_body, dict) and method not in ("GET", "HEAD"):
            mode = raw_body.get("mode")
            if mode == "raw":
                text = str(raw_body.get("raw") or "")
                if text.strip():
                    try:
                        body = json.loads(mapper.sub(text, "body", warnings))
                    except ValueError:
                        skip = "body is not JSON"
            elif mode:
                skip = f"{mode} body not supported"
        if skip:
            warnings.append(skip)

        api = None
        if not skip:
            api = {"name": name, "method": method, "url": url}
            if headers:
                api["headers"] = headers
            if body is not None:
                api["body"] = body
        return ImportItem(id=len(items), source_name=" / ".join(folders + [title]), name=name,
                          method=method, url=url, api=api, warnings=warnings, skipped=bool(skip))

    scripts[0] += _count_scripts(collection_json.get("event"))
    walk(collection_json.get("item"), [], collection_json.get("auth"))

    live = [i for i in items if not i.skipped]
    base_url = None
    matches = [_BASE.match(i.url) for i in live]
    if live and all(matches) and len({m.group(1) for m in matches}) == 1:
        base_url = matches[0].group(1)
        for i in live:
            i.url = i.api["url"] = i.url[len(base_url):] or "/"

    cname = str(info.get("name") or "postman")
    return ImportPreview(collection_name=cname, suggested_file=(_slug(cname) or "postman") + ".yaml",
                         base_url=base_url, items=items, variables=variables,
                         script_count=scripts[0])


def render_yaml(preview: ImportPreview, selected_ids: Iterable[int]) -> str:
    selected = set(selected_ids)
    apis = [i.api for i in preview.items if i.id in selected and not i.skipped and i.api]
    doc = {"defaults": {"base_url": preview.base_url} if preview.base_url else {}, "apis": apis}
    cname = " ".join(preview.collection_name.split())
    header = (f"# Imported from Postman collection '{cname}'. "
              "Variable values are not stored in this file.\n")
    return header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
