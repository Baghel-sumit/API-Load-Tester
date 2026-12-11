import json

import pytest

from loadtool.config import validate_api_entry
from loadtool.curl import CurlError, parse_curl

CHROME = r"""curl 'https://store.dev.pidge.in/v1.0/rider/orders/active-task?page=1&api_key=K123' \
  -H 'accept: application/json' \
  -H 'authorization: eyJhbGciOi.payload.sig' \
  -H 'cookie: sid=abc; other=1' \
  -H $'sec-ch-ua: "Chromium";v="131", "Not_A Brand";v="24"' \
  -H 'user-agent: Mozilla/5.0' \
  --compressed"""


def test_chrome_copy_as_curl():
    r = parse_curl(CHROME, base_url="https://store.dev.pidge.in")
    assert r.api["name"] == "rider_orders_active_task"
    assert r.api["method"] == "GET"
    assert r.api["url"] == "/v1.0/rider/orders/active-task?page=1&api_key=${AUTH_TOKEN_3}"   # headers first, then query
    h = r.api["headers"]
    assert h["authorization"] == "${AUTH_TOKEN}" and h["cookie"] == "${AUTH_TOKEN_2}"
    assert h["sec-ch-ua"] == '"Chromium";v="131", "Not_A Brand";v="24"'
    assert set(r.variables.values()) == {"eyJhbGciOi.payload.sig", "sid=abc; other=1", "K123"}
    dumped = json.dumps(r.api)
    assert "eyJhbG" not in dumped and "sid=abc" not in dumped and "K123" not in dumped
    assert "--compressed ignored" in r.warnings


def test_post_json_and_method_default():
    r = parse_curl("curl https://h.test/v1/orders -H 'Content-Type: application/json' --data-raw '{\"qty\": 2, \"note\": \"é\"}'")
    assert r.api["method"] == "POST" and r.api["body"] == {"qty": 2, "note": "é"}
    assert r.api["url"] == "https://h.test/v1/orders" and r.api["name"] == "orders"


def test_json_flag_and_explicit_method():
    r = parse_curl("curl -X PUT --json '{\"a\": 1}' https://h.test/x/9/y")
    assert r.api["method"] == "PUT" and r.api["body"] == {"a": 1}
    assert r.api["headers"]["Content-Type"] == "application/json" and r.api["name"] == "x_y"


def test_get_flag_moves_data_to_query():
    r = parse_curl("curl -G https://h.test/s?q=1 -d page=2 -d size=10")
    assert r.api["method"] == "GET" and r.api["url"] == "https://h.test/s?q=1&page=2&size=10" and "body" not in r.api


def test_head_and_cookie_flag_and_user():
    r = parse_curl("curl -I -b 'sid=1' -u bob:pw https://h.test/")
    assert r.api["method"] == "HEAD" and r.api["headers"]["Cookie"] == "${AUTH_TOKEN}"
    assert "basic auth (-u) not imported" in r.warnings and r.api["name"] == "request"


@pytest.mark.parametrize("cmd,msg", [
    ("", "starts with curl"), ("wget https://h.test", "starts with curl"),
    ("curl 'https://h.test", "could not parse"), ("curl -H 'a: b'", "no URL"),
    ("curl https://a.test https://b.test", "more than one URL"),
    ("curl -F f=@x.png https://h.test", "form"), ("curl -d @body.json https://h.test", "file"),
    ("curl -d a=1 https://h.test", "not JSON"), ("curl --data-urlencode a=1 https://h.test", "isn't supported")])
def test_rejects(cmd, msg):
    with pytest.raises(CurlError, match=msg):
        parse_curl(cmd)


def test_ignored_and_unknown_options():
    r = parse_curl("curl -sSL -k --http2 -m 5 --connect-timeout 3 -o out.txt --foo https://h.test/a")
    assert r.api["url"] == "https://h.test/a"
    assert "unknown option --foo ignored" in r.warnings and "-m ignored" in r.warnings


def test_variable_names_dont_collide():
    r = parse_curl("curl -H 'Authorization: NEW' https://h.test/a",
                   known_values={"AUTH_TOKEN": "OLD"}, taken_vars={"AUTH_TOKEN", "AUTH_TOKEN_2"})
    assert r.api["headers"]["Authorization"] == "${AUTH_TOKEN_3}" and r.variables == {"AUTH_TOKEN_3": "NEW"}
    same = parse_curl("curl -H 'Authorization: OLD' https://h.test/a",
                      known_values={"AUTH_TOKEN": "OLD"}, taken_vars={"AUTH_TOKEN"})
    assert same.api["headers"]["Authorization"] == "${AUTH_TOKEN}"


def test_name_dedupes_against_collection():
    r = parse_curl("curl https://h.test/v1/orders", existing_names={"orders", "orders_2"})
    assert r.api["name"] == "orders_3"


def test_imported_api_validates(tmp_path):
    r = parse_curl(CHROME, base_url="https://store.dev.pidge.in")
    validate_api_entry(r.api, {"base_url": "https://store.dev.pidge.in"}, tmp_path)


def test_dollar_quote_inside_single_quotes_is_literal():
    r = parse_curl("curl -H 'X-Api-Key: ab$cd$' -H 'a: b$' https://h.test/a")
    assert list(r.variables.values()) == ["ab$cd$"]
    assert r.api["headers"]["a"] == "b$"


def test_dollar_in_double_quotes_and_ansi_still_decoded():
    r = parse_curl('curl -H "a: x$y" -H $\'b: l1\\x41\\u00e9\\\'q\' https://h.test/a')
    assert r.api["headers"] == {"a": "x$y", "b": "l1Aé'q"}


def test_invalid_url_and_non_string():
    with pytest.raises(CurlError, match="not valid"):
        parse_curl("curl 'http://[abc/x'")
    with pytest.raises(CurlError):
        parse_curl(None)


def test_url_userinfo_is_stripped():
    r = parse_curl("curl https://bob:hunter2@h.test/x")
    assert r.api["url"] == "https://h.test/x"
    assert "basic auth (-u) not imported" in r.warnings
    assert "hunter2" not in json.dumps(r.api) + json.dumps(r.warnings)


def test_attached_form_rejected_and_warnings_never_echo_values():
    with pytest.raises(CurlError, match="form"):
        parse_curl("curl -Ffile=@x.png https://h.test")
    r = parse_curl("curl -Zsecretval --opt=secretval2 -H 'Authorization: s3cr3t' https://h.test/a")
    assert "unknown option -Z ignored" in r.warnings and "unknown option --opt ignored" in r.warnings
    assert "secret" not in json.dumps(r.warnings) and "s3cr3t" not in json.dumps(r.warnings)


def test_head_in_flag_group():
    assert parse_curl("curl -sI https://h.test/").api["method"] == "HEAD"
    assert parse_curl("curl -LI https://h.test/").api["method"] == "HEAD"
