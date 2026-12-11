from helpers import make_api, make_file
from loadtool.plan import build_run_plan
from loadtool.safety import (blocked_targets, confirmation_text, load_user_blocked_hosts,
                             target_hosts)


def plan_hosts(hosts):
    apis = [make_api(f"a{i}", url=f"https://{h}/x") for i, h in enumerate(hosts)]
    return build_run_plan(make_file(*apis), [a.name for a in apis], 100, 10)


def test_blocked_targets():
    plan = plan_hosts(["api.prod.example.com", "dev.example.com"])
    assert blocked_targets(plan, ["*.prod.example.com"]) == ["api.prod.example.com"]
    assert blocked_targets(plan, []) == []


def test_blocked_targets_exact_and_case_insensitive():
    plan = plan_hosts(["API.Prod.example.com:8443"])
    assert blocked_targets(plan, ["api.prod.example.com"]) == ["api.prod.example.com"]


def test_user_blocked_hosts(tmp_path):
    assert load_user_blocked_hosts(tmp_path / "none.yaml") == []
    (tmp_path / "c.yaml").write_text("blocked_hosts: [prod.x]")
    assert load_user_blocked_hosts(tmp_path / "c.yaml") == ["prod.x"]
    (tmp_path / "empty.yaml").write_text("")
    assert load_user_blocked_hosts(tmp_path / "empty.yaml") == []


def test_confirmation_text():
    f = make_file(make_api("a", weight=3), make_api("b", weight=1))
    t = confirmation_text(build_run_plan(f, ["a", "b"], 1000, 120))
    assert "750/s × 120s = 90,000 requests" in t
    assert "250/s × 120s = 30,000 requests" in t
    assert "Total: 1000/s, 120,000 requests" in t
    assert "Connection: reuse" in t
    assert "h.test" in t


def test_env_var_host_is_resolved_for_blocking(monkeypatch):
    monkeypatch.setenv("BASE_URL", "https://api.prod.example.com")
    plan = build_run_plan(make_file(make_api("a", url="${BASE_URL}/v1/x")), ["a"], 10, 10)
    assert blocked_targets(plan, ["*.prod.example.com"]) == ["api.prod.example.com"]
    assert "Target: api.prod.example.com" in confirmation_text(plan)


def test_hosts_resolved_from_given_env_not_os_environ(monkeypatch):
    monkeypatch.setenv("BASEURL", "https://from-shell.test")
    plan = build_run_plan(make_file(make_api("a", url="${BASEURL}/x")), ["a"], 10, 10)
    env = {"BASEURL": "https://api.pidge.in"}
    assert target_hosts(plan, env) == ["api.pidge.in"]
    assert blocked_targets(plan, ["api.pidge.in"], env) == ["api.pidge.in"]
    assert "Target: api.pidge.in" in confirmation_text(plan, env)
