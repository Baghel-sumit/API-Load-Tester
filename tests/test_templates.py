import pytest

from loadtool.config import ApiSpec, ConfigError
from loadtool.templates import env_vars_used, missing_env, validate_placeholders


def make_api(**kw):
    base = dict(name="a", method="POST", url="https://h/x")
    base.update(kw)
    return ApiSpec(**base)


API = make_api(url="https://h/${TENANT}/x", headers={"Authorization": "Bearer ${TOKEN}"},
               body={"a": [{"b": "${NESTED}"}], "n": 5})


def test_env_vars_found_everywhere():
    assert env_vars_used([API]) == {"TENANT", "TOKEN", "NESTED"}


def test_env_vars_across_apis():
    other = make_api(name="b", headers={"X": "${OTHER}"})
    assert env_vars_used([API, other]) == {"TENANT", "TOKEN", "NESTED", "OTHER"}


def test_missing_env_sorted():
    assert missing_env([API], {"TOKEN": "x"}) == ["NESTED", "TENANT"]
    assert missing_env([API], {"TOKEN": "x", "NESTED": "y", "TENANT": "z"}) == []


@pytest.mark.parametrize("s", ["{{uuid}}", "{{ timestamp_ms }}", "{{random_int:1:100}}",
                               "id-{{uuid}}", "{{random_int:-5:5}}", "plain"])
def test_valid_placeholders(s):
    validate_placeholders(make_api(body={"v": s}))
    validate_placeholders(make_api(url=f"https://h/{s}"))


@pytest.mark.parametrize("s, fragment", [
    ("{{nope}}", "unknown placeholder 'nope'"),
    ("{{random_int:5:1}}", "random_int"),
    ("{{random_int:a:b}}", "random_int"),
    ("{{random_int:1}}", "random_int"),
    ("{{uuid:3}}", "uuid"),
])
def test_invalid_placeholders(s, fragment):
    with pytest.raises(ConfigError, match=fragment):
        validate_placeholders(make_api(headers={"X": s}))


def test_invalid_placeholder_in_nested_body_names_api():
    with pytest.raises(ConfigError, match="api 'a'"):
        validate_placeholders(make_api(body={"x": [{"y": "{{bogus}}"}]}))


@pytest.mark.parametrize("s", ["{{uuid4}}", "{{UUID}}", "{{timestampMs}}", "{{random-int:1:5}}",
                               "x-{{ uuid 4 }}"])
def test_mistyped_placeholders_rejected(s):
    with pytest.raises(ConfigError, match="unknown placeholder"):
        validate_placeholders(make_api(body={"v": s}))


def test_timestamp_s_is_valid():
    validate_placeholders(make_api(url="https://h.test/x?t={{timestamp_s}}"))


def test_timestamp_s_takes_no_args():
    with pytest.raises(ConfigError, match="takes no arguments"):
        validate_placeholders(make_api(url="https://h.test/x?t={{timestamp_s:1}}"))
