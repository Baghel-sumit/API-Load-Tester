"""Guard rails: blocked hosts and the pre-run confirmation summary."""
from __future__ import annotations

import fnmatch
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from loadtool.config import ConfigError
from loadtool.plan import RunPlan
from loadtool.templates import ENV_RE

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


def target_hosts(plan: RunPlan, env: Mapping[str, str] | None = None) -> list[str]:
    """Target hostnames, with ${VAR} resolved from env (default os.environ; never written anywhere)."""
    env = os.environ if env is None else env
    seen: list[str] = []
    for s in plan.scenarios:
        url = ENV_RE.sub(lambda m: env.get(m.group(1), m.group(0)), s.api.url)
        host = (urlsplit(url).hostname or url).lower()
        if host not in seen:
            seen.append(host)
    return seen


def blocked_targets(plan: RunPlan, patterns: Sequence[str],
                    env: Mapping[str, str] | None = None) -> list[str]:
    pats = [p.lower() for p in patterns]
    return sorted({h for h in target_hosts(plan, env) if any(fnmatch.fnmatch(h, p) for p in pats)})


def confirmation_text(plan: RunPlan, env: Mapping[str, str] | None = None) -> str:
    lines = [f"Target: {', '.join(target_hosts(plan, env))}"]
    total = 0
    for s in plan.scenarios:
        n = s.rate * plan.duration_s
        total += n
        lines.append(f"  {s.api.name:<20} {s.rate}/s × {plan.duration_s}s = {n:,} requests")
    lines.append(f"Total: {plan.total_rate}/s, {total:,} requests")
    lines.append(f"Connection: {plan.connection}")
    return "\n".join(lines)
