import pytest

from helpers import make_api, make_file
from loadtool.config import ConfigError
from loadtool.plan import build_run_plan

F1 = make_file(make_api("a"))
F3 = make_file(make_api("a"), make_api("b"), make_api("c"))
FW = make_file(make_api("a", weight=3), make_api("b", weight=1))
F5 = make_file(*(make_api(n) for n in "abcde"))
FM = make_file(make_api("a", connection="reuse"), make_api("b", connection="new"))


def test_equal_split_sums_exactly():
    p = build_run_plan(F3, ["a", "b", "c"], 1000, 120)
    assert [s.rate for s in p.scenarios] == [334, 333, 333]
    assert [s.key for s in p.scenarios] == ["api_0", "api_1", "api_2"]
    assert [s.api.name for s in p.scenarios] == ["a", "b", "c"]
    assert p.total_rate == 1000 and p.duration_s == 120


def test_selection_order_drives_keys():
    p = build_run_plan(F3, ["c", "a"], 10, 60)
    assert [(s.key, s.api.name, s.rate) for s in p.scenarios] == [("api_0", "c", 5), ("api_1", "a", 5)]
    assert p.by_key("api_1").api.name == "a"


def test_weighted_split():
    assert [s.rate for s in build_run_plan(FW, ["a", "b"], 1000, 60).scenarios] == [750, 250]


def test_single_api_vus():
    s = build_run_plan(F1, ["a"], 1000, 60).scenarios[0]
    assert (s.rate, s.pre_allocated_vus, s.max_vus) == (1000, 250, 2000)


def test_two_api_vus():
    s = build_run_plan(FW, ["a", "b"], 1000, 60).scenarios
    assert (s[0].pre_allocated_vus, s[0].max_vus) == (188, 1500)
    assert (s[1].pre_allocated_vus, s[1].max_vus) == (63, 500)


def test_small_rate_min_vus():
    s = build_run_plan(F1, ["a"], 20, 60).scenarios[0]
    assert (s.pre_allocated_vus, s.max_vus) == (50, 2000)


def test_vu_budget_respected():
    s = build_run_plan(F1, ["a"], 1000, 60, vu_budget=500).scenarios[0]
    assert s.max_vus == 500


def test_share_of_zero_is_error():
    with pytest.raises(ConfigError, match="0/s"):
        build_run_plan(F5, list("abcde"), 3, 60)


def test_mixed_connection_modes_error_unless_override():
    with pytest.raises(ConfigError, match="--connection"):
        build_run_plan(FM, ["a", "b"], 100, 60)
    assert build_run_plan(FM, ["a", "b"], 100, 60, connection_override="new").connection == "new"


def test_connection_from_apis():
    f = make_file(make_api("a", connection="new"))
    assert build_run_plan(f, ["a"], 10, 60).connection == "new"
    assert build_run_plan(F1, ["a"], 10, 60).connection == "reuse"


def test_bad_connection_override():
    with pytest.raises(ConfigError, match="connection"):
        build_run_plan(F1, ["a"], 10, 60, connection_override="maybe")


def test_pod_header_carried():
    f = make_file(make_api("a"), pod_header="x-pod-name")
    assert build_run_plan(f, ["a"], 10, 60).pod_header == "x-pod-name"


def test_warnings():
    p = build_run_plan(F1, ["a"], 1500, 1000)
    assert any("1000/s" in w for w in p.warnings) and any("15 minutes" in w for w in p.warnings)
    assert build_run_plan(F1, ["a"], 1000, 900).warnings == ()


@pytest.mark.parametrize("sel, rate", [([], 10), (["zzz"], 10), (["a"], 0), (["a", "a"], 10)])
def test_bad_selection(sel, rate):
    with pytest.raises(ConfigError):
        build_run_plan(F1, sel, rate, 60)
