import json
from pathlib import Path

import pytest

from loadtool.config import ConfigError, load_collection
from loadtool.postman import build_preview, render_yaml, var_name

FIX = Path(__file__).parent / "fixtures" / "postman"


def load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def test_preview_maps_requests():
    p = build_preview(load("rider.postman_collection.json"), load("dev.postman_environment.json"))
    by = {i.name: i for i in p.items}
    assert p.base_url == "${BASEURL}" and p.suggested_file == "rider-apis.yaml"
    a = by["rider_active_task"]
    assert a.api == {"name": "rider_active_task", "method": "GET", "url": "/v1.0/rider/orders/active-task",
                     "headers": {"Authorization": "Bearer ${TOKEN}"}}
    assert by["rider_assigned_v2"].api["url"] == "/v1.0/rider/orders/assigned-v2?getPricing=true"
    c = by["vendor_create_order"].api
    assert c["body"] == {"ref": "{{uuid}}", "ts": "{{timestamp_s}}", "n": "{{random_int:0:1000}}"}
    assert c["headers"]["Authorization"] == "Bearer ${AUTH_TOKEN}"
    assert p.variables["AUTH_TOKEN"] == "abc.def.ghi" and p.variables["TOKEN"] == "env-token"
    assert "OLD" not in p.variables
    assert by["vendor_upload_pod"].skipped and "formdata body not supported" in by["vendor_upload_pod"].warnings
    assert by["preflight"].skipped and by["no_url"].skipped
    assert by["request"].api["url"] == "/ping"          # emoji-only name, string url
    assert p.script_count == 1


def test_preview_json_has_no_secret_values():
    p = build_preview(load("rider.postman_collection.json"), load("dev.postman_environment.json"))
    dumped = json.dumps(p.to_json())
    assert "abc.def.ghi" not in dumped and "env-token" not in dumped and "AUTH_TOKEN" in dumped


def test_render_yaml_loads_cleanly_and_has_no_secrets(tmp_path):
    p = build_preview(load("rider.postman_collection.json"), load("dev.postman_environment.json"))
    text = render_yaml(p, [i.id for i in p.items])
    assert "abc.def.ghi" not in text and "env-token" not in text and "store.dev.pidge.in" not in text
    f = tmp_path / "x.yaml"
    f.write_text(text)
    c = load_collection(f)
    assert c.file_error is None and all(e is None for e in c.api_errors)
    assert [a.name for a in c.apis] == ["rider_active_task", "rider_assigned_v2", "vendor_create_order", "request"]


def test_rejects_v1():
    with pytest.raises(ConfigError, match="v2.1"):
        build_preview({"info": {"schema": "https://schema.getpostman.com/json/collection/v1.0.0/collection.json"}})


@pytest.mark.parametrize("raw,expected", [("baseUrl", "BASEURL"), ("auth-token", "AUTH_TOKEN"), ("1x", "_1X")])
def test_var_name(raw, expected):
    assert var_name(raw) == expected


# ---- inline-collection tests -------------------------------------------------

V21 = "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"


def col(items, **extra):
    return {"info": {"name": "T", "schema": V21}, "item": items, **extra}


def r(name, url="https://x.io/p", method="GET", **req):
    return {"name": name, "request": {"method": method, "url": url, **req}}


def bearer(tok):
    return {"type": "bearer", "bearer": [{"key": "token", "value": tok}]}


def by_name(p):
    return {i.name: i for i in p.items}


def loads_clean(p, tmp_path):
    f = tmp_path / "c.yaml"
    f.write_text(render_yaml(p, [i.id for i in p.items]))
    c = load_collection(f)
    assert c.file_error is None and all(e is None for e in c.api_errors)
    return c


def test_dedupe_is_collision_safe(tmp_path):
    p = build_preview(col([r("a"), r("a"), r("a 2")]))
    names = [i.name for i in p.items]
    assert len(set(names)) == 3 and names[:2] == ["a", "a_2"]
    loads_clean(p, tmp_path)


def test_script_count_counts_events():
    ev = [{"listen": "prerequest", "script": {"exec": ["a()"]}},
          {"listen": "test", "script": {"exec": ["b()"]}},
          {"listen": "test", "script": {"exec": [""]}}]
    item = r("x")
    item["event"] = ev
    assert build_preview(col([item])).script_count == 2


