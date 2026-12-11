"""Guard rails: blocked hosts and the pre-run confirmation summary."""
from __future__ import annotations

import fnmatch
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from loadtool.config import ConfigError
from loadtool.plan import RunPlan

USER_CONFIG = Path.home() / ".config" / "loadtool" / "config.yaml"


def load_user_blocked_hosts(path: Path = USER_CONFIG) -> list[str]:
    path = Path(path)
    if not path.is_file():
        return []
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"could not parse {path}: {e}") from None
    hosts = data.get("blocked_hosts") or [] if isinstance(data, dict) else []
    if isinstance(hosts, str):
        hosts = [hosts]
    return [str(h) for h in hosts]


def _hosts(plan: RunPlan) -> list[str]:
    seen: list[str] = []
    for s in plan.scenarios:
        host = (urlsplit(s.api.url).hostname or s.api.url).lower()
        if host not in seen:
            seen.append(host)
    return seen


def blocked_targets(plan: RunPlan, patterns: Sequence[str]) -> list[str]:
    pats = [p.lower() for p in patterns]
    return sorted({h for h in _hosts(plan) if any(fnmatch.fnmatch(h, p) for p in pats)})


def confirmation_text(plan: RunPlan) -> str:
    lines = [f"Target: {', '.join(_hosts(plan))}"]
    total = 0
    for s in plan.scenarios:
        n = s.rate * plan.duration_s
        total += n
        lines.append(f"  {s.api.name:<20} {s.rate}/s × {plan.duration_s}s = {n:,} requests")
    lines.append(f"Total: {plan.total_rate}/s, {total:,} requests")
    lines.append(f"Connection: {plan.connection}")
    return "\n".join(lines)
