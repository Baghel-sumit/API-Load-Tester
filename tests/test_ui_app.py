import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from loadtool.ui.app import create_app
from loadtool.ui.variables import Variables

FIX = Path(__file__).parent / "fixtures" / "postman"


def load_fixture(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / "c", tmp_path / "r", "k6", "K", 8089, {"TOKEN": "shell"})
    with TestClient(app, base_url="http://127.0.0.1:8089") as c:
        yield c


def api(client):
    client.get("/?key=K")
    client.headers["X-Loadtool-Key"] = "K"
    return client


def new_collection(c, name="v", api_entry=None):
    f = c.post("/api/collections", json={"name": name}).json()["file"]
    v = c.get(f"/api/collections/{f}").json()["version"]
    if api_entry is not None:
        v = c.post(f"/api/collections/{f}/apis", json={"version": v, "api": api_entry}).json()["version"]
    return f, v


# ---- brief tests -------------------------------------------------------------

def test_index_requires_key(client):
    assert client.get("/").status_code == 403
    r = client.get("/?key=K", follow_redirects=False)
    assert r.status_code == 303 and "lt_key_8089=K" in r.headers["set-cookie"] and "samesite=strict" in r.headers["set-cookie"].lower()
    assert 'content="K"' in client.get("/").text


def test_api_needs_cookie_and_header(client):
    client.get("/?key=K")
    assert client.get("/api/collections").status_code == 403
    assert client.get("/api/collections", headers={"X-Loadtool-Key": "K"}).status_code == 200


def test_bad_host_and_cross_origin_rejected(client):
    h = {"X-Loadtool-Key": "K"}; client.get("/?key=K")
    assert client.get("/api/collections", headers={**h, "Host": "evil.test"}).status_code == 400
    assert client.post("/api/collections", json={"name": "x"},
                       headers={**h, "Origin": "http://evil.test"}).status_code == 403


def test_collection_crud_and_conflict(client):
    c = api(client)
    f = c.post("/api/collections", json={"name": "rider"}).json()["file"]
    v = c.get(f"/api/collections/{f}").json()["version"]
    v2 = c.post(f"/api/collections/{f}/apis", json={"version": v, "api": {"name": "a", "method": "GET", "url": "https://h.test/a"}}).json()["version"]
    assert c.put(f"/api/collections/{f}/apis/0", json={"version": v, "api": {"name": "a", "method": "GET", "url": "https://h.test/b"}}).status_code == 409
    r = c.put(f"/api/collections/{f}/apis/0", json={"version": v2, "api": {"name": "a", "method": "FETCH", "url": "https://h.test/b"}})
    assert r.status_code == 422 and "invalid method" in r.json()["error"]


def test_variables_priority_and_masking(client):
    c = api(client)
    f = c.post("/api/collections", json={"name": "v"}).json()["file"]
    v = c.get(f"/api/collections/{f}").json()["version"]
    c.post(f"/api/collections/{f}/apis", json={"version": v, "api": {
        "name": "a", "method": "GET", "url": "https://h.test/a", "headers": {"A": "${TOKEN}", "B": "${OTHER}"}}})
    vs = c.post("/api/variables/needed", json={"file": f, "apis": ["a"]}).json()["variables"]
    assert vs == [{"name": "OTHER", "set": False, "source": None, "apis": ["a"]},
                  {"name": "TOKEN", "set": True, "source": "shell", "apis": ["a"]}]
    c.post("/api/variables/postman-env", json={"file": f, "env": {"values": [{"key": "token", "value": "pm", "enabled": True}]}})
    assert c.post("/api/variables/reveal", json={"name": "TOKEN"}).json() == {"value": "pm"}
    # typed value differs from the literal source label "typed" so the masking check means something
    c.put("/api/variables", json={"values": {"TOKEN": "typed-val"}})
    c.post("/api/variables/postman-env", json={"file": f, "env": {"values": [{"key": "token", "value": "pm2", "enabled": True}]}})
    assert c.post("/api/variables/reveal", json={"name": "TOKEN"}).json() == {"value": "typed-val"}
    assert "typed-val" not in c.post("/api/variables/needed", json={"file": f, "apis": ["a"]}).text


