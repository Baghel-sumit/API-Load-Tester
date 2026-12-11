"""Shared test builders."""
import time
from pathlib import Path

from fastapi.testclient import TestClient

from loadtool.config import ApiFile, ApiSpec


def make_api(name="a", **kw) -> ApiSpec:
    base = dict(name=name, method="GET", url=f"https://h.test/{name}")
    base.update(kw)
    return ApiSpec(**base)


def make_file(*apis: ApiSpec, pod_header=None, blocked_hosts=()) -> ApiFile:
    return ApiFile(path=Path("apis.yaml"), apis=tuple(apis), pod_header=pod_header,
                   blocked_hosts=tuple(blocked_hosts), source_text="")


def authed_client(app, key="K", port=8089):
    """TestClient carrying the UI key cookie and header. Use it as a context
    manager (``with authed_client(app) as c``) to run the app's lifespan."""
    c = TestClient(app, base_url=f"http://127.0.0.1:{port}")
    c.get(f"/?key={key}")
    c.headers["X-Loadtool-Key"] = key
    return c


def wait_state(c, state, timeout=10):
    """Poll /api/runs/current until it reports ``state``."""
    end = time.time() + timeout
    s = None
    while time.time() < end:
        s = c.get("/api/runs/current").json()
        if s["state"] == state:
            return s
        time.sleep(0.05)
    raise AssertionError(s)