def test_literal_query_secret_hidden(tmp_path):
    p = build_preview(col([r("q", "https://x.io/q?api_key=SECRET123&page=2")]))
    text = render_yaml(p, [0])
    assert "SECRET123" not in text and "SECRET123" not in json.dumps(p.to_json())
    assert p.items[0].api["url"] == "https://x.io/q?api_key=${AUTH_TOKEN}&page=2"
    assert p.variables["AUTH_TOKEN"] == "SECRET123"
    assert "page=2" in text


def test_apikey_header_and_query():
    hdr = {"type": "apikey", "apikey": [{"key": "key", "value": "X-Key"}, {"key": "value", "value": "k1"}]}
    qry = {"type": "apikey", "apikey": [{"key": "key", "value": "k"}, {"key": "value", "value": "k2"},
                                        {"key": "in", "value": "query"}]}
    p = build_preview(col([r("h", auth=hdr), r("q", "https://x.io/p?z=1", auth=qry)]))
    by = by_name(p)
    assert by["h"].api["headers"] == {"X-Key": "${AUTH_TOKEN}"}
    assert by["q"].api["url"] == "https://x.io/p?z=1&k=${AUTH_TOKEN_2}"
    assert p.variables == {"AUTH_TOKEN": "k1", "AUTH_TOKEN_2": "k2"}


def test_folder_auth_inheritance_and_noauth():
    items = [{"name": "F", "auth": bearer("{{ft}}"), "item": [
        r("in"), r("off", auth={"type": "noauth"}), r("own", auth=bearer("{{rt}}"))]}]
    by = by_name(build_preview(col(items, auth=bearer("{{ct}}"))))
    assert by["f_in"].api["headers"] == {"Authorization": "Bearer ${FT}"}
    assert "headers" not in by["f_off"].api
    assert by["f_own"].api["headers"] == {"Authorization": "Bearer ${RT}"}


def test_secret_variable_naming_and_reuse():
    p = build_preview(col([r("a", auth=bearer("one")), r("b", auth=bearer("two")),
                           r("c", auth=bearer("one"))]))
    by = by_name(p)
    assert by["a"].api["headers"]["Authorization"] == "Bearer ${AUTH_TOKEN}"
    assert by["b"].api["headers"]["Authorization"] == "Bearer ${AUTH_TOKEN_2}"
    assert by["c"].api["headers"]["Authorization"] == "Bearer ${AUTH_TOKEN}"
    assert p.variables == {"AUTH_TOKEN": "one", "AUTH_TOKEN_2": "two"}


def test_secret_named_header_literal_value():
    p = build_preview(col([r("a", header=[{"key": "X-Api-Key", "value": "s3cret"},
                                          {"key": "X-Off", "value": "v", "disabled": True},
                                          {"key": "Accept", "value": "*/*"}])]))
    h = p.items[0].api["headers"]
    assert h == {"X-Api-Key": "${AUTH_TOKEN}", "Accept": "*/*"}
    assert p.variables["AUTH_TOKEN"] == "s3cret"


def test_unknown_dynamic_and_no_scheme_warnings():
    p = build_preview(col([r("a", "x.io/{{$randomEmail}}")]))
    i = p.items[0]
    assert "url: {{$randomEmail}} replaced with {{uuid}}" in i.warnings
    assert any("https://" in w for w in i.warnings) and i.url == "https://x.io/{{uuid}}"


def test_base_url_not_factored_without_shared_prefix():
    p = build_preview(col([r("a", "{{one}}/x"), r("b", "{{two}}/y")]))
    assert p.base_url is None and p.items[0].url == "${ONE}/x"


def test_v200_schema_accepted():
    c = col([r("a")])
    c["info"]["schema"] = "https://schema.getpostman.com/json/collection/v2.0.0/collection.json"
    assert build_preview(c).items[0].name == "a"


def test_taken_names_are_not_reused_for_secrets():
    p = build_preview(load("rider.postman_collection.json"), load("dev.postman_environment.json"),
                      taken={"AUTH_TOKEN"})
    by = {i.name: i for i in p.items}
    assert by["vendor_create_order"].api["headers"]["Authorization"] == "Bearer ${AUTH_TOKEN_2}"
    assert p.variables["AUTH_TOKEN_2"] == "abc.def.ghi" and "AUTH_TOKEN" not in p.variables
