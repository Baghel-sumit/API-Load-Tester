# loadtool Web UI Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `loadtool ui` — a local, login-free browser UI to keep several API collections, edit them, import Postman collections, tick several APIs and run them together, and read the reports.

**Architecture:** The existing CLI engine (config → plan → script → k6 runner → report) stays the single source of truth; a new `engine.py` pulls the CLI's run steps into functions shared by `loadtool run` and the UI. A FastAPI app (`src/loadtool/ui/`) serves one static HTML/JS page and JSON endpoints, keeps secret variable values in memory only, edits collection files with `ruamel.yaml` round-tripping, and runs k6 in a background thread (one run at a time).

**Tech Stack:** Python ≥3.10, FastAPI, uvicorn, ruamel.yaml (new runtime deps), httpx (new dev dep, for FastAPI's TestClient); existing Typer/PyYAML/Rich/pytest; k6 ≥ 0.49. Front end: plain HTML/CSS/JS, no build step.

**Spec:** `docs/specs/2026-12-11-loadtool-web-ui-design.md` (builds on `docs/specs/2026-12-11-api-load-tool-design.md`)

## Global Constraints

- Work on branch `feat/loadtool`. Run tests with `.venv/bin/pytest`; every existing test must keep passing.
- Runtime deps added: `fastapi`, `uvicorn`, `ruamel.yaml`. Dev dep added: `httpx`. No other new deps. No CDN assets: everything the page loads is served from `src/loadtool/ui/static/`.
- Server binds `127.0.0.1` only. Default port `8089`; if taken, a free port.
- Secret variable values are never written to collection files, `results/`, logs, or browser storage, and never returned to the browser except via the explicit reveal endpoint. Files keep `${VAR}` only.
- `loadtool run` behaviour, flags, messages and exit codes are unchanged (its strict `load_api_file` stays strict).
- One run at a time. A run uses APIs from one collection only.
- UI defaults: rate `1000`, duration `2m`, connection `from file`.
- Collections folder default `./collections`; results folder default `results` (same as `run`).
- Saving a collection preserves comments and key order (ruamel round-trip) and writes atomically (temp file + `os.replace`).
- k6 must not record request URLs: generated script sets `systemTags` without `url`.

## Review Focus

- **Odd Postman shapes** (request `url` given as a plain string, a request with no URL, names made only of symbols/emoji): import must not crash; the request gets a fallback name `request`/`request_2` or is skipped with a warning. → test in Task 6.
- **Ctrl-C on `loadtool ui` mid-run:** k6 must get one SIGINT and the partial report must still be written, not left generating load. → test in Task 8 (`RunManager.shutdown`).
- **Bad run input from the browser** (rate `"abc"`, `0`, duration `"5x"`, no APIs ticked, unknown API name): a 422 with a readable `error`, never a 500. → test in Task 8.
- **Path traversal** via a collection file name or run id (`../pyproject.toml`, `a/b.yaml`): rejected, nothing outside the folder is read or written. → tests in Task 5 and Task 8.
- **Port 8089 already in use:** `loadtool ui` picks another free port and prints that URL instead of crashing. → test in Task 9.

---

## File Structure

| File | Responsibility |
|---|---|
| `src/loadtool/templates.py` (modify) | add `{{timestamp_s}}` placeholder |
| `src/loadtool/script.py` (modify) | `timestamp_s` in JS runtime; `systemTags` without `url` |
| `src/loadtool/safety.py` (modify) | host resolution takes an explicit env mapping |
| `src/loadtool/config.py` (modify) | tolerant `load_collection`, public per-entry validators |
| `src/loadtool/runner.py` (modify) | `extra_env`, `dashboard_port`, `stop_event`, `free_port` |
| `src/loadtool/report.py` (modify) | `write_report_json(..., thresholds_configured)` |
| `src/loadtool/engine.py` (create) | shared run pipeline: `prepare_run`, `execute_run`, `make_results_dir` |
| `src/loadtool/cli.py` (modify) | `run` uses engine; new `ui` command |
| `src/loadtool/store.py` (create) | collection files on disk: list/create/read/save/delete, round-trip, conflicts |
| `src/loadtool/postman.py` (create) | Postman v2.x collection/env → preview → YAML |
| `src/loadtool/ui/__init__.py` (create) | empty |
| `src/loadtool/ui/variables.py` (create) | in-memory variable values with priority |
| `src/loadtool/ui/runs.py` (create) | `RunManager`, past-run listing |
| `src/loadtool/ui/app.py` (create) | FastAPI app factory, security checks, endpoints |
| `src/loadtool/ui/static/{index.html,app.js,app.css}` (create) | the page |
| `collections/pidge-backend.yaml` (move from `apis.yaml`) | first collection |
| `README.md` (modify) | Web UI section, `{{timestamp_s}}`, url-tag note |
| `tests/test_engine.py`, `tests/test_store.py`, `tests/test_postman.py`, `tests/test_ui_app.py`, `tests/test_ui_runs.py`, `tests/fixtures/postman/*.json`, `tests/integration/test_ui_e2e.py` (create) | tests |

---

### Task 1: Engine tweaks — `{{timestamp_s}}`, no URL tag, explicit env for host checks

**Files:**
- Modify: `src/loadtool/templates.py`, `src/loadtool/script.py`, `src/loadtool/safety.py`, `README.md`
- Test: `tests/test_templates.py`, `tests/test_script.py`, `tests/test_safety.py`

**Interfaces:**
- Produces: placeholder `{{timestamp_s}}` (integer seconds, no args); `blocked_targets(plan, patterns, env: Mapping[str, str] | None = None) -> list[str]`; `confirmation_text(plan, env: Mapping[str, str] | None = None) -> str`; `safety.target_hosts(plan, env=None) -> list[str]` (renamed public `_hosts`). `env=None` means `os.environ`.

- [ ] **Step 1: Write failing tests**

```python
# tests/test_templates.py
def test_timestamp_s_is_valid():
    validate_placeholders(make_api(url="https://h.test/x?t={{timestamp_s}}"))

def test_timestamp_s_takes_no_args():
    with pytest.raises(ConfigError, match="takes no arguments"):
        validate_placeholders(make_api(url="https://h.test/x?t={{timestamp_s:1}}"))

# tests/test_script.py
def test_url_not_a_system_tag():
    opts = _options(generate_script(_plan()))   # helper: parse the `export const options = {...};` line as JSON
    assert "url" not in opts["systemTags"]
    assert {"scenario", "status", "name", "method"} <= set(opts["systemTags"])

def test_js_runtime_knows_timestamp_s():
    assert 'name === "timestamp_s"' in generate_script(_plan())

# tests/test_safety.py
def test_hosts_resolved_from_given_env_not_os_environ(monkeypatch):
    monkeypatch.setenv("BASEURL", "https://from-shell.test")
    plan = plan_for(make_api(url="${BASEURL}/x"))
    env = {"BASEURL": "https://api.pidge.in"}
    assert target_hosts(plan, env) == ["api.pidge.in"]
    assert blocked_targets(plan, ["api.pidge.in"], env) == ["api.pidge.in"]
    assert "Target: api.pidge.in" in confirmation_text(plan, env)
```

- [ ] **Step 2: Run them — expect FAIL**

Run: `.venv/bin/pytest tests/test_templates.py tests/test_script.py tests/test_safety.py -q`
Expected: the five new tests fail (unknown placeholder / KeyError `systemTags` / ImportError `target_hosts`).

- [ ] **Step 3: Implement**
  - `templates.py`: add `timestamp_s` to `PLACEHOLDERS`; treat it like `timestamp_ms` in `_check_one`.
  - `script.py`: in `phValue`, `if (name === "timestamp_s") return Math.floor(Date.now() / 1000);`. Add to `options`: `"systemTags": ["proto", "subproto", "status", "method", "name", "group", "check", "error", "error_code", "tls_version", "scenario", "service", "expected_response"]` (k6's defaults minus `url`).
  - `safety.py`: rename `_hosts` → `target_hosts(plan, env=None)`; resolve `${VAR}` from `env if env is not None else os.environ`; thread `env` through `blocked_targets` and `confirmation_text`.
  - `README.md`: add `{{timestamp_s}}` row ("current time in seconds") to the placeholder table; under "Results folder" add: "k6 is told not to record request URLs, so a token inside a URL is not written to `raw.json.gz`."

- [ ] **Step 4: Run all tests — expect PASS**

Run: `.venv/bin/pytest -q -m "not integration"`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add src/loadtool/templates.py src/loadtool/script.py src/loadtool/safety.py README.md tests/
git commit -m "feat: timestamp_s placeholder, drop k6 url tag, explicit env for host checks"
```

---

### Task 2: Tolerant collection loader

**Files:**
- Modify: `src/loadtool/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces:
  ```python
  @dataclass(frozen=True)
  class Collection:
      path: Path
      defaults: dict                       # raw `defaults` mapping ({} if absent)
      raw_apis: tuple[dict, ...]           # raw API mappings, file order (non-mappings kept as {} )
      apis: tuple[ApiSpec | None, ...]     # same index as raw_apis; None where invalid
      api_errors: tuple[str | None, ...]   # same index; message where invalid
      file_error: str | None               # unparseable file / bad defaults → apis empty
      source_text: str
      def api_file(self) -> ApiFile        # valid APIs only; empty tuple allowed

  def load_collection(path: Path) -> Collection          # never raises ConfigError for content problems
  def validate_defaults(defaults: Any) -> None           # raises ConfigError
  def validate_api_entry(raw: Any, defaults: dict, base_dir: Path,
                         other_names: Collection[str] = ()) -> ApiSpec   # raises ConfigError
  ```
- `validate_api_entry` = `_parse_api` + `templates.validate_placeholders` (import inside the function to avoid the import cycle) + duplicate-name check against `other_names` (message `duplicate api name '<name>'`).
- `load_api_file` keeps its exact behaviour and messages; refactor it to share file reading/defaults parsing with `load_collection`.

- [ ] **Step 1: Write failing tests**

```python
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

def test_strict_loader_unchanged_on_empty(tmp_path):
    p = tmp_path / "c.yaml"; p.write_text("apis: []\n")
    with pytest.raises(ConfigError, match="no apis defined"):
        load_api_file(p)

def test_validate_api_entry_checks_other_names(tmp_path):
    raw = {"name": "a", "method": "GET", "url": "https://h.test/x"}
    with pytest.raises(ConfigError, match="duplicate api name 'a'"):
        validate_api_entry(raw, {}, tmp_path, other_names={"a"})
```

- [ ] **Step 2: Run — expect FAIL** (`ImportError: load_collection`)

Run: `.venv/bin/pytest tests/test_config.py -q`

- [ ] **Step 3: Implement** the interfaces above in `config.py`.

- [ ] **Step 4: Run all unit tests — expect PASS**

Run: `.venv/bin/pytest -q -m "not integration"`

- [ ] **Step 5: Commit** — `git commit -m "feat: tolerant collection loader with per-API errors"`

---

### Task 3: Runner — extra env, live dashboard port, stop from another thread

**Files:**
- Modify: `src/loadtool/runner.py`, `tests/conftest.py` (fake k6 records two more fields)
- Test: `tests/test_runner.py`

**Interfaces:**
- Produces:
  ```python
  def free_port() -> int   # bind 127.0.0.1:0, return the port, close
  def run_k6(script_path: Path, out_dir: Path, exe: str = "k6",
             extra_env: Mapping[str, str] | None = None,
             dashboard_port: int = -1,
             stop_event: threading.Event | None = None) -> K6Result
  ```
- `extra_env` is merged over `os.environ` for the k6 process only. `dashboard_port != -1` also sets `K6_WEB_DASHBOARD_HOST=127.0.0.1`. When `stop_event` is given, wait in 0.2 s slices via `_wait(proc, 0.2)`; when the event is set, take the same path as `KeyboardInterrupt` (one SIGINT, graceful wait, `interrupted=True`). With `stop_event=None` the existing code path is unchanged.

- [ ] **Step 1: Extend the fake k6** — in `tests/conftest.py` append ` host=$K6_WEB_DASHBOARD_HOST token=$LT_TEST_TOKEN` to the end of the `FAKE_ARGS_FILE` echo line (existing tests use substring checks, so they keep passing).

- [ ] **Step 2: Write failing tests**

```python
def test_run_k6_extra_env_and_dashboard_port(fake_k6, script, tmp_path, monkeypatch):
    args_file = tmp_path / "args.txt"
    monkeypatch.setenv("FAKE_ARGS_FILE", str(args_file))
    monkeypatch.delenv("LT_TEST_TOKEN", raising=False)
    run_k6(script, tmp_path, exe=fake_k6, extra_env={"LT_TEST_TOKEN": "s3cret"}, dashboard_port=5665)
    rec = args_file.read_text()
    assert "token=s3cret" in rec and "port=5665" in rec and "host=127.0.0.1" in rec
    assert "LT_TEST_TOKEN" not in os.environ

def test_run_k6_stop_event(fake_k6, script, tmp_path, monkeypatch):
    sig, ready = tmp_path / "sig", tmp_path / "ready"
    monkeypatch.setenv("FAKE_SLEEP", "30")
    monkeypatch.setenv("FAKE_SIGNAL_FILE", str(sig))
    monkeypatch.setenv("FAKE_READY_FILE", str(ready))
    stop = threading.Event()
    box = {}
    t = threading.Thread(target=lambda: box.update(r=run_k6(script, tmp_path, exe=fake_k6, stop_event=stop)))
    t.start()
    for _ in range(100):
        if ready.exists(): break
        time.sleep(0.05)
    stop.set(); t.join(10)
    assert not t.is_alive() and box["r"].interrupted
    assert sig.read_text().strip() == "SIGINT"

def test_free_port_is_bindable():
    p = free_port()
    with socket.socket() as s:
        s.bind(("127.0.0.1", p))
```

- [ ] **Step 3: Run — expect FAIL** — `.venv/bin/pytest tests/test_runner.py -q`

- [ ] **Step 4: Implement** per Interfaces.

- [ ] **Step 5: Run — expect PASS** — `.venv/bin/pytest -q -m "not integration"`

- [ ] **Step 6: Commit** — `git commit -m "feat: runner extra env, live dashboard port, stop event"`

---

### Task 4: Shared run pipeline (`engine.py`) and CLI refactor

**Files:**
- Create: `src/loadtool/engine.py`
- Modify: `src/loadtool/cli.py`, `src/loadtool/report.py`
- Test: `tests/test_engine.py` (new); `tests/test_cli.py` must pass unchanged

**Interfaces:**
- Consumes: Task 1 `blocked_targets/confirmation_text/target_hosts(…, env)`; Task 3 `run_k6(...)`.
- Produces:
  ```python
  class BlockedHostError(ConfigError):
      hosts: list[str]      # message identical to today's CLI message

  @dataclass(frozen=True)
  class RunRequest:
      selected: tuple[str, ...]
      rate: int
      duration: str                 # "90s" / "2m" / "1h"
      connection: str | None = None # None = from file
      max_vus: int = 2000
      allow_blocked_host: bool = False

  @dataclass(frozen=True)
  class PreparedRun:
      plan: RunPlan
      confirmation: str             # safety.confirmation_text(plan, env)
      warnings: tuple[str, ...]     # plan.warnings
      hosts: tuple[str, ...]
      blocked_hosts: tuple[str, ...]  # non-empty only when allow_blocked_host=True

  @dataclass(frozen=True)
  class RunOutcome:
      out_dir: Path
      report: Report
      breaches: list[str]
      thresholds_configured: bool
      k6: K6Result

  def prepare_run(api_file: ApiFile, req: RunRequest, env: Mapping[str, str], k6: str = "k6") -> PreparedRun
  def make_results_dir(root: Path, plan: RunPlan) -> Path   # moved verbatim from cli._results_dir
  def execute_run(api_file: ApiFile, prepared: PreparedRun, results_root: Path, k6: str = "k6",
                  extra_env: Mapping[str, str] | None = None, dashboard_port: int = -1,
                  stop_event: threading.Event | None = None,
                  on_started: Callable[[Path], None] | None = None) -> RunOutcome
  ```
- `prepare_run` order (same as the CLI today): `validate_placeholders` on selected APIs → `build_run_plan(api_file, req.selected, req.rate, parse_duration(req.duration), connection_override=req.connection, vu_budget=req.max_vus)` → `missing_env(selected, env)` → blocked hosts (file + `safety.load_user_blocked_hosts(safety.USER_CONFIG)`, resolved with `env`; raise `BlockedHostError` unless allowed) → `check_k6(k6)`.
- `execute_run`: `make_results_dir` → call `on_started(out_dir)` → write `script.js` and the `apis<suffix>` copy of `api_file.source_text` → `run_k6` → `aggregate` → `evaluate_thresholds` → `write_report_json(report, breaches, out/"report.json", thresholds_configured=…)`.
- `report.write_report_json(report, breaches, path, thresholds_configured: bool = False)` adds key `"thresholds_configured"`.
- CLI `run` keeps its all-API placeholder loop and its prompting, then calls `prepare_run(api_file, req, os.environ, k6)` and `execute_run(...)`; rendering and exit codes unchanged.

- [ ] **Step 1: Write failing tests** (`tests/test_engine.py`; autouse fixture sets `safety.USER_CONFIG` to a missing file)

```python
def test_prepare_uses_given_env_for_missing_vars(tmp_path, fake_k6, monkeypatch):
    monkeypatch.setenv("TOKEN", "from-shell")
    f = make_file(make_api("a", headers={"Authorization": "${TOKEN}"}))
    with pytest.raises(ConfigError, match="TOKEN"):
        prepare_run(f, RunRequest(("a",), 10, "5s"), env={}, k6=fake_k6)
    assert prepare_run(f, RunRequest(("a",), 10, "5s"), env={"TOKEN": "x"}, k6=fake_k6).plan.total_rate == 10

def test_prepare_blocked_host(tmp_path, fake_k6):
    f = make_file(make_api("a", url="https://api.pidge.in/x"), blocked_hosts=["api.pidge.in"])
    with pytest.raises(BlockedHostError) as e:
        prepare_run(f, RunRequest(("a",), 10, "5s"), env={}, k6=fake_k6)
    assert e.value.hosts == ["api.pidge.in"]
    p = prepare_run(f, RunRequest(("a",), 10, "5s", allow_blocked_host=True), env={}, k6=fake_k6)
    assert p.blocked_hosts == ("api.pidge.in",) and "Total: 10/s, 50 requests" in p.confirmation

def test_execute_run_writes_report_and_passes_env(tmp_path, fake_k6, monkeypatch):
    args_file = tmp_path / "args.txt"; monkeypatch.setenv("FAKE_ARGS_FILE", str(args_file))
    f = make_file(make_api("a"))
    prepared = prepare_run(f, RunRequest(("a",), 10, "5s"), env={}, k6=fake_k6)
    started = []
    out = execute_run(f, prepared, tmp_path / "results", k6=fake_k6,
                      extra_env={"LT_TEST_TOKEN": "t"}, on_started=started.append)
    assert started == [out.out_dir] and (out.out_dir / "script.js").exists()
    data = json.loads((out.out_dir / "report.json").read_text())
    assert data["thresholds_configured"] is False and "breaches" in data
    assert "token=t" in args_file.read_text()
```

- [ ] **Step 2: Run — expect FAIL** — `.venv/bin/pytest tests/test_engine.py -q`
- [ ] **Step 3: Implement `engine.py`, update `report.py` and refactor `cli.run`.**
- [ ] **Step 4: Run — expect PASS, including every existing CLI test** — `.venv/bin/pytest -q -m "not integration"`
- [ ] **Step 5: Commit** — `git commit -m "refactor: shared run pipeline used by CLI (and UI)"`

---

### Task 5: Collection store on disk

**Files:**
- Create: `src/loadtool/store.py`
- Modify: `pyproject.toml` (add `ruamel.yaml` to dependencies; `.venv/bin/pip install -e '.[dev]'`)
- Test: `tests/test_store.py`

**Interfaces:**
- Consumes: Task 2 `load_collection`, `validate_api_entry`, `validate_defaults`.
- Produces:
  ```python
  class StoreError(Exception): ...          # user-facing message
  class VersionConflict(StoreError): ...

  class CollectionStore:
      def __init__(self, root: Path)        # creates root if missing
      def list(self) -> list[dict]          # [{"file": "a.yaml", "name": "a"}], *.yaml|*.yml|*.json, sorted by name
      def create(self, name: str) -> str    # slug (lowercase, [a-z0-9-_], others → "-") + ".yaml"; content "defaults: {}\napis: []\n"
      def read(self, file: str) -> dict
      def save_api(self, file: str, index: int | None, raw: dict, version: str, force: bool = False) -> str
      def delete_api(self, file: str, index: int, version: str, force: bool = False) -> str
      def save_defaults(self, file: str, defaults: dict, version: str, force: bool = False) -> str
      def write_new(self, file: str, text: str) -> str   # for imports; StoreError if it exists
  ```
- `read()` returns `{"file", "name", "version", "defaults", "apis": [{"index", "raw", "error"}], "file_error"}`; `version` = `str(path.stat().st_mtime_ns)`. Save/delete return the new version.
- `file` must be a bare name (no `/`, `\`, `..`, not starting with `.`) with an allowed suffix, else `StoreError("invalid collection file name")`. `create`/`write_new` raise `StoreError("… already exists")` rather than overwrite; empty slug → `StoreError`.
- Version mismatch (and `force=False`) → `VersionConflict("collection changed on disk")`.
- `save_api(index=None)` appends. Validation: `validate_api_entry(raw, defaults, root, other_names=<valid names except this index>)` — other broken APIs do not block. `save_defaults` calls `validate_defaults`. On `ConfigError` the file is untouched (let it propagate).
- YAML files: `ruamel.yaml.YAML()` round-trip (`preserve_quotes = True`); update an existing API's `CommentedMap` in place (set changed keys, delete removed ones) so comments survive. JSON files: `json.loads`/`json.dumps(indent=2) + "\n"`. Writes: temp file in the same folder + `os.replace`.

- [ ] **Step 1: Write failing tests**

```python
SRC = "# top comment\ndefaults:\n  base_url: https://h.test  # base\napis:\n  # first api\n  - name: a\n    method: GET\n    url: /a\n"

def test_save_api_keeps_comments(tmp_path):
    (tmp_path / "c.yaml").write_text(SRC); s = CollectionStore(tmp_path)
    v = s.read("c.yaml")["version"]
    s.save_api("c.yaml", 0, {"name": "a", "method": "POST", "url": "/a", "body": {"x": 1}}, v)
    text = (tmp_path / "c.yaml").read_text()
    assert "# top comment" in text and "# base" in text and "# first api" in text
    assert s.read("c.yaml")["apis"][0]["raw"]["method"] == "POST"

def test_append_delete_to_empty(tmp_path):
    s = CollectionStore(tmp_path); f = s.create("My Rider APIs!")
    assert f == "my-rider-apis.yaml"
    v = s.save_api(f, None, {"name": "a", "method": "GET", "url": "https://h.test/a"}, s.read(f)["version"])
    s.delete_api(f, 0, v)
    assert s.read(f)["apis"] == [] and s.read(f)["file_error"] is None

def test_conflict_and_force(tmp_path):
    (tmp_path / "c.yaml").write_text(SRC); s = CollectionStore(tmp_path)
    raw = {"name": "a", "method": "GET", "url": "/a"}
    with pytest.raises(VersionConflict):
        s.save_api("c.yaml", 0, raw, "stale")
    s.save_api("c.yaml", 0, raw, "stale", force=True)

def test_invalid_api_leaves_file_untouched(tmp_path):
    (tmp_path / "c.yaml").write_text(SRC); s = CollectionStore(tmp_path)
    with pytest.raises(ConfigError, match="invalid method"):
        s.save_api("c.yaml", 0, {"name": "a", "method": "FETCH", "url": "/a"}, s.read("c.yaml")["version"])
    assert (tmp_path / "c.yaml").read_text() == SRC

def test_broken_neighbour_does_not_block_save(tmp_path):
    (tmp_path / "c.yaml").write_text(SRC + "  - name: bad\n    method: FETCH\n    url: /b\n")
    s = CollectionStore(tmp_path)
    s.save_api("c.yaml", 0, {"name": "a", "method": "GET", "url": "/a2"}, s.read("c.yaml")["version"])
    assert s.read("c.yaml")["apis"][1]["error"]

def test_duplicate_name_rejected(tmp_path):
    (tmp_path / "c.yaml").write_text(SRC); s = CollectionStore(tmp_path)
    with pytest.raises(ConfigError, match="duplicate"):
        s.save_api("c.yaml", None, {"name": "a", "method": "GET", "url": "/x"}, s.read("c.yaml")["version"])

@pytest.mark.parametrize("bad", ["../pyproject.toml", "a/b.yaml", ".hidden.yaml", "x.txt"])
def test_rejects_bad_file_names(tmp_path, bad):
    with pytest.raises(StoreError, match="invalid collection file name"):
        CollectionStore(tmp_path).read(bad)

def test_json_collection_round_trip(tmp_path):
    (tmp_path / "c.json").write_text('{"apis": []}'); s = CollectionStore(tmp_path)
    s.save_api("c.json", None, {"name": "a", "method": "GET", "url": "https://h.test/a"}, s.read("c.json")["version"])
    assert json.loads((tmp_path / "c.json").read_text())["apis"][0]["name"] == "a"

def test_write_new_refuses_overwrite(tmp_path):
    s = CollectionStore(tmp_path); s.write_new("p.yaml", "apis: []\n")
    with pytest.raises(StoreError, match="already exists"):
        s.write_new("p.yaml", "apis: []\n")
```

- [ ] **Step 2: Run — expect FAIL** — `.venv/bin/pytest tests/test_store.py -q`
- [ ] **Step 3: Implement `store.py`; add `ruamel.yaml` to `pyproject.toml` and reinstall.**
- [ ] **Step 4: Run — expect PASS** — `.venv/bin/pytest -q -m "not integration"`
- [ ] **Step 5: Commit** — `git commit -m "feat: collection store with round-trip YAML saves"`

---

### Task 6: Postman import mapping

**Files:**
- Create: `src/loadtool/postman.py`, `tests/fixtures/postman/rider.postman_collection.json`, `tests/fixtures/postman/dev.postman_environment.json`
- Test: `tests/test_postman.py`

**Interfaces:**
- Consumes: Task 2 `load_collection` (test only); `config.METHODS`.
- Produces:
  ```python
  @dataclass
  class ImportItem:
      id: int                 # index in flattened (depth-first) order
      source_name: str        # "Rider / Active task"
      name: str               # "rider_active_task"
      method: str
      url: str                # mapped URL (relative if base_url was factored out)
      api: dict | None        # loadtool API mapping; None when skipped
      warnings: list[str]
      skipped: bool

  @dataclass
  class ImportPreview:
      collection_name: str
      suggested_file: str     # slug of collection name + ".yaml" ("-" separator, like store.create)
      base_url: str | None    # e.g. "${BASEURL}"
      items: list[ImportItem]
      variables: dict[str, str]   # NAME -> value (collection variables, then env overrides); secrets live here
      script_count: int
      def to_json(self) -> dict   # everything EXCEPT variable values: {"variables": [names...]}

  def var_name(postman_name: str) -> str              # "baseUrl"→"BASEURL", "auth-token"→"AUTH_TOKEN", "1x"→"_1X"
  def env_values(env_json: dict) -> dict[str, str]    # enabled env values keyed by var_name
  def build_preview(collection_json: dict, env_json: dict | None = None) -> ImportPreview  # ConfigError unless info.schema mentions v2.0.0 / v2.1.0: "only Postman Collection v2.1 exports are supported; re-export as v2.1"
  def render_yaml(preview: ImportPreview, selected_ids: Iterable[int]) -> str
  ```
- Mapping rules (spec table, plus these decisions):
  - Names: folder path + request name joined with `_`, lowercased, non-`[a-z0-9]` runs → `_`, stripped; empty → `request`; duplicates get `_2`, `_3`.
  - `{{x}}` → `${VAR_NAME(x)}`; `{{$guid}}`/`{{$randomUUID}}` → `{{uuid}}`; `{{$timestamp}}` → `{{timestamp_s}}`; `{{$randomInt}}` → `{{random_int:0:1000}}`; any other `{{$…}}` → `{{uuid}}` + warning `"<field>: {{$name}} replaced with {{uuid}}"`.
  - URL: `request.url` may be a string or an object with `raw`. Missing → skipped, warning `"no URL"`. Not starting with `http(s)://`, `${` or `/` → prefix `https://` + warning.
  - `base_url`: if every non-skipped item's URL starts with the same `${X}` followed by `/` or end, set `base_url = "${X}"` and make those URLs relative (`${X}` alone → `/`).
  - Headers: skip `disabled: true`. Auth: request → nearest folder → collection; `noauth` = none. `bearer` → `Authorization: Bearer <token>`; `apikey` → header (`in` header, default) or query param appended to URL. Other types → warning `"auth type '<t>' not imported"`.
  - **Literal secrets never reach the file:** a literal (non-`{{…}}`) bearer token, apikey value, or value of a header whose name matches `(?i)authorization|token|api[-_]?key|secret|cookie` becomes a variable `AUTH_TOKEN` (`AUTH_TOKEN_2`, … for different values; same value → same name), stored in `variables`; the API gets `${AUTH_TOKEN}`.
  - Body: `mode: raw` → substitute variables in the text, then `json.loads`; empty → no body; not JSON → skipped `"body is not JSON"`. `urlencoded`/`formdata`/`file`/`graphql` → skipped `"<mode> body not supported"`. GET/HEAD never get a body.
  - Method not in `METHODS` → skipped `"method <M> not supported"`.
  - `script_count`: number of `event` entries with `listen` in (`prerequest`, `test`) and non-empty `script.exec`, at collection, folder and request level.
  - `render_yaml`: first line `# Imported from Postman collection '<name>'. Variable values are not stored in this file.`; then `defaults` (only `base_url` when set, else `{}`) and `apis` for the selected non-skipped items, keys in order `name, method, url, headers, body`, via `yaml.safe_dump(sort_keys=False, allow_unicode=True)`.

- [ ] **Step 1: Create the fixtures.** `rider.postman_collection.json` (schema v2.1.0, name `Rider APIs`, collection `auth` bearer `{{token}}`, collection variable `baseUrl=https://store.dev.pidge.in`) containing:
  - folder `Rider`: `Active task` GET `{{baseUrl}}/v1.0/rider/orders/active-task`; `Assigned v2` GET `{{baseUrl}}/v1.0/rider/orders/assigned-v2?getPricing=true` with a `prerequest` script;
  - folder `Vendor`: `Create order` POST `{{baseUrl}}/v1.0/store/channel/vendor/order`, raw body `{"ref": "{{$guid}}", "ts": "{{$timestamp}}", "n": "{{$randomInt}}"}`, auth bearer with literal token `abc.def.ghi`; `Upload POD` POST formdata;
  - top-level `Preflight` OPTIONS `{{baseUrl}}/x`; `No url` with no `url`; `🚀` GET with `url` as the plain string `"{{baseUrl}}/ping"`.
  
  `dev.postman_environment.json`: values `baseUrl=https://store.dev.pidge.in`, `token=env-token`, one `enabled: false` value `old=1`.

- [ ] **Step 2: Write failing tests**

```python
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
    f = tmp_path / "x.yaml"; f.write_text(text)
    c = load_collection(f)
    assert c.file_error is None and all(e is None for e in c.api_errors)
    assert [a.name for a in c.apis] == ["rider_active_task", "rider_assigned_v2", "vendor_create_order", "request"]

def test_rejects_v1():
    with pytest.raises(ConfigError, match="v2.1"):
        build_preview({"info": {"schema": "https://schema.getpostman.com/json/collection/v1.0.0/collection.json"}})

@pytest.mark.parametrize("raw,expected", [("baseUrl", "BASEURL"), ("auth-token", "AUTH_TOKEN"), ("1x", "_1X")])
def test_var_name(raw, expected):
    assert var_name(raw) == expected
```

- [ ] **Step 3: Run — expect FAIL** — `.venv/bin/pytest tests/test_postman.py -q`
- [ ] **Step 4: Implement `postman.py`.**
- [ ] **Step 5: Run — expect PASS** — `.venv/bin/pytest -q -m "not integration"`
- [ ] **Step 6: Commit** — `git commit -m "feat: Postman v2.1 collection import mapping"`

---

### Task 7: UI server — app, security, collections, variables, import endpoints

**Files:**
- Create: `src/loadtool/ui/__init__.py`, `src/loadtool/ui/variables.py`, `src/loadtool/ui/app.py`, `src/loadtool/ui/static/index.html` (placeholder page for now: contains `<meta name="lt-key" content="{{KEY}}">` and `<script src="/static/app.js">`)
- Modify: `pyproject.toml` (deps `fastapi`, `uvicorn`; dev `httpx`; `[tool.setuptools.package-data] loadtool = ["ui/static/*"]`); reinstall
- Test: `tests/test_ui_app.py`

**Interfaces:**
- Consumes: Task 5 `CollectionStore`, `StoreError`, `VersionConflict`; Task 6 `build_preview`, `render_yaml`, `env_values`; Task 2 `load_collection`; `templates.env_vars_used`.
- Produces:
  ```python
  # ui/variables.py
  class Variables:
      def __init__(self, shell_env: Mapping[str, str])
      def set_typed(self, values: Mapping[str, str]) -> None      # "" removes the typed value
      def set_imported(self, values: Mapping[str, str]) -> None   # Postman import / env file
      def value(self, name: str) -> str | None                     # typed > imported > shell
      def source(self, name: str) -> Literal["typed", "postman", "shell"] | None
      def env_for(self, names: Iterable[str]) -> dict[str, str]    # names that have a value

  # ui/app.py
  def create_app(collections_dir: Path, results_dir: Path, k6: str, key: str, port: int,
                 shell_env: Mapping[str, str]) -> FastAPI
  ```
  `app.state` holds `store`, `variables`, `runs` (Task 8 attaches the `RunManager`).
- Security (one middleware):
  - `Host` header must be `127.0.0.1:<port>` or `localhost:<port>`, else 400.
  - `GET /?key=<key>` → set cookie `lt_key=<key>` (HttpOnly, SameSite=Strict, path `/`) and redirect 303 to `/`. `GET /` with the cookie → `index.html` with `{{KEY}}` replaced by the key. Otherwise 403 with text `Open the URL printed by "loadtool ui".`
  - `/api/*`: cookie `lt_key` **and** header `X-Loadtool-Key` must equal the key, else 403.
  - Non-GET requests with an `Origin` header other than `http://127.0.0.1:<port>` / `http://localhost:<port>` → 403.
  - `/static/*` needs no key.
- Error mapping: `ConfigError`/`StoreError` → 422 `{"error": msg}`; `VersionConflict` → 409 `{"error": msg}`.
- Endpoints (JSON in/out):

  | Method & path | Body | Response |
  |---|---|---|
  | `GET /api/collections` | | `[{"file","name"}]` |
  | `POST /api/collections` | `{"name"}` | `{"file"}` |
  | `GET /api/collections/{file}` | | `store.read(file)` |
  | `POST /api/collections/{file}/apis` | `{"version","api","force"?}` | `{"version"}` |
  | `PUT /api/collections/{file}/apis/{index}` | `{"version","api","force"?}` | `{"version"}` |
  | `DELETE /api/collections/{file}/apis/{index}?version=&force=` | | `{"version"}` |
  | `PUT /api/collections/{file}/defaults` | `{"version","defaults","force"?}` | `{"version"}` |
  | `POST /api/variables/needed` | `{"file","apis":[names]}` | `{"variables":[{"name","set","source"}]}` — `env_vars_used` of the named valid APIs, sorted |
  | `PUT /api/variables` | `{"values":{NAME: value}}` | 204 |
  | `POST /api/variables/reveal` | `{"name"}` | `{"value"}` (404 if unset) |
  | `POST /api/variables/postman-env` | `{"file","env":{…}}` | `{"loaded": n}` — stores all via `set_imported(env_values(env))`; `n` = how many of them the collection's valid APIs use |
  | `POST /api/import/preview` | `{"collection":{…},"env":{…}\|null}` | `preview.to_json()` |
  | `POST /api/import` | `{"collection","env","file","selected":[ids]}` | `{"file"}` — `store.write_new(file, render_yaml(...))`, then `variables.set_imported(preview.variables)` |

- [ ] **Step 1: Write failing tests** (fixture: `client = TestClient(create_app(tmp/"c", tmp/"r", "k6", "K", 8089, {"TOKEN": "shell"}), base_url="http://127.0.0.1:8089")`, plus helper `api(client)` that first does `client.get("/?key=K")` and sends header `X-Loadtool-Key: K`)

```python
def test_index_requires_key(client):
    assert client.get("/").status_code == 403
    r = client.get("/?key=K", follow_redirects=False)
    assert r.status_code == 303 and "lt_key=K" in r.headers["set-cookie"] and "samesite=strict" in r.headers["set-cookie"].lower()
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
    assert vs == [{"name": "OTHER", "set": False, "source": None}, {"name": "TOKEN", "set": True, "source": "shell"}]
    c.post("/api/variables/postman-env", json={"file": f, "env": {"values": [{"key": "token", "value": "pm", "enabled": True}]}})
    assert c.post("/api/variables/reveal", json={"name": "TOKEN"}).json() == {"value": "pm"}
    c.put("/api/variables", json={"values": {"TOKEN": "typed"}})
    c.post("/api/variables/postman-env", json={"file": f, "env": {"values": [{"key": "token", "value": "pm2", "enabled": True}]}})
    assert c.post("/api/variables/reveal", json={"name": "TOKEN"}).json() == {"value": "typed"}
    assert "typed" not in c.post("/api/variables/needed", json={"file": f, "apis": ["a"]}).text

def test_import_creates_file_without_secrets(client, tmp_path):
    c = api(client)
    coll, env = load_fixture("rider.postman_collection.json"), load_fixture("dev.postman_environment.json")
    prev = c.post("/api/import/preview", json={"collection": coll, "env": env}).json()
    assert "abc.def.ghi" not in json.dumps(prev)
    ids = [i["id"] for i in prev["items"] if not i["skipped"]]
    f = c.post("/api/import", json={"collection": coll, "env": env, "file": prev["suggested_file"], "selected": ids}).json()["file"]
    assert "abc.def.ghi" not in (tmp_path / "c" / f).read_text()
    assert c.post("/api/variables/reveal", json={"name": "AUTH_TOKEN"}).json() == {"value": "abc.def.ghi"}
```

- [ ] **Step 2: Run — expect FAIL** — `.venv/bin/pytest tests/test_ui_app.py -q`
- [ ] **Step 3: Implement `variables.py` and `app.py`; update `pyproject.toml`; reinstall with `.venv/bin/pip install -e '.[dev]'`.**
- [ ] **Step 4: Run — expect PASS** — `.venv/bin/pytest -q -m "not integration"`
- [ ] **Step 5: Commit** — `git commit -m "feat: UI server with collections, variables and Postman import endpoints"`

---

### Task 8: Runs — manager, run endpoints, past runs

**Files:**
- Create: `src/loadtool/ui/runs.py`
- Modify: `src/loadtool/ui/app.py`
- Test: `tests/test_ui_runs.py`

**Interfaces:**
- Consumes: Task 4 `RunRequest`, `prepare_run`, `execute_run`, `BlockedHostError`; Task 3 `free_port`; Task 7 `Variables`, `create_app`.
- Produces:
  ```python
  class RunBusy(Exception): ...

  class RunManager:
      def __init__(self, results_dir: Path, k6: str)
      def start(self, api_file: ApiFile, prepared: PreparedRun, extra_env: Mapping[str, str]) -> str  # run id; RunBusy if running
      def status(self) -> dict
      def stop(self) -> bool                 # True if a run was running
      def shutdown(self, timeout: float = 40) -> None   # stop + join

  def list_past_runs(results_dir: Path) -> list[dict]
  def read_past_run(results_dir: Path, run_id: str) -> dict   # run_id = folder name; StoreError-like ValueError on "/", "..", or missing
  ```
- `start` runs `execute_run(..., dashboard_port=free_port(), stop_event=..., on_started=...)` in a daemon thread.
- `status()` → `{"state": "idle"|"running"|"finished"|"failed", "id", "apis": [names], "rate", "duration_s", "hosts", "started_at" (epoch s), "elapsed_s", "dashboard_url" (`http://127.0.0.1:<port>`, running only), "folder" (results folder name or null), "report" (report.json dict, finished only), "error" (failed only)}`.
- Past run item: `{"id": folder, "time": ISO-8601 parsed from the `YYYYmmdd-HHMMSS` prefix, "apis": [names], "rate": total_rate, "duration_s", "status": "interrupted"|"breach"|"pass"|"done"}` (`pass` only when `thresholds_configured`, `done` otherwise). Folders without `report.json` are skipped. Newest first.
- Endpoints:

  | Method & path | Body | Response |
  |---|---|---|
  | `POST /api/runs/plan` | `{"file","apis","rate","duration","connection"}` (`connection`: `null`\|`"reuse"`\|`"new"`) | `{"confirmation","warnings","hosts","blocked_hosts"}` — calls `prepare_run` with `allow_blocked_host=True` so the dialog can show the block |
  | `POST /api/runs` | same + `"allow_blocked_host": bool` | 202 `{"id"}`; 409 `{"error":"a run is already in progress"}`; `BlockedHostError` → 422 with `"blocked_hosts"` |
  | `GET /api/runs/current` | | `status()` |
  | `POST /api/runs/current/stop` | | `{"stopping": bool}` |
  | `GET /api/runs` | | `list_past_runs` |
  | `GET /api/runs/{run_id}` | | `read_past_run` |
  | `GET /files/{run_id}/dashboard.html` | | file; cookie check like `/`; 404 if absent |

  Run endpoints load the collection with `load_collection`, use `collection.api_file()`, and pass `env = {**shell_env, **variables.env_for(all names)}` to `prepare_run` and `variables.env_for(needed)` as `extra_env`. `rate` must be an int ≥ 1 (else 422 `"rate must be a whole number ≥ 1"`); request-model validation errors also return 422 `{"error"}` (override FastAPI's default handler). App shutdown (lifespan) calls `runs.shutdown()`.

- [ ] **Step 1: Write failing tests** (use `fake_k6`; collection with API `a` → `https://h.test/a`; `safety.USER_CONFIG` patched to a missing file)

```python
def wait_state(c, state, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        s = c.get("/api/runs/current").json()
        if s["state"] == state: return s
        time.sleep(0.05)
    raise AssertionError(s)

def test_plan_then_run_to_finish(c, f):
    p = c.post("/api/runs/plan", json={"file": f, "apis": ["a"], "rate": 10, "duration": "5s", "connection": None}).json()
    assert "Total: 10/s, 50 requests" in p["confirmation"] and p["blocked_hosts"] == []
    assert c.post("/api/runs", json={"file": f, "apis": ["a"], "rate": 10, "duration": "5s", "connection": None}).status_code == 202
    s = wait_state(c, "finished")
    assert s["report"]["total_rate"] == 10 and s["folder"]
    past = c.get("/api/runs").json()
    assert past[0]["id"] == s["folder"] and past[0]["status"] == "done"

def test_one_run_at_a_time_and_stop(c, f, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_SLEEP", "30"); monkeypatch.setenv("FAKE_SIGNAL_FILE", str(tmp_path / "sig"))
    body = {"file": f, "apis": ["a"], "rate": 10, "duration": "5s", "connection": None}
    assert c.post("/api/runs", json=body).status_code == 202
    s = wait_state(c, "running"); assert s["dashboard_url"].startswith("http://127.0.0.1:")
    assert c.post("/api/runs", json=body).status_code == 409
    assert c.post("/api/runs/current/stop").json() == {"stopping": True}
    assert wait_state(c, "finished")["report"]["interrupted"] is True

def test_shutdown_stops_running_k6(tmp_path, fake_k6, monkeypatch):
    sig, ready = tmp_path / "sig", tmp_path / "ready"
    monkeypatch.setenv("FAKE_SLEEP", "30"); monkeypatch.setenv("FAKE_SIGNAL_FILE", str(sig))
    monkeypatch.setenv("FAKE_READY_FILE", str(ready))
    f = make_file(make_api("a"))
    prepared = prepare_run(f, RunRequest(("a",), 10, "5s"), env={}, k6=fake_k6)
    m = RunManager(tmp_path / "res", fake_k6)
    m.start(f, prepared, {})
    for _ in range(100):
        if ready.exists(): break
        time.sleep(0.05)
    m.shutdown(timeout=10)
    assert sig.read_text().strip() == "SIGINT"
    s = m.status()
    assert s["state"] == "finished" and s["report"]["interrupted"] is True
    assert (tmp_path / "res" / s["folder"] / "report.json").exists()

@pytest.mark.parametrize("body,msg", [
    ({"rate": "abc"}, "rate"), ({"rate": 0}, "rate"), ({"duration": "5x"}, "invalid duration"),
    ({"apis": []}, "no APIs selected"), ({"apis": ["nope"]}, "unknown api 'nope'")])
def test_bad_run_input_is_422(c, f, body, msg):
    r = c.post("/api/runs/plan", json={"file": f, "apis": ["a"], "rate": 10, "duration": "5s", "connection": None, **body})
    assert r.status_code == 422 and msg in r.json()["error"]

def test_blocked_host_needs_override(c, blocked_f):
    body = {"file": blocked_f, "apis": ["a"], "rate": 10, "duration": "5s", "connection": None}
    assert c.post("/api/runs/plan", json=body).json()["blocked_hosts"] == ["api.pidge.in"]
    r = c.post("/api/runs", json=body); assert r.status_code == 422 and r.json()["blocked_hosts"] == ["api.pidge.in"]
    assert c.post("/api/runs", json={**body, "allow_blocked_host": True}).status_code == 202

@pytest.mark.parametrize("bad", ["..", "../x", "a/b"])
def test_past_run_traversal(c, bad):
    assert c.get(f"/api/runs/{bad}").status_code in (404, 422)
```

- [ ] **Step 2: Run — expect FAIL** — `.venv/bin/pytest tests/test_ui_runs.py -q`
- [ ] **Step 3: Implement `runs.py` and the endpoints.**
- [ ] **Step 4: Run — expect PASS** — `.venv/bin/pytest -q -m "not integration"`
- [ ] **Step 5: Commit** — `git commit -m "feat: UI run manager, run endpoints and past runs"`

---

### Task 9: The page, `loadtool ui`, first collection, README

**Files:**
- Create: `src/loadtool/ui/static/index.html`, `app.js`, `app.css` (replace the Task 7 placeholder)
- Modify: `src/loadtool/cli.py`, `README.md`
- Move: `apis.yaml` → `collections/pidge-backend.yaml`
- Test: `tests/test_cli.py` (ui command)

**Interfaces:**
- Consumes: every endpoint in Tasks 7–8 (send `X-Loadtool-Key` from the `lt-key` meta tag on every `/api/*` call).
- Produces: `loadtool ui [COLLECTIONS_DIR=collections] [--port 8089] [--results-dir results] [--k6 k6] [--no-open]`; `cli.pick_port(preferred: int) -> int` (preferred if bindable on 127.0.0.1, else `runner.free_port()`).

- [ ] **Step 1: Write failing tests**

```python
def test_pick_port_falls_back_when_taken():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); s.listen()
        taken = s.getsockname()[1]
        assert pick_port(taken) != taken

def test_ui_command_starts_server(tmp_path, monkeypatch):
    calls = {}
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kw: calls.update(kw))
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: calls.update(url=url))
    r = CliRunner().invoke(cli.app, ["ui", str(tmp_path / "cols"), "--port", "0"])
    assert r.exit_code == 0 and (tmp_path / "cols").is_dir()
    assert calls["host"] == "127.0.0.1" and calls["url"].startswith("http://127.0.0.1:") and "?key=" in calls["url"]
    assert calls["url"] in r.output
```

- [ ] **Step 2: Run — expect FAIL**, then implement the `ui` command (key `secrets.token_urlsafe(24)`, prints `loadtool UI: <url>  (Ctrl-C to stop)`, `webbrowser.open` unless `--no-open`, `uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")`). Run `.venv/bin/pytest tests/test_cli.py -q` — PASS.

- [ ] **Step 3: Build the page** — layout A from the spec's sketch and the mockup `.superpowers/brainstorm/*/content/layout-a-v2.html`. Behaviour the page must have:
  - Run bar: rate (default 1000), duration (default `2m`), connection (`from file`/`reuse`/`new`), **Run N APIs** button (disabled when 0 ticked, a variable is missing, a run is going, or the open API has unsaved edits — tooltip says which).
  - Sidebar: collection dropdown + "New collection…"; **+ API**, **Import Postman**; API rows (method colour, name, checkbox, warning icon + tooltip for broken APIs which can't be ticked; select all/none); Variables panel (from `/api/variables/needed` on every tick change: masked inputs, reveal button, red "missing", **Load Postman environment** button showing "Loaded N variables"); "Collection settings" link.
  - Edit tab: fields per spec; key/value header rows; JSON body textarea with live parse error, hidden for GET/HEAD; Save / Duplicate (`<name>_copy`) / Delete (confirm). Collection settings form for `defaults`. Switching collection or API with unsaved edits asks Save / Discard. On 409 offer **Reload** or **Overwrite** (`force: true`).
  - Import dialog: pick collection file (+ optional env file), read with `FileReader`, show the preview table with checkboxes, warnings and the script count, editable file name, **Import N**.
  - Run flow: `POST /api/runs/plan` → confirm dialog with the confirmation text, warnings, and — if `blocked_hosts` — a red notice plus a checkbox "I really mean to load-test <host>" that enables **Run anyway** (`allow_blocked_host: true`).
  - Runs tab: poll `/api/runs/current` every 1 s while running (progress bar = elapsed/duration, **Stop**, live charts link); on finish render the report (per-API table, status codes, network errors, per-pod tables, breaches in red / "All thresholds passed" in green / "INTERRUPTED (partial results)", under-delivery warning at < 95 % of target) with a link to `/files/<id>/dashboard.html`; past runs list, click to view. On page load, if a run is in progress, open the Runs tab.
  - Light/dark via `prefers-color-scheme`. No external assets. Never put variable values in `localStorage`/`sessionStorage`.

- [ ] **Step 4: Move the collection and document**
  ```bash
  mkdir -p collections && mv apis.yaml collections/pidge-backend.yaml
  ```
  README: new "Web UI" section (start command, collections folder, variables in memory only + Load Postman environment, Postman import rules and what's skipped, one run at a time, security: localhost + key URL).

- [ ] **Step 5: Manual check in a browser** — `.venv/bin/loadtool ui --no-open --k6 <path to a fake or real k6>` and walk through: create collection, add/edit/duplicate/delete API, comment survives in `collections/pidge-backend.yaml`, import `tests/fixtures/postman/rider.postman_collection.json` + env, tick two APIs, run 5 s against a local target, Stop, view past run, reload page mid-run. Use the browser tool if available; otherwise list the steps for the user to run.

- [ ] **Step 6: Run all unit tests — PASS** — `.venv/bin/pytest -q -m "not integration"`

- [ ] **Step 7: Commit**
  ```bash
  git add src/loadtool/ui/static src/loadtool/cli.py README.md collections/ tests/test_cli.py
  git commit -m "feat: loadtool ui page and command; pidge-backend collection"
  ```

---

### Task 10: End-to-end through the UI with real k6

**Files:**
- Create: `tests/integration/test_ui_e2e.py` (reuse the `server` fixture from `tests/integration/test_e2e.py` by moving it into `tests/integration/conftest.py`)

**Interfaces:**
- Consumes: `create_app` (Tasks 7–8), real `k6`.

- [ ] **Step 1: Write the test** (marked `integration`, skipped without k6)

```python
def test_ui_run_against_mock_server(server, tmp_path, monkeypatch):
    base, state = server
    monkeypatch.setattr(safety, "USER_CONFIG", tmp_path / "none.yaml")
    cols = tmp_path / "cols"; cols.mkdir()
    (cols / "m.yaml").write_text(f"defaults:\n  base_url: {base}\n  pod_header: X-Pod-Name\n"
                                 "apis:\n- {name: ok, method: GET, url: '/ok?t=${SECRET}'}\n"
                                 "- {name: post, method: POST, url: /p, headers: {Authorization: '${SECRET}'}, body: {id: '{{uuid}}'}}\n")
    c = authed_client(create_app(cols, tmp_path / "res", "k6", "K", 8089, {}))
    c.put("/api/variables", json={"values": {"SECRET": "tok-123"}})
    assert c.post("/api/runs", json={"file": "m.yaml", "apis": ["ok", "post"], "rate": 20, "duration": "3s", "connection": None}).status_code == 202
    s = wait_state(c, "finished", timeout=60)
    reps = {a["name"]: a for a in s["report"]["apis"]}
    assert reps["ok"]["requests"] > 0 and reps["post"]["requests"] > 0
    assert {p["value"] for p in reps["ok"]["pods"]} == {"pod-a", "pod-b"}
    assert "tok-123" in state.auth
    folder = tmp_path / "res" / s["folder"]
    for f in folder.iterdir():
        data = gzip.decompress(f.read_bytes()) if f.suffix == ".gz" else f.read_bytes()
        assert b"tok-123" not in data, f.name
```

- [ ] **Step 2: Run** — `.venv/bin/pytest tests/integration -q`
  Expected: PASS (both the existing e2e and the new one). If `tok-123` shows up in a file, fix the leak, don't loosen the test.

- [ ] **Step 3: Full suite** — `.venv/bin/pytest -q` → all pass.

- [ ] **Step 4: Commit** — `git commit -m "test: UI end-to-end run with real k6; secrets stay out of results"`
