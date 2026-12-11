# Import from cURL Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An "Import cURL" dialog in the loadtool UI that turns a pasted curl command into a new (unsaved) API in the open collection, with literal secrets moved to in-memory variables.

**Architecture:** A pure-Python parser `src/loadtool/curl.py` (shlex-based) returns an API mapping, variables and warnings, reusing the Postman import's secret rule (made public in `postman.py`). One endpoint `POST /api/import/curl` stores the variables in `Variables` and returns the mapping without values; the page pre-fills the existing API editor with it.

**Tech Stack:** Python ≥3.10 stdlib (`shlex`, `codecs`, `urllib.parse`), existing FastAPI app, plain JS. No new dependencies.

**Spec:** `docs/specs/2026-12-11-curl-import-design.md` (on top of `docs/specs/2026-12-11-loadtool-web-ui-design.md`)

## Global Constraints

- Branch `feat/curl-import`. `.venv/bin/pytest -q` must stay green (currently 292 passed).
- No new dependencies. No CDN assets. Page inserts server strings only via the existing `el()` / textContent helpers.
- Secret values never reach the collection file, results, logs, browser storage, or any response except `/api/variables/reveal`.
- Secret rule is the Postman one: header/query names matching `(?i)authorization|token|api[-_]?key|secret|cookie` with literal values → `${AUTH_TOKEN…}` variables.
- The imported API is not saved by the import; the user saves it from the editor (normal validation and 409 handling).
- Stage files explicitly (never `git add -A`): `NOTES.md` holds the user's unrelated edits.

## Review Focus

