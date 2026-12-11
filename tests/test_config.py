import json
import textwrap

import pytest

from loadtool.config import (ConfigError, Thresholds, load_api_file, load_collection,
                             parse_duration, validate_api_entry)


def write(tmp_path, text, name="apis.yaml"):
    p = tmp_path / name
    p.write_text(textwrap.dedent(text))
    return p


def test_parse_duration():
    assert parse_duration("90s") == 90
    assert parse_duration("2m") == 120
    assert parse_duration("1h") == 3600
    assert parse_duration("45") == 45
    for bad in ["", "0s", "-1m", "2x", "m"]:
        with pytest.raises(ConfigError):
            parse_duration(bad)


def test_relative_url_joined_and_headers_merged(tmp_path):
    p = write(tmp_path, """
        defaults:
          base_url: https://h.test/
          headers: {Content-Type: application/json, X-A: "1"}
        apis:
          - name: x
            method: post
            url: /v1/x
            headers: {X-A: "2"}
    """)
    api = load_api_file(p).get("x")
    assert api.url == "https://h.test/v1/x"
    assert api.headers == {"Content-Type": "application/json", "X-A": "2"}
    assert api.method == "POST" and api.timeout_s == 30.0 and api.weight == 1.0
    assert api.connection == "reuse"
    assert api.body is None


def test_absolute_url_kept(tmp_path):
    p = write(tmp_path, """
        defaults: {base_url: https://h.test}
        apis: [{name: x, method: GET, url: "https://other.test/y"}]
    """)
    assert load_api_file(p).get("x").url == "https://other.test/y"


def test_inline_body(tmp_path):
    p = write(tmp_path, """
        apis:
          - name: x
            method: POST
            url: https://h/x
            body: {a: [1, {b: c}]}
    """)
    assert load_api_file(p).get("x").body == {"a": [1, {"b": "c"}]}


def test_body_file_relative_to_api_file(tmp_path):
    (tmp_path / "payloads").mkdir()
    (tmp_path / "payloads" / "b.json").write_text('{"k": 1}')
    p = write(tmp_path, """
        apis: [{name: x, method: POST, url: https://h/x, body_file: payloads/b.json}]
    """)
    assert load_api_file(p).get("x").body == {"k": 1}


def test_threshold_override_per_field(tmp_path):
    p = write(tmp_path, """
        defaults:
          thresholds: {p95_ms: 500, error_rate: 0.01}
        apis:
          - {name: x, method: GET, url: https://h/x, thresholds: {p95_ms: 200}}
          - {name: y, method: GET, url: https://h/y}
    """)
    f = load_api_file(p)
    assert f.get("x").thresholds == Thresholds(p95_ms=200, error_rate=0.01)
    assert f.get("y").thresholds == Thresholds(p95_ms=500, error_rate=0.01)
    assert f.get("y").thresholds.is_set()


def test_no_thresholds_not_set(tmp_path):
    p = write(tmp_path, "apis: [{name: x, method: GET, url: https://h/x}]")
    assert not load_api_file(p).get("x").thresholds.is_set()


def test_json_file_accepted(tmp_path):
    data = {"defaults": {"base_url": "https://h.test"},
            "apis": [{"name": "x", "method": "GET", "url": "/a"}]}
    p = tmp_path / "apis.json"
    p.write_text(json.dumps(data))
    f = load_api_file(p)
    assert f.get("x").url == "https://h.test/a"
    assert f.source_text == p.read_text()


def test_pod_header_blocked_hosts_timeout_expect_status(tmp_path):
    p = write(tmp_path, """
        defaults:
          pod_header: x-pod-name
          blocked_hosts: ["*.prod.example.com"]
        apis:
          - {name: x, method: GET, url: https://h/x, timeout: 5s, expect_status: [200, 201],
             weight: 2, connection: new}
    """)
    f = load_api_file(p)
    assert f.pod_header == "x-pod-name" and f.blocked_hosts == ("*.prod.example.com",)
    api = f.get("x")
    assert api.timeout_s == 5.0 and api.expect_status == (200, 201)
    assert api.weight == 2.0 and api.connection == "new"


def test_source_text_keeps_env_placeholders(tmp_path):
    p = write(tmp_path, """
        apis: [{name: x, method: GET, url: https://h/x, headers: {Authorization: "Bearer ${TOKEN}"}}]
    """)
    assert "${TOKEN}" in load_api_file(p).source_text


