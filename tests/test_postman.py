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