def test_import_creates_file_without_secrets(client, tmp_path):
    c = api(client)
    coll, env = load_fixture("rider.postman_collection.json"), load_fixture("dev.postman_environment.json")
    prev = c.post("/api/import/preview", json={"collection": coll, "env": env}).json()
    assert "abc.def.ghi" not in json.dumps(prev)
    ids = [i["id"] for i in prev["items"] if not i["skipped"]]
    f = c.post("/api/import", json={"collection": coll, "env": env, "file": prev["suggested_file"], "selected": ids}).json()["file"]
    assert "abc.def.ghi" not in (tmp_path / "c" / f).read_text()
    assert c.post("/api/variables/reveal", json={"name": "AUTH_TOKEN"}).json() == {"value": "abc.def.ghi"}


# ---- security ----------------------------------------------------------------

def test_index_wrong_key_rejected_without_cookie(client):
    r = client.get("/?key=nope", follow_redirects=False)
    assert r.status_code == 403 and r.text == 'Open the URL printed by "loadtool ui".'
    assert "set-cookie" not in r.headers
    assert client.get("/").status_code == 403


def test_cookie_is_httponly_root_path(client):
    cookie = client.get("/?key=K", follow_redirects=False).headers["set-cookie"].lower()
    assert "httponly" in cookie and "path=/" in cookie


def test_api_header_alone_or_wrong_values_rejected(client):
    assert client.get("/api/collections", headers={"X-Loadtool-Key": "K"}).status_code == 403
    client.get("/?key=K")
    assert client.get("/api/collections", headers={"X-Loadtool-Key": "KK"}).status_code == 403
    client.cookies.set("lt_key_8089", "bad")
    assert client.get("/api/collections", headers={"X-Loadtool-Key": "K"}).status_code == 403


def test_cookie_is_scoped_to_the_port(tmp_path):
    # Cookies ignore ports: a second `loadtool ui` must not overwrite the first one's key.
    a = create_app(tmp_path / "c", tmp_path / "r", "k6", "KA", 8089, {})
    b = create_app(tmp_path / "c", tmp_path / "r", "k6", "KB", 8090, {})
    ca = TestClient(a, base_url="http://127.0.0.1:8089")
    cb = TestClient(b, base_url="http://127.0.0.1:8090")
    assert "lt_key_8090=KB" in cb.get("/?key=KB", follow_redirects=False).headers["set-cookie"]
    ca.get("/?key=KA")
    jar = {"lt_key_8089": "KA", "lt_key_8090": "KB"}  # what the browser holds for 127.0.0.1
    for client, port, key in ((ca, 8089, "KA"), (cb, 8090, "KB")):
        client.cookies.clear()
        for name, value in jar.items():
            client.cookies.set(name, value)
        assert client.get("/api/collections", headers={"X-Loadtool-Key": key}).status_code == 200, port
        assert client.get("/").status_code == 200, port


def test_api_404_still_requires_key(client):
    assert client.get("/api/nope").status_code == 403


def test_localhost_host_and_origin_allowed(client):
    c = api(client)
    h = {"Host": "localhost:8089", "Origin": "http://localhost:8089"}
    assert c.post("/api/collections", json={"name": "x"}, headers=h).status_code == 200
    assert c.post("/api/collections", json={"name": "y"},
                  headers={"Origin": "http://127.0.0.1:8089"}).status_code == 200


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.1:9999", "localhost", "evil.test:8089",
                                  "127.0.0.1:8089.evil.test"])
def test_host_must_match_exactly(client, host):
    assert client.get("/", headers={"Host": host}).status_code == 400
    assert client.get("/static/app.js", headers={"Host": host}).status_code == 400


