"""Shared test builders."""
from pathlib import Path

from loadtool.config import ApiFile, ApiSpec


def make_api(name="a", **kw) -> ApiSpec:
    base = dict(name=name, method="GET", url=f"https://h.test/{name}")
    base.update(kw)
    return ApiSpec(**base)


def make_file(*apis: ApiSpec, pod_header=None, blocked_hosts=()) -> ApiFile:
    return ApiFile(path=Path("apis.yaml"), apis=tuple(apis), pod_header=pod_header,
                   blocked_hosts=tuple(blocked_hosts), source_text="")
