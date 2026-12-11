"""Turn an API file + user choices into a concrete k6 run plan."""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from loadtool.config import CONNECTION_MODES, ApiFile, ApiSpec, ConfigError

SINGLE_MACHINE_CEILING = 1000
LONG_RUN_SECONDS = 900
MIN_PREALLOCATED_VUS = 50


@dataclass(frozen=True)
class ScenarioPlan:
    key: str
    api: ApiSpec
    rate: int
    pre_allocated_vus: int
    max_vus: int


@dataclass(frozen=True)
class RunPlan:
    scenarios: tuple[ScenarioPlan, ...]
    total_rate: int
    duration_s: int
    connection: str
    pod_header: str | None
    warnings: tuple[str, ...]

    def by_key(self, key: str) -> ScenarioPlan:
        for s in self.scenarios:
            if s.key == key:
                return s
        raise KeyError(key)


def _split(total: int, weights: Sequence[float]) -> list[int]:
    """Largest-remainder split; ties go to the earlier item."""
    wsum = sum(weights)
    exact = [total * w / wsum for w in weights]
    shares = [math.floor(x) for x in exact]
    leftover = total - sum(shares)
    order = sorted(range(len(exact)), key=lambda i: (-(exact[i] - shares[i]), i))
    for i in order[:leftover]:
        shares[i] += 1
    return shares


def build_run_plan(api_file: ApiFile, selected: Sequence[str], total_rate: int,
                   duration_s: int, connection_override: str | None = None,
                   vu_budget: int = 2000) -> RunPlan:
    if not selected:
        raise ConfigError("no APIs selected")
    if len(set(selected)) != len(selected):
        raise ConfigError("an API was selected more than once")
    if total_rate < 1:
        raise ConfigError("rate must be at least 1 request/second")
    if duration_s < 1:
        raise ConfigError("duration must be at least 1 second")
    apis = [api_file.get(name) for name in selected]

    if connection_override is not None:
        if connection_override not in CONNECTION_MODES:
            raise ConfigError(f"--connection must be 'reuse' or 'new', got '{connection_override}'")
        connection = connection_override
    else:
        modes = {a.connection for a in apis}
        if len(modes) > 1:
            detail = ", ".join(f"{a.name}={a.connection}" for a in apis)
            raise ConfigError(
                f"selected APIs use different connection modes ({detail}); k6 applies connection "
                "mode to the whole run; use --connection or make them match")
        connection = modes.pop()

    rates = _split(total_rate, [a.weight for a in apis])
    zero = [a.name for a, r in zip(apis, rates) if r == 0]
    if zero:
        raise ConfigError(
            f"total rate {total_rate}/s is too low to split: {', '.join(zero)} would get 0/s; "
            "raise --rate or select fewer APIs")

    scenarios = []
    for i, (api, rate) in enumerate(zip(apis, rates)):
        pre = max(MIN_PREALLOCATED_VUS, math.ceil(rate / 4))
        max_vus = max(pre, math.floor(vu_budget * rate / total_rate))
        scenarios.append(ScenarioPlan(key=f"api_{i}", api=api, rate=rate,
                                      pre_allocated_vus=pre, max_vus=max_vus))

    warnings = []
    if total_rate > SINGLE_MACHINE_CEILING:
        warnings.append(f"Total rate {total_rate}/s is above the ~1000/s single-machine ceiling; "
                        "check 'dropped' in the report.")
    if duration_s > LONG_RUN_SECONDS:
        warnings.append("Runs over 15 minutes produce large raw result files.")

    return RunPlan(scenarios=tuple(scenarios), total_rate=total_rate, duration_s=duration_s,
                   connection=connection, pod_header=api_file.pod_header,
                   warnings=tuple(warnings))