@pytest.mark.parametrize("origin", ["null", "http://127.0.0.1:9999", "https://127.0.0.1:8089",
                                    "http://localhost:8089.evil.test"])
def test_foreign_origin_rejected_on_writes(client, origin):
    c = api(client)
    for method in ("POST", "PUT", "DELETE"):
        r = c.request(method, "/api/variables", json={"values": {"X": "1"}}, headers={"Origin": origin})
        assert r.status_code == 403, method


def test_static_needs_no_key(client):
    r = client.get("/static/index.html")
    assert r.status_code == 200


def test_files_need_cookie(client):
    assert client.get("/files/run1/dashboard.html").status_code == 403
    client.get("/?key=K")
    assert client.get("/files/run1/dashboard.html").status_code == 404


# ---- errors & endpoints ------------------------------------------------------

def test_bad_body_is_readable_422(client):
    c = api(client)
    r = c.post("/api/collections", json={"nom": "x"})
    assert r.status_code == 422 and isinstance(r.json()["error"], str) and "name" in r.json()["error"]
    r = c.post("/api/collections", content=b"not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 422 and isinstance(r.json()["error"], str)


def test_path_traversal_rejected(client):
    c = api(client)
    assert c.get("/api/collections/..%2Fpyproject.toml").status_code in (404, 422)
    r = c.get("/api/collections/.hidden.yaml")
    assert r.status_code == 422 and "invalid collection file name" in r.json()["error"]


def test_list_read_delete_and_defaults(client):
    c = api(client)
    f, v = new_collection(c, "Rider", {"name": "a", "method": "GET", "url": "https://h.test/a"})
    assert c.get("/api/collections").json() == [{"file": "rider.yaml", "name": "rider"}]
    assert c.post("/api/collections", json={"name": "rider"}).status_code == 422
    data = c.get(f"/api/collections/{f}").json()
    assert data["apis"][0]["raw"]["name"] == "a" and data["version"] == v
    v = c.put(f"/api/collections/{f}/defaults", json={"version": v, "defaults": {"base_url": "https://h.test"}}).json()["version"]
    assert c.delete(f"/api/collections/{f}/apis/0", params={"version": "stale"}).status_code == 409
    v = c.delete(f"/api/collections/{f}/apis/0", params={"version": "stale", "force": "true"}).json()["version"]
    data = c.get(f"/api/collections/{f}").json()
    assert data["apis"] == [] and data["defaults"] == {"base_url": "https://h.test"} and data["version"] == v


def test_force_overrides_conflict(client):
    c = api(client)
    f, v = new_collection(c, "f", {"name": "a", "method": "GET", "url": "https://h.test/a"})
    r = c.put(f"/api/collections/{f}/apis/0", json={"version": "stale", "force": True,
                                                    "api": {"name": "a", "method": "GET", "url": "https://h.test/b"}})
    assert r.status_code == 200
    assert c.get(f"/api/collections/{f}").json()["apis"][0]["raw"]["url"] == "https://h.test/b"


def test_reveal_unset_is_404(client):
    c = api(client)
    assert c.post("/api/variables/reveal", json={"name": "NOPE"}).status_code == 404


def test_reveal_only_variables_the_ui_knows(tmp_path):
    shell = {"AWS_SECRET_ACCESS_KEY": "aws-secret", "USED": "u-shell", "IN_OTHER": "o-shell"}
    app = create_app(tmp_path / "c", tmp_path / "r", "k6", "K", 8089, shell)
    with TestClient(app, base_url="http://127.0.0.1:8089") as client:
        c = api(client)
        reveal = lambda n: c.post("/api/variables/reveal", json={"name": n})
        # an unrelated shell variable is never handed out
        r = reveal("AWS_SECRET_ACCESS_KEY")
        assert r.status_code == 404 and "aws-secret" not in r.text
        assert reveal("USED").status_code == 404  # no collection uses it yet
        new_collection(c, "one", {"name": "a", "method": "GET", "url": "https://h.test/${USED}"})
        (tmp_path / "c" / "two.yaml").write_text(
            "apis:\n- {name: b, method: GET, url: 'https://h.test/b', headers: {X: '${IN_OTHER}'}}\n"
            "- {name: bad, method: FETCH, url: 'https://h.test/${AWS_SECRET_ACCESS_KEY}'}\n")
        (tmp_path / "c" / "broken.yaml").write_text("apis: [\n")
        assert reveal("USED").json() == {"value": "u-shell"}
        assert reveal("IN_OTHER").json() == {"value": "o-shell"}  # used by another collection
        assert reveal("AWS_SECRET_ACCESS_KEY").status_code == 404  # only an invalid API names it
        # typed in this session -> revealable even though nothing uses it
        c.put("/api/variables", json={"values": {"SCRATCH": "typed"}})
        assert reveal("SCRATCH").json() == {"value": "typed"}


def test_put_variables_204_and_empty_clears(client):
    c = api(client)
    f, _ = new_collection(c, "v", {"name": "a", "method": "GET", "url": "https://h.test/${X}"})
    r = c.put("/api/variables", json={"values": {"X": "1"}})
    assert r.status_code == 204 and r.content == b""
    needed = lambda: c.post("/api/variables/needed", json={"file": f, "apis": ["a"]}).json()["variables"]
    assert needed() == [{"name": "X", "set": True, "source": "typed", "apis": ["a"]}]
    c.put("/api/variables", json={"values": {"X": ""}})
    assert needed() == [{"name": "X", "set": False, "source": None, "apis": ["a"]}]


def test_needed_ignores_broken_and_unnamed_apis(client, tmp_path):
    c = api(client)
    (tmp_path / "c" / "m.yaml").write_text(
        "apis:\n- {name: a, method: GET, url: 'https://h.test/${A}'}\n"
        "- {name: b, method: GET, url: 'https://h.test/${B}'}\n"
        "- {name: bad, method: FETCH, url: 'https://h.test/${C}'}\n")
    vs = c.post("/api/variables/needed", json={"file": "m.yaml", "apis": ["a", "bad", "zzz"]}).json()["variables"]
    assert [x["name"] for x in vs] == ["A"]


def test_needed_without_apis_lists_whole_collection_with_users(client, tmp_path):
    c = api(client)
    (tmp_path / "c" / "m.yaml").write_text(
        "defaults: {base_url: 'https://${HOST}'}\n"
        "apis:\n- {name: a, method: GET, url: '/${A}', headers: {X: '${SHARED}'}}\n"
        "- {name: b, method: GET, url: '/${B}', headers: {X: '${SHARED}'}}\n"
        "- {name: bad, method: FETCH, url: '/${C}'}\n")
    c.put("/api/variables", json={"values": {"A": "secret-a-value"}})
    for body in ({"file": "m.yaml"}, {"file": "m.yaml", "apis": None}):
        r = c.post("/api/variables/needed", json=body)
        vs = {x["name"]: x for x in r.json()["variables"]}
        assert sorted(vs) == ["A", "B", "HOST", "SHARED"]  # not C: its API is invalid
        assert vs["A"]["apis"] == ["a"] and vs["B"]["apis"] == ["b"]
        assert vs["SHARED"]["apis"] == ["a", "b"] and vs["HOST"]["apis"] == ["a", "b"]
        assert vs["A"]["set"] is True
        assert "secret-a-value" not in r.text
    r = c.post("/api/variables/needed", json={"file": "m.yaml", "apis": ["b"]})
    assert {x["name"]: x["apis"] for x in r.json()["variables"]} == {"B": ["b"], "HOST": ["b"], "SHARED": ["b"]}


def test_postman_env_stores_only_used_vars(client):
    c = api(client)
    f, _ = new_collection(c, "v", {"name": "a", "method": "GET", "url": "https://h.test/${TOKEN}"})
    r = c.post("/api/variables/postman-env", json={"file": f, "env": {"values": [
        {"key": "token", "value": "t", "enabled": True}, {"key": "unused", "value": "u", "enabled": True}]}})
    assert r.json() == {"loaded": 1}
    assert c.post("/api/variables/reveal", json={"name": "TOKEN"}).json() == {"value": "t"}
    assert c.post("/api/variables/reveal", json={"name": "UNUSED"}).status_code == 404


def test_empty_postman_value_keeps_shell_value(client):
    c = api(client)
    f, _ = new_collection(c, "v", {"name": "a", "method": "GET", "url": "https://h.test/${TOKEN}/${EMPTY}"})
    r = c.post("/api/variables/postman-env", json={"file": f, "env": {"values": [
        {"key": "token", "value": "", "enabled": True}, {"key": "empty", "value": None, "enabled": True}]}})
    assert r.json() == {"loaded": 0}
    assert c.post("/api/variables/needed", json={"file": f, "apis": ["a"]}).json()["variables"] == [
        {"name": "EMPTY", "set": False, "source": None, "apis": ["a"]},
        {"name": "TOKEN", "set": True, "source": "shell", "apis": ["a"]}]
    assert c.post("/api/variables/reveal", json={"name": "TOKEN"}).json() == {"value": "shell"}


def test_import_rejects_existing_file_and_bad_collection(client):
    c = api(client)
    coll = load_fixture("rider.postman_collection.json")
    body = {"collection": coll, "env": None, "file": "rider-apis.yaml", "selected": [0]}
    assert c.post("/api/import", json=body).status_code == 200
    r = c.post("/api/import", json=body)
    assert r.status_code == 422 and "already exists" in r.json()["error"]
    r = c.post("/api/import/preview", json={"collection": {"info": {"schema": "v1"}}, "env": None})
    assert r.status_code == 422 and "v2.1" in r.json()["error"]


def test_no_secret_in_any_non_reveal_response(client):
    c = api(client)
    coll, env = load_fixture("rider.postman_collection.json"), load_fixture("dev.postman_environment.json")
    prev = c.post("/api/import/preview", json={"collection": coll, "env": env})
    ids = [i["id"] for i in prev.json()["items"] if not i["skipped"]]
    imp = c.post("/api/import", json={"collection": coll, "env": env, "file": "r.yaml", "selected": ids})
    c.put("/api/variables", json={"values": {"BASEURL": "typed-secret"}})
    names = [a["raw"]["name"] for a in c.get("/api/collections/r.yaml").json()["apis"]]
    bodies = [prev.text, imp.text, c.get("/api/collections").text, c.get("/api/collections/r.yaml").text,
              c.post("/api/variables/needed", json={"file": "r.yaml", "apis": names}).text,
              c.post("/api/variables/postman-env", json={"file": "r.yaml", "env": env}).text]
    for text in bodies:
        for secret in ("abc.def.ghi", "env-token", "typed-secret"):
            assert secret not in text


# ---- import from cURL --------------------------------------------------------

@pytest.fixture
def c(client):
    return api(client)


@pytest.fixture
def f(c):
    f, v = new_collection(c, "curl")
    v = c.put(f"/api/collections/{f}/defaults", json={"version": v, "defaults": {"base_url": "https://h.test"}}).json()["version"]
    c.post(f"/api/collections/{f}/apis", json={"version": v, "api": {"name": "orders", "method": "GET", "url": "/v1/orders"}})
    return f


@pytest.fixture
def f_using_auth_token(c):
    f, _ = new_collection(c, "uses-token", {"name": "a", "method": "GET", "url": "https://h.test/a",
                                            "headers": {"Authorization": "${AUTH_TOKEN}"}})
    return f


def test_curl_import_returns_mapping_without_secrets(c, f):   # f: collection with base_url https://h.test and API "orders"
    r = c.post("/api/import/curl", json={"file": f, "curl": "curl https://h.test/v1/orders -H 'Authorization: S3CRET'"})
    assert r.status_code == 200
    body = r.json()
    assert body["api"]["name"] == "orders_2" and body["api"]["url"] == "/v1/orders"
    assert "S3CRET" not in r.text and body["variables"] == ["AUTH_TOKEN"]
    assert c.post("/api/variables/reveal", json={"name": "AUTH_TOKEN"}).json() == {"value": "S3CRET"}


def test_curl_import_does_not_overwrite_used_variable(c, f_using_auth_token):  # collection API already uses ${AUTH_TOKEN}
    c.put("/api/variables", json={"values": {"AUTH_TOKEN": "OLD"}})
    body = c.post("/api/import/curl", json={"file": f_using_auth_token, "curl": "curl https://h.test/x -H 'Authorization: NEW'"}).json()
    assert body["api"]["headers"]["Authorization"] == "${AUTH_TOKEN_2}"
    assert c.post("/api/variables/reveal", json={"name": "AUTH_TOKEN"}).json() == {"value": "OLD"}


@pytest.mark.parametrize("cmd", ["", "wget x", "curl 'unbalanced", "curl -d a=1 https://h.test"])
def test_curl_import_bad_input_is_422(c, f, cmd):
    r = c.post("/api/import/curl", json={"file": f, "curl": cmd})
    assert r.status_code == 422 and r.json()["error"]


def test_curl_import_then_save_round_trip(c, f):
    api = c.post("/api/import/curl", json={"file": f, "curl": "curl -X POST https://h.test/v1/pay --json '{\"amt\": 1}'"}).json()["api"]
    v = c.get(f"/api/collections/{f}").json()["version"]
    assert c.post(f"/api/collections/{f}/apis", json={"version": v, "api": api}).status_code == 200


def test_curl_import_reuses_session_name_for_same_value(c, f):
    c.put("/api/variables", json={"values": {"AUTH_TOKEN_5": "same", "OTHER": "other"}})
    body = c.post("/api/import/curl", json={"file": f, "curl": "curl https://h.test/a -H 'X-Api-Key: same' -H 'Token: other'"}).json()
    h = body["api"]["headers"]
    assert h["X-Api-Key"] == "${AUTH_TOKEN_5}" and h["Token"] == "${AUTH_TOKEN}"
    assert body["variables"] == ["AUTH_TOKEN", "AUTH_TOKEN_5"] and "same" not in json.dumps(body)


def test_curl_import_needs_a_readable_collection(c, tmp_path):
    r = c.post("/api/import/curl", json={"file": "nope.yaml", "curl": "curl https://h.test/a"})
    assert r.status_code == 422 and "not found" in r.json()["error"]
    (tmp_path / "c" / "broken.yaml").write_text("apis: [\n")
    r = c.post("/api/import/curl", json={"file": "broken.yaml", "curl": "curl https://h.test/a -H 'Cookie: s=1'"})
    assert r.status_code == 422 and "s=1" not in r.text
    assert c.post("/api/variables/reveal", json={"name": "AUTH_TOKEN"}).status_code == 404


def test_curl_import_does_not_shadow_another_collections_variable(tmp_path):
    # Collection A uses ${AUTH_TOKEN} (value from the shell); importing into B must not
    # create an in-memory AUTH_TOKEN that would outrank the shell value for A's runs.
    app = create_app(tmp_path / "c", tmp_path / "r", "k6", "K", 8089, {"AUTH_TOKEN": "shell-tok"})
    with TestClient(app, base_url="http://127.0.0.1:8089") as client:
        c = api(client)
        new_collection(c, "a", {"name": "a", "method": "GET", "url": "https://h.test/a",
                                "headers": {"Authorization": "${AUTH_TOKEN}"}})
        fb, _ = new_collection(c, "b")
        body = c.post("/api/import/curl", json={"file": fb, "curl": "curl https://h.test/x -H 'Authorization: curl-tok'"}).json()
        assert body["api"]["headers"]["Authorization"] == "${AUTH_TOKEN_2}" and body["variables"] == ["AUTH_TOKEN_2"]
        assert c.post("/api/variables/reveal", json={"name": "AUTH_TOKEN"}).json() == {"value": "shell-tok"}
        assert c.post("/api/variables/reveal", json={"name": "AUTH_TOKEN_2"}).json() == {"value": "curl-tok"}


def test_postman_import_does_not_replace_curl_token(c, f, tmp_path):
    c.post("/api/import/curl", json={"file": f, "curl": "curl https://h.test/x -H 'Authorization: curl-tok'"})
    coll, env = load_fixture("rider.postman_collection.json"), load_fixture("dev.postman_environment.json")
    prev = c.post("/api/import/preview", json={"collection": coll, "env": env}).json()
    item = next(i for i in prev["items"] if i["name"] == "vendor_create_order")
    assert item["api"]["headers"]["Authorization"] == "Bearer ${AUTH_TOKEN_2}"
    ids = [i["id"] for i in prev["items"] if not i["skipped"]]
    out = c.post("/api/import", json={"collection": coll, "env": env, "file": prev["suggested_file"], "selected": ids}).json()["file"]
    assert "Bearer ${AUTH_TOKEN_2}" in (tmp_path / "c" / out).read_text()   # same name as the preview
    assert c.post("/api/variables/reveal", json={"name": "AUTH_TOKEN"}).json() == {"value": "curl-tok"}
    assert c.post("/api/variables/reveal", json={"name": "AUTH_TOKEN_2"}).json() == {"value": "abc.def.ghi"}


def test_postman_import_does_not_take_a_shell_variable_name(tmp_path):
    app = create_app(tmp_path / "c", tmp_path / "r", "k6", "K", 8089, {"AUTH_TOKEN": "shell-tok"})
    with TestClient(app, base_url="http://127.0.0.1:8089") as client:
        c = api(client)
        prev = c.post("/api/import/preview", json={"collection": load_fixture("rider.postman_collection.json")}).json()
        item = next(i for i in prev["items"] if i["name"] == "vendor_create_order")
        assert item["api"]["headers"]["Authorization"] == "Bearer ${AUTH_TOKEN_2}"


def test_curl_import_does_not_take_a_shell_variable_name(tmp_path):
    # No collection uses the shell's AUTH_TOKEN yet; an imported AUTH_TOKEN would still shadow it.
    app = create_app(tmp_path / "c", tmp_path / "r", "k6", "K", 8089, {"AUTH_TOKEN": "shell-tok"})
    with TestClient(app, base_url="http://127.0.0.1:8089") as client:
        c = api(client)
        fb, _ = new_collection(c, "b")
        body = c.post("/api/import/curl", json={"file": fb, "curl": "curl https://h.test/x -H 'Authorization: curl-tok'"}).json()
        assert body["api"]["headers"]["Authorization"] == "${AUTH_TOKEN_2}" and body["variables"] == ["AUTH_TOKEN_2"]


# ---- Variables unit ----------------------------------------------------------

def test_variables_precedence_and_env_for():
    v = Variables({"A": "shell", "B": "shell"})
    v.set_imported({"A": "pm", "C": "pm"})
    v.set_typed({"A": "typed"})
    assert (v.value("A"), v.source("A")) == ("typed", "typed")
    assert (v.value("B"), v.source("B")) == ("shell", "shell")
    assert (v.value("C"), v.source("C")) == ("pm", "postman")
    assert v.value("D") is None and v.source("D") is None
    v.set_typed({"A": ""})
    assert v.source("A") == "postman"
    v.set_imported({"B": "", "E": ""})
    assert (v.value("B"), v.source("B")) == ("shell", "shell")
    assert v.value("E") is None and v.source("E") is None
    assert v.env_for(["A", "B", "D"]) == {"A": "pm", "B": "shell"}
