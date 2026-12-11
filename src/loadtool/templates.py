"""Static checks for ${ENV} references and {{placeholder}} expressions.

Both are resolved later, inside k6, at request time. These checks only make
sure a run will not fail halfway because of a typo or a missing variable.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from loadtool.config import ApiSpec, ConfigError

ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z_]+)((?::[^}:]*)*)\s*\}\}")
PLACEHOLDERS = {"uuid", "timestamp_ms", "timestamp_s", "random_int"}


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _api_strings(api: ApiSpec) -> Iterator[str]:
    yield api.url
    yield from api.headers.values()
    yield from _strings(api.body)


def env_vars_used(apis: Iterable[ApiSpec]) -> set[str]:
    found: set[str] = set()
    for api in apis:
        for s in _api_strings(api):
            found.update(ENV_RE.findall(s))
    return found


def missing_env(apis: Iterable[ApiSpec], env: Mapping[str, str]) -> list[str]:
    return sorted(v for v in env_vars_used(apis) if v not in env)


def _check_one(api: ApiSpec, name: str, arg_text: str) -> None:
    args = arg_text.split(":")[1:] if arg_text else []
    where = f"api '{api.name}'"
    if name not in PLACEHOLDERS:
        raise ConfigError(f"{where}: unknown placeholder '{name}' (use {sorted(PLACEHOLDERS)})")
    if name in ("uuid", "timestamp_ms", "timestamp_s"):
        if args:
            raise ConfigError(f"{where}: {{{{{name}}}}} takes no arguments")
        return
    # random_int:MIN:MAX
    if len(args) != 2:
        raise ConfigError(f"{where}: random_int needs two integers, e.g. {{{{random_int:1:100}}}}")
    try:
        lo, hi = int(args[0]), int(args[1])
    except ValueError:
        raise ConfigError(f"{where}: random_int arguments must be integers") from None
    if lo > hi:
        raise ConfigError(f"{where}: random_int MIN ({lo}) is greater than MAX ({hi})")


_CANDIDATE_RE = re.compile(r"\{\{(.*?)\}\}")


def validate_placeholders(api: ApiSpec) -> None:
    # Find anything that looks like {{...}} loosely, then validate it strictly, so a
    # typo like {{uuid4}} is an error instead of being sent as literal text.
    for s in _api_strings(api):
        for cand in _CANDIDATE_RE.finditer(s):
            m = PLACEHOLDER_RE.fullmatch(cand.group(0))
            if not m:
                name = cand.group(1).split(":")[0].strip()
                raise ConfigError(f"api '{api.name}': unknown placeholder '{name}' "
                                  f"(use {sorted(PLACEHOLDERS)})")
            _check_one(api, m.group(1), m.group(2))