- **Real "Copy as cURL" output** (Chrome: `$'…'` quoting, `\` newlines, many `-H` lines incl. `cookie`, `sec-ch-ua` with embedded quotes, `--data-raw`): parses, and no cookie/token value appears in the returned JSON. → Task 1 test with a fixture string.
- **Variable name collisions:** a second curl with a different token must not overwrite `AUTH_TOKEN` already used by the collection or held this session; the same token reuses its name. → Task 1 + Task 2 tests.
- **Garbage input** (empty text, `wget …`, unbalanced quotes, no URL, two URLs): 422 with a readable `error`, never 500. → Task 2 test.
- **Body edge cases:** `--data-raw ''`, JSON with unicode, `-d a=1` (form) → not importable with a clear warning. → Task 1 tests.
- **Name collisions with existing APIs:** `_2` suffix, never a duplicate that fails Save. → Task 2 test.

---

## File Structure

| File | Responsibility |
|---|---|
| `src/loadtool/postman.py` (modify) | rename `_Mapper` → `SecretMapper`, `_hide_query_secrets` → `hide_query_secrets`, `_SECRET_HEADER` → `SECRET_NAME`; `SecretMapper(variables, taken=())` |
| `src/loadtool/curl.py` (create) | `parse_curl` |
| `src/loadtool/ui/app.py` (modify) | `POST /api/import/curl` |
| `src/loadtool/ui/static/{index.html,app.js}` (modify) | button + dialog + editor pre-fill |
| `README.md` (modify) | "Import from cURL" subsection |
| `tests/test_curl.py` (create), `tests/test_ui_app.py`, `tests/test_postman.py` (modify) | tests |

---

### Task 1: Shared secret mapper and the curl parser

**Files:**
- Modify: `src/loadtool/postman.py`
- Create: `src/loadtool/curl.py`, `tests/test_curl.py`
- Test: `tests/test_postman.py` (must pass unchanged apart from renamed imports, if any)

**Interfaces:**
- Produces (postman.py): `SECRET_NAME: re.Pattern`; `class SecretMapper(variables: dict[str, str], taken: Iterable[str] = ())` with the existing `sub/secret/value` methods — `secret(value)` reuses a name whose stored value equals `value` (checking `variables` first), else picks the first of `AUTH_TOKEN`, `AUTH_TOKEN_2`, … that is in neither `variables` nor `taken`; `hide_query_secrets(url, mapper) -> str`.
- Produces (curl.py):
  ```python
  class CurlError(ConfigError): ...   # input can't be imported; message is user-facing

  @dataclass
  class CurlImport:
      api: dict                 # loadtool API mapping: name, method, url, headers?, body? (key order as listed)
      variables: dict[str, str] # NAME -> secret value (new or reused)
      warnings: list[str]

  def parse_curl(text: str, base_url: str | None = None,
                 existing_names: Iterable[str] = (),
                 known_values: Mapping[str, str] | None = None,
                 taken_vars: Iterable[str] = ()) -> CurlImport
  ```
  `known_values` = session variable values (so the same token reuses its name); `taken_vars` = names the collection references plus session names (never reused for a different value); `existing_names` = API names already in the collection (name gets `_2`, `_3`…).
- Rules: exactly as the spec's Design section (understood / skipped / ignored options, method defaults, base_url relativisation, name derivation). Additional decisions:
  - Pre-processing: strip a leading `$ ` prompt; join `\`+newline continuations; replace each `$'…'` with its decoded text (`\\`, `\'`, `\"`, `\n`, `\t`, `\xHH`, `\uHHHH`) re-quoted with `shlex.quote`; then `shlex.split` (unbalanced quotes → `CurlError("could not parse the command: …")`). First token must be `curl` (else `CurlError("paste a command that starts with curl")`).
  - Combined short flags are not supported except the common `-sS`, `-sSL`, `-kL`, `-Ls` style groups of value-less flags (each letter in `skLSvi`) — treat them as ignored.
  - `--json X`: body X, adds `Content-Type: application/json` and `Accept: application/json` unless already given.
  - Several `-d` values are joined with `&` (curl's behaviour) before JSON parsing; data starting with `@` → `CurlError("data from a file (@…) isn't supported")`.
  - Non-JSON body → `CurlError("the body is not JSON — form and text bodies aren't supported")`. Empty body (`''`) → no body.
  - Header with no value (`-H 'X;'` or `-H 'X:'`) → skipped. Header names keep their original case. `Cookie` from `-b` merges with an explicit `-H cookie:` if both (joined with `; `).
  - GET/HEAD never get a body; with data and `-G`, data is appended to the query string (`?` or `&`).
  - Warnings wording: `"--compressed ignored"` (option names as typed), `"basic auth (-u) not imported"`, `"unknown option --foo ignored"`.

- [ ] **Step 1: Write failing tests** (`tests/test_curl.py`)

```python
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
```
Secret numbering order: headers in order of appearance (incl. `-b` cookie), then query params.

- [ ] **Step 2: Run — expect FAIL** — `.venv/bin/pytest tests/test_curl.py -q` (ImportError).
- [ ] **Step 3: Implement** the postman.py renames (update its internal uses; `tests/test_postman.py` must pass) and `curl.py`.
- [ ] **Step 4: Run — expect PASS** — `.venv/bin/pytest -q -m "not integration"`.
- [ ] **Step 5: Commit** — `git add src/loadtool/postman.py src/loadtool/curl.py tests/test_curl.py` (+ test_postman.py if touched); `git commit -m "feat: curl command parser with shared secret mapping"`.

---

### Task 2: Endpoint, dialog, README

**Files:**
- Modify: `src/loadtool/ui/app.py`, `src/loadtool/ui/static/index.html`, `src/loadtool/ui/static/app.js`, `README.md`
- Test: `tests/test_ui_app.py`

**Interfaces:**
- Consumes: Task 1 `parse_curl`, `CurlError`; existing `store.load(file)`, `used_by(file)`, `variables.session_names()`, `variables.value(name)`, `variables.set_imported(values)`.
- Produces: `POST /api/import/curl` body `{"file": str, "curl": str}` → 200 `{"api": {...}, "variables": [names], "warnings": [...]}`; `CurlError`/`ConfigError` → 422 `{"error"}` (existing handler). Server call: `parse_curl(body.curl, base_url=collection.defaults.get("base_url"), existing_names=<names of raw_apis>, known_values={n: variables.value(n) for n in session_names}, taken_vars=used_by(file) | session_names)`, then `variables.set_imported(result.variables)`.
- Page: button `id="import-curl"` "Import cURL" next to "Import Postman" (disabled with no open collection, like `add-api`). Dialog: textarea (monospace, `spellcheck=false`, `autocomplete=off`), **Preview** → shows method + URL, header names with values (they're already `${VAR}` for secrets), warnings, editable name → **Add to collection**: `guardUnsaved()`, switch to Edit tab, open the API editor as a NEW unsaved API pre-filled from `api` (with the edited name), marked dirty so leaving prompts; Save uses the existing add path. Variables panel refreshes. The textarea content is cleared when the dialog closes (it contains secrets) and is never stored.

- [ ] **Step 1: Write failing tests** (`tests/test_ui_app.py`, using the existing authed-client fixtures)

```python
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
```

- [ ] **Step 2: Run — expect FAIL**, then implement the endpoint; run `tests/test_ui_app.py` — PASS.
- [ ] **Step 3: Page** — button, dialog, editor pre-fill as above.
- [ ] **Step 4: README** — "Import from cURL" subsection under Web UI: how to use (Chrome DevTools → Network → right-click → Copy → Copy as cURL (bash)), what's understood/skipped (from the spec), secrets become in-memory variables, the API is added to the open collection after you press Save, Windows "Copy as cURL (cmd)" isn't supported.
- [ ] **Step 5: Smoke** — headless Chrome (or HTTP if Chrome unavailable) against `loadtool ui --no-open --port 0` on a temp collections dir: paste the `CHROME` string from Task 1 → Preview shows `${AUTH_TOKEN}` (no token text in the DOM) → Add → Save → the YAML has `${AUTH_TOKEN}` and no token. Stop everything afterwards.
- [ ] **Step 6: Full suite** — `.venv/bin/pytest -q` → all pass, pristine.
- [ ] **Step 7: Commit** — explicit paths; `git commit -m "feat: import an API from a pasted curl command"`.