def test_get_unknown_api(tmp_path):
    p = write(tmp_path, "apis: [{name: x, method: GET, url: https://h/x}]")
    with pytest.raises(ConfigError, match="zzz"):
        load_api_file(p).get("zzz")


@pytest.mark.parametrize("bad_yaml, fragment", [
    ("apis: [{method: GET, url: https://h/x}]", "name"),
    ("apis: [{name: a, method: GET, url: https://h/x}, {name: a, method: GET, url: https://h/y}]", "duplicate"),
    ("apis: [{name: a, method: FETCH, url: https://h/x}]", "method"),
    ("apis: [{name: a, method: GET, url: /x}]", "base_url"),
    ("apis: [{name: a, method: POST, url: https://h/x, body: {}, body_file: b.json}]", "body_file"),
    ("apis: [{name: a, method: POST, url: https://h/x, body_file: missing.json}]", "missing.json"),
    ("apis: [{name: a, method: GET, url: https://h/x, weight: 0}]", "weight"),
    ("apis: [{name: a, method: GET, url: https://h/x, connection: sometimes}]", "connection"),
    ("apis: []", "no apis"),
    ("apis: [{name: a", "parse"),
])
def test_invalid_files(tmp_path, bad_yaml, fragment):
    with pytest.raises(ConfigError, match=f"(?i){fragment}"):
        load_api_file(write(tmp_path, bad_yaml))


def test_error_names_the_api(tmp_path):
    p = write(tmp_path, "apis: [{name: create_order, method: FETCH, url: https://h/x}]")
    with pytest.raises(ConfigError, match="api 'create_order'"):
        load_api_file(p)


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="nope.yaml"):
        load_api_file(tmp_path / "nope.yaml")


def test_collection_allows_empty_apis(tmp_path):
    p = tmp_path / "c.yaml"; p.write_text("defaults: {}\napis: []\n")
    c = load_collection(p)
    assert c.file_error is None and c.apis == () and c.api_file().apis == ()


def test_collection_keeps_good_apis_when_one_is_bad(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("apis:\n- {name: ok, method: GET, url: 'https://h.test/a'}\n"
                 "- {name: bad, method: FETCH, url: 'https://h.test/b'}\n"
                 "- {name: ph, method: GET, url: 'https://h.test/{{nope}}'}\n")
    c = load_collection(p)
    assert c.apis[0].name == "ok" and c.apis[1] is None and c.apis[2] is None
    assert "invalid method" in c.api_errors[1]
    assert "unknown placeholder 'nope'" in c.api_errors[2]
    assert [a.name for a in c.api_file().apis] == ["ok"]


def test_collection_duplicate_name_flags_second(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("apis:\n- {name: a, method: GET, url: 'https://h.test/1'}\n"
                 "- {name: a, method: GET, url: 'https://h.test/2'}\n")
    c = load_collection(p)
    assert c.api_errors[0] is None and c.api_errors[1] == "duplicate api name 'a'"


def test_collection_file_errors(tmp_path):
    p = tmp_path / "c.yaml"; p.write_text("apis: [\n")
    assert "could not parse" in load_collection(p).file_error
    p.write_text("defaults: [1]\napis: []\n")
    assert load_collection(p).file_error == "defaults must be a mapping"


def test_collection_non_mapping_entry_kept_as_empty_raw(tmp_path):
    p = tmp_path / "c.yaml"; p.write_text("apis:\n- 5\n")
    c = load_collection(p)
    assert c.raw_apis == ({},) and c.apis == (None,) and "must be a mapping" in c.api_errors[0]


def test_strict_loader_unchanged_on_empty(tmp_path):
    p = tmp_path / "c.yaml"; p.write_text("apis: []\n")
    with pytest.raises(ConfigError, match="no apis defined"):
        load_api_file(p)


def test_validate_api_entry_checks_other_names(tmp_path):
    raw = {"name": "a", "method": "GET", "url": "https://h.test/x"}
    with pytest.raises(ConfigError, match="duplicate api name 'a'"):
        validate_api_entry(raw, {}, tmp_path, other_names={"a"})


def test_strict_loader_empty_apis_reported_before_bad_defaults_headers(tmp_path):
    p = tmp_path / "c.yaml"; p.write_text("defaults: {headers: [1]}\napis: []\n")
    with pytest.raises(ConfigError, match="no apis defined"):
        load_api_file(p)
