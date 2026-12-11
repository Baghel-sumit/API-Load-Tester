"""Load and validate the API definition file (YAML or JSON)."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"}
CONNECTION_MODES = {"reuse", "new"}
_DURATION_RE = re.compile(r"^(\d+)([smh]?)$")
_UNIT_SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600}


class ConfigError(Exception):
    """Invalid user input: API file, flags or environment."""


@dataclass(frozen=True)
class Thresholds:
    p95_ms: float | None = None
    error_rate: float | None = None

    def is_set(self) -> bool:
        return self.p95_ms is not None or self.error_rate is not None


@dataclass(frozen=True)
class ApiSpec:
    name: str
    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: Any | None = None
    timeout_s: float = 30.0
    weight: float = 1.0
    expect_status: tuple[int, ...] | None = None
    connection: str = "reuse"
    thresholds: Thresholds = Thresholds()


@dataclass(frozen=True)
class ApiFile:
    path: Path
    apis: tuple[ApiSpec, ...]
    pod_header: str | None
    blocked_hosts: tuple[str, ...]
    source_text: str

    def get(self, name: str) -> ApiSpec:
        for api in self.apis:
            if api.name == name:
                return api
        known = ", ".join(a.name for a in self.apis)
        raise ConfigError(f"unknown api '{name}' (known: {known})")


def parse_duration(text: str) -> int:
    """'90s' -> 90, '2m' -> 120, '1h' -> 3600, '45' -> 45. Must be > 0."""
    m = _DURATION_RE.match(str(text).strip())
    if not m or int(m.group(1)) <= 0:
        raise ConfigError(f"invalid duration '{text}' (use e.g. 90s, 2m, 1h)")
    return int(m.group(1)) * _UNIT_SECONDS[m.group(2)]


def _parse_thresholds(raw: Any, where: str) -> dict[str, float]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: thresholds must be a mapping")
    out: dict[str, float] = {}
    for key in ("p95_ms", "error_rate"):
        if key in raw and raw[key] is not None:
            try:
                out[key] = float(raw[key])
            except (TypeError, ValueError):
                raise ConfigError(f"{where}: thresholds.{key} must be a number") from None
    unknown = set(raw) - {"p95_ms", "error_rate"}
    if unknown:
        raise ConfigError(f"{where}: unknown threshold(s) {sorted(unknown)}")
    return out


def _str_headers(raw: Any, where: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: headers must be a mapping")
    return {str(k): str(v) for k, v in raw.items()}


def _parse_api(raw: Any, index: int, defaults: dict, base_dir: Path,
               default_headers: dict[str, str], default_thresholds: dict[str, float]) -> ApiSpec:
    if not isinstance(raw, dict):
        raise ConfigError(f"apis[{index}]: must be a mapping")
    name = raw.get("name")
    if not name or not isinstance(name, str):
        raise ConfigError(f"apis[{index}]: missing name")
    where = f"api '{name}'"

    method = str(raw.get("method", "")).upper()
    if method not in METHODS:
        raise ConfigError(f"{where}: invalid method '{raw.get('method')}' (use {sorted(METHODS)})")

    url = raw.get("url")
    if not url or not isinstance(url, str):
        raise ConfigError(f"{where}: missing url")
    if url.startswith("/"):
        base = defaults.get("base_url")
        if not base:
            raise ConfigError(f"{where}: relative url '{url}' needs defaults.base_url")
        url = str(base).rstrip("/") + url
    elif not re.match(r"^https?://", url) and not url.startswith("${"):
        raise ConfigError(f"{where}: url must start with http(s):// or /")

    if "body" in raw and "body_file" in raw:
        raise ConfigError(f"{where}: use either body or body_file, not both")
    body = raw.get("body")
    if "body_file" in raw:
        body_path = base_dir / str(raw["body_file"])
        if not body_path.is_file():
            raise ConfigError(f"{where}: body_file '{raw['body_file']}' not found")
        try:
            body = json.loads(body_path.read_text())
        except json.JSONDecodeError as e:
            raise ConfigError(f"{where}: body_file '{raw['body_file']}' is not valid JSON: {e}") from None

    timeout_s = float(parse_duration(raw["timeout"])) if "timeout" in raw else 30.0

    try:
        weight = float(raw.get("weight", 1))
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: weight must be a number") from None
    if weight <= 0:
        raise ConfigError(f"{where}: weight must be > 0")

    expect = raw.get("expect_status")
    if expect is not None:
        if isinstance(expect, int):
            expect = [expect]
        try:
            expect = tuple(int(s) for s in expect)
        except (TypeError, ValueError):
            raise ConfigError(f"{where}: expect_status must be a list of status codes") from None

    connection = str(raw.get("connection", defaults.get("connection", "reuse")))
    if connection not in CONNECTION_MODES:
        raise ConfigError(f"{where}: connection must be 'reuse' or 'new', got '{connection}'")

    headers = {**default_headers, **_str_headers(raw.get("headers"), where)}
    thresholds = Thresholds(**{**default_thresholds, **_parse_thresholds(raw.get("thresholds"), where)})

    return ApiSpec(name=name, method=method, url=url, headers=headers, body=body,
                   timeout_s=timeout_s, weight=weight, expect_status=expect,
                   connection=connection, thresholds=thresholds)


def load_api_file(path: Path) -> ApiFile:
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"API file '{path}' not found")
    text = path.read_text()
    try:
        data = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as e:
        raise ConfigError(f"could not parse '{path}': {e}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"could not parse '{path}': top level must be a mapping with 'apis'")

    defaults = data.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise ConfigError("defaults must be a mapping")
    raw_apis = data.get("apis")
    if not raw_apis:
        raise ConfigError(f"no apis defined in '{path}'")
    if not isinstance(raw_apis, list):
        raise ConfigError("apis must be a list")

    default_headers = _str_headers(defaults.get("headers"), "defaults")
    default_thresholds = _parse_thresholds(defaults.get("thresholds"), "defaults")
    apis: list[ApiSpec] = []
    seen: set[str] = set()
    for i, raw in enumerate(raw_apis):
        api = _parse_api(raw, i, defaults, path.parent, default_headers, default_thresholds)
        if api.name in seen:
            raise ConfigError(f"duplicate api name '{api.name}'")
        seen.add(api.name)
        apis.append(api)

    blocked = defaults.get("blocked_hosts") or []
    if isinstance(blocked, str):
        blocked = [blocked]
    pod_header = defaults.get("pod_header")

    return ApiFile(path=path, apis=tuple(apis),
                   pod_header=str(pod_header) if pod_header else None,
                   blocked_hosts=tuple(str(b) for b in blocked),
                   source_text=text)
