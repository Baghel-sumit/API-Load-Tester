# API Load Testing Tool Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `loadtool` CLI that reads a YAML/JSON list of APIs, asks for total requests/second and duration, drives k6 at a constant arrival rate, and reports per-API (and per-pod) results.

**Architecture:** Python owns everything except load generation: it parses the API file, splits the total rate across APIs, generates a k6 script (one `constant-arrival-rate` scenario per API), runs k6 as a subprocess, then aggregates k6's raw per-request output into the report. Every request emits one custom k6 metric point (`lt_req`) tagged with api/status/pod/error, so the report — including per-pod stats — is computed in Python from those points.

**Tech Stack:** Python ≥3.10, Typer, questionary, PyYAML, Rich, pytest; k6 ≥ 0.49.

**Spec:** `docs/specs/2026-12-11-api-load-tool-design.md`

## Global Constraints

- Python 3.10+; package name `loadtool`, console script `loadtool`; `src/` layout.
- Runtime deps only: `typer`, `questionary`, `pyyaml`, `rich`. Dev: `pytest`.
- k6 ≥ 0.49 required at run time; tool checks and prints install instructions (`brew install k6`, or https://grafana.com/docs/k6/latest/set-up/install-k6/) if missing/too old.
- Rate is the **total** across selected APIs, split by `weight` (default 1). Totals above 1000/s are allowed with a warning.
- Load generation is open-loop: k6 `constant-arrival-rate`, `timeUnit: "1s"`.
- `connection: reuse | new`, default `reuse`; `new` = k6 `noConnectionReuse: true` + `noVUConnectionReuse: true`.
- Durations over 15 minutes (900 s) are allowed with a warning.
- Default request timeout 30s; default VU budget (`--max-vus`) 2000, split by rate share.
- Secrets: `${VAR}` values are never written to any file in the results folder; k6 reads them from its process environment (`__ENV`).
- Error = status ≥ 400 or network error (status 0), unless the API sets `expect_status`, in which case error = status not in that list.
- Code lives in `~/Documents/claude-chats/load-testing`; results go to `results/` (git-ignored).
- Exit codes: 0 ok, 1 thresholds breached, 2 config/usage error, 3 k6 failed, 130 interrupted.

## Review Focus

- **Mixed connection modes in one run** (one API `new`, another `reuse`): k6 only applies connection reuse to the whole run, so this must be a clear config error before anything runs, unless `--connection` overrides. → test in Task 3.
- **Rate too small to split** (e.g. 3/s across 5 APIs): an API whose share rounds to 0/s must be a config error naming it, not a silent no-op scenario. → test in Task 3.
- **Target completely down** (connection refused on every request): run completes, report shows requests with network errors, error rate 100%, latency columns show "-" without crashing. → test in Task 5.
- **Bad input caught before any request**: missing env var, unknown `{{placeholder}}`, missing `body_file`, malformed YAML — exit 2 with a message naming the API/field, k6 never started. → tests in Tasks 1, 2, 7.
- **Ctrl-C mid-run**: k6 is stopped gracefully, partial results are aggregated, the report is marked interrupted, exit 130. → test in Task 6 (runner) and Task 7 (exit code).

---

## File Structure

```
pyproject.toml
.gitignore                       results/, .venv/, __pycache__/, *.egg-info
README.md                        usage + example (Task 8)
examples/apis.example.yaml       sample API file (Task 8)
src/loadtool/__init__.py
src/loadtool/config.py           API file parsing/validation, durations   (Task 1)
src/loadtool/templates.py        ${ENV} and {{placeholder}} checks         (Task 2)
src/loadtool/plan.py             rate split, VU sizing, warnings           (Task 3)
src/loadtool/script.py           k6 script generation                      (Task 4)
src/loadtool/report.py           aggregation, thresholds, rendering        (Task 5)
src/loadtool/runner.py           k6 version check + subprocess             (Task 6)
src/loadtool/safety.py           blocked hosts, confirmation text          (Task 6)
src/loadtool/cli.py              Typer app, prompts, orchestration         (Task 7)
tests/...                        one test module per source module
tests/integration/test_e2e.py    real k6 vs local mock server              (Task 8)
```

---

### Task 1: Project scaffold and API file parsing

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `src/loadtool/__init__.py`, `src/loadtool/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces (in `loadtool.config`):
  ```python
  class ConfigError(Exception): ...
  @dataclass(frozen=True)
  class Thresholds:
      p95_ms: float | None = None
      error_rate: float | None = None
      def is_set(self) -> bool
  @dataclass(frozen=True)
  class ApiSpec:
      name: str
      method: str                 # upper-case
      url: str                    # absolute (base_url joined if relative)
      headers: dict[str, str]     # defaults.headers overlaid by api.headers
      body: Any | None            # parsed from body or body_file
      timeout_s: float = 30.0
      weight: float = 1.0
      expect_status: tuple[int, ...] | None = None
      connection: str = "reuse"   # "reuse" | "new"
      thresholds: Thresholds = Thresholds()  # per-field: api overrides defaults
  @dataclass(frozen=True)
  class ApiFile:
      path: Path
      apis: tuple[ApiSpec, ...]
      pod_header: str | None
      blocked_hosts: tuple[str, ...]
      source_text: str            # file as written (secrets still ${VAR})
      def get(self, name: str) -> ApiSpec   # ConfigError if unknown
  def parse_duration(text: str) -> int       # "90s"->90, "2m"->120, "1h"->3600, "45"->45
  def load_api_file(path: Path) -> ApiFile
  ```

- [ ] **Step 1: Scaffold the project and git repo**

`git init`; `pyproject.toml` with setuptools, `src` layout, deps from Global Constraints, `[project.optional-dependencies] dev = ["pytest"]`, `[project.scripts] loadtool = "loadtool.cli:app"`. `.gitignore` as in File Structure. Then `python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'`.

- [ ] **Step 2: Write failing tests** in `tests/test_config.py` (write YAML into `tmp_path`):

```python
def test_parse_duration():
    assert parse_duration("90s") == 90
    assert parse_duration("2m") == 120
    assert parse_duration("1h") == 3600
    assert parse_duration("45") == 45
    for bad in ["", "0s", "-1m", "2x", "m"]:
        with pytest.raises(ConfigError): parse_duration(bad)

def test_relative_url_joined_and_headers_merged(tmp_path):
    # defaults: base_url https://h.test, headers {Content-Type: application/json, X-A: 1}
    # api: url /v1/x, headers {X-A: 2}
    api = load_api_file(p).get("x")
    assert api.url == "https://h.test/v1/x"
    assert api.headers == {"Content-Type": "application/json", "X-A": "2"}
    assert api.method == "POST" and api.timeout_s == 30.0 and api.weight == 1.0
    assert api.connection == "reuse"

def test_body_file_relative_to_api_file(tmp_path):
    # payloads/b.json next to the YAML containing {"k": 1}
    assert load_api_file(p).get("x").body == {"k": 1}

def test_threshold_override_per_field(tmp_path):
    # defaults.thresholds {p95_ms: 500, error_rate: 0.01}; api.thresholds {p95_ms: 200}
    assert load_api_file(p).get("x").thresholds == Thresholds(p95_ms=200, error_rate=0.01)

def test_json_file_accepted(tmp_path): ...  # same structure as .json loads identically

def test_pod_header_blocked_hosts_timeout_expect_status(tmp_path):
    # defaults.pod_header x-pod-name, blocked_hosts ["*.prod.example.com"]; api timeout "5s", expect_status [200, 201]
    f = load_api_file(p)
    assert f.pod_header == "x-pod-name" and f.blocked_hosts == ("*.prod.example.com",)
    assert f.get("x").timeout_s == 5.0 and f.get("x").expect_status == (200, 201)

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
    with pytest.raises(ConfigError, match=f"(?i){fragment}"): load_api_file(write(tmp_path, bad_yaml))
```
Error messages name the API (`api 'a': ...`) where one applies.

- [ ] **Step 3: Run** `.venv/bin/pytest tests/test_config.py -v` — Expected: FAIL (import error).
- [ ] **Step 4: Implement** `src/loadtool/config.py` per Interfaces. Allowed methods: GET POST PUT PATCH DELETE HEAD. URL join: `base_url.rstrip("/") + url` when url starts with `/`. File type by suffix (`.json` → json, else YAML).
- [ ] **Step 5: Run** tests — Expected: PASS.
- [ ] **Step 6: Commit** (include `docs/` so the spec and plan are versioned):
```bash
git add -A && git commit -m "feat: project scaffold and API file parsing"
```

---

### Task 2: Env var and placeholder validation

**Files:**
- Create: `src/loadtool/templates.py`
- Test: `tests/test_templates.py`

**Interfaces:**
- Consumes: `ApiSpec`, `ConfigError` from Task 1.
- Produces (in `loadtool.templates`):
  ```python
  ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
  PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z_]+)((?::[^}:]*)*)\s*\}\}")
  PLACEHOLDERS = {"uuid", "timestamp_ms", "random_int"}
  def env_vars_used(apis: Iterable[ApiSpec]) -> set[str]       # scans url, header values, body strings (recursively)
  def missing_env(apis: Iterable[ApiSpec], env: Mapping[str, str]) -> list[str]   # sorted
  def validate_placeholders(api: ApiSpec) -> None               # ConfigError on unknown name / bad args
  ```
  `${VAR}` is allowed in `url`, header values and body strings; base_url is already folded into `url`. `random_int` needs exactly two integer args with MIN ≤ MAX (`{{random_int:1:100}}`); `uuid` and `timestamp_ms` take none.

- [ ] **Step 1: Write failing tests:**
```python
def test_env_vars_found_everywhere():
    api = make_api(url="https://h/${TENANT}/x", headers={"Authorization": "Bearer ${TOKEN}"},
                   body={"a": [{"b": "${NESTED}"}], "n": 5})
    assert env_vars_used([api]) == {"TENANT", "TOKEN", "NESTED"}

def test_missing_env_sorted():
    assert missing_env([api], {"TOKEN": "x"}) == ["NESTED", "TENANT"]

@pytest.mark.parametrize("s", ["{{uuid}}", "{{ timestamp_ms }}", "{{random_int:1:100}}", "id-{{uuid}}"])
def test_valid_placeholders(s): validate_placeholders(make_api(body={"v": s}))

@pytest.mark.parametrize("s, fragment", [
    ("{{nope}}", "unknown placeholder 'nope'"),
    ("{{random_int:5:1}}", "random_int"),
    ("{{random_int:a:b}}", "random_int"),
    ("{{random_int:1}}", "random_int"),
    ("{{uuid:3}}", "uuid"),
])
def test_invalid_placeholders(s, fragment):
    with pytest.raises(ConfigError, match=fragment): validate_placeholders(make_api(headers={"X": s}))
```
(`make_api` is a test helper building an `ApiSpec` with defaults.)

- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_templates.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `src/loadtool/templates.py` per Interfaces.
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `git commit -am "feat: env var and placeholder validation"` (add new files first).

---

### Task 3: Run plan — rate split, VU sizing, connection mode, warnings

**Files:**
- Create: `src/loadtool/plan.py`
- Test: `tests/test_plan.py`

**Interfaces:**
- Consumes: `ApiFile`, `ApiSpec`, `ConfigError`.
- Produces (in `loadtool.plan`):
  ```python
  @dataclass(frozen=True)
  class ScenarioPlan:
      key: str                 # "api_0", "api_1", ... (k6 scenario + exec name)
      api: ApiSpec
      rate: int                # requests/sec for this API
      pre_allocated_vus: int
      max_vus: int
  @dataclass(frozen=True)
  class RunPlan:
      scenarios: tuple[ScenarioPlan, ...]
      total_rate: int
      duration_s: int
      connection: str          # "reuse" | "new"
      pod_header: str | None
      warnings: tuple[str, ...]
      def by_key(self, key: str) -> ScenarioPlan
  def build_run_plan(api_file: ApiFile, selected: Sequence[str], total_rate: int,
                     duration_s: int, connection_override: str | None = None,
                     vu_budget: int = 2000) -> RunPlan
  ```

Rules:
- Shares by largest-remainder on `total_rate * weight / sum(weights)`; ties broken by selection order; integer shares always sum to `total_rate`.
- Any share of 0 → `ConfigError` naming the API(s).
- `pre_allocated_vus = max(50, ceil(rate / 4))`; `max_vus = max(pre_allocated_vus, floor(vu_budget * rate / total_rate))`.
- Connection: `connection_override` if given; else all selected APIs must share one mode, else `ConfigError` ("k6 applies connection mode to the whole run; use --connection or make them match").
- Warnings: total_rate > 1000 → `"Total rate {n}/s is above the ~1000/s single-machine ceiling; check 'dropped' in the report."`; duration_s > 900 → `"Runs over 15 minutes produce large raw result files."`
- `selected` empty, unknown name, `total_rate < 1` → `ConfigError`.

- [ ] **Step 1: Write failing tests:**
```python
def test_equal_split_sums_exactly():
    p = build_run_plan(f3, ["a", "b", "c"], 1000, 120)
    assert [s.rate for s in p.scenarios] == [334, 333, 333]
    assert [s.key for s in p.scenarios] == ["api_0", "api_1", "api_2"]

def test_weighted_split():   # a weight 3, b weight 1
    assert [s.rate for s in build_run_plan(fw, ["a", "b"], 1000, 60).scenarios] == [750, 250]

def test_single_api_vus():
    s = build_run_plan(f1, ["a"], 1000, 60).scenarios[0]
    assert (s.rate, s.pre_allocated_vus, s.max_vus) == (1000, 250, 2000)

def test_small_rate_min_vus():
    s = build_run_plan(f1, ["a"], 20, 60).scenarios[0]
    assert (s.pre_allocated_vus, s.max_vus) == (50, 2000)

def test_share_of_zero_is_error():
    with pytest.raises(ConfigError, match="0/s"): build_run_plan(f5, list("abcde"), 3, 60)

def test_mixed_connection_modes_error_unless_override():   # a reuse, b new
    with pytest.raises(ConfigError, match="--connection"): build_run_plan(fm, ["a", "b"], 100, 60)
    assert build_run_plan(fm, ["a", "b"], 100, 60, connection_override="new").connection == "new"

def test_warnings():
    p = build_run_plan(f1, ["a"], 1500, 1000)
    assert any("1000/s" in w for w in p.warnings) and any("15 minutes" in w for w in p.warnings)
    assert build_run_plan(f1, ["a"], 1000, 900).warnings == ()

def test_bad_selection():
    for sel, rate in [([], 10), (["zzz"], 10), (["a"], 0)]:
        with pytest.raises(ConfigError): build_run_plan(f1, sel, rate, 60)
```
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_plan.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `src/loadtool/plan.py` per rules.
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `"feat: run plan with rate split and VU sizing"`.

---

### Task 4: k6 script generation

**Files:**
- Create: `src/loadtool/script.py`
- Test: `tests/test_script.py`

**Interfaces:**
- Consumes: `RunPlan`, `ScenarioPlan`.
- Produces: `def generate_script(plan: RunPlan) -> str` (in `loadtool.script`).

Script contract (tests and Task 5 depend on it):
- A line `export const options = <JSON>;` where the JSON is exactly:
  `{"discardResponseBodies": true, "noConnectionReuse": <bool>, "noVUConnectionReuse": <bool>, "scenarios": {<key>: {"executor": "constant-arrival-rate", "rate": <int>, "timeUnit": "1s", "duration": "<n>s", "preAllocatedVUs": <int>, "maxVUs": <int>, "exec": "<key>", "tags": {"api": "<name>"}}}}`
- A line `const APIS = <JSON>;` mapping key → `{name, method, url, headers, body, timeout_ms, pod_header}` with `${VAR}` and `{{...}}` left **unresolved**.
- One exported function per key (`export function api_0() { hit(APIS["api_0"]); }`).
- A custom metric `const ltReq = new Trend("lt_req", true);` and in `hit()`, after each request: `ltReq.add(res.timings.duration, {api, status: String(res.status), pod, err})` where `pod` = value of the pod header (case-insensitive lookup in `res.headers`) or `"(none)"` (tag omitted entirely when `pod_header` is null), `err` = `String(res.error_code)` when non-zero else `""`.
- Rendering at request time: `${VAR}` → `__ENV[VAR]`; `{{uuid}}` → v4 UUID (inline `Math.random`-based helper; no remote imports); `{{timestamp_ms}}` → `Date.now()`; `{{random_int:a:b}}` → integer in [a, b]. If a body **string value is exactly one placeholder**, `timestamp_ms`/`random_int` produce a JSON number; otherwise substitution is textual. Body sent as `JSON.stringify(body)` (omitted for null body); `timeout` param = `timeout_ms`.

- [ ] **Step 1: Write failing tests:**
```python
def options_of(js): return json.loads(re.search(r"^export const options = (.*);$", js, re.M).group(1))

def test_scenarios_match_plan():
    o = options_of(generate_script(plan_two_apis))   # rates 750/250, 120 s, reuse
    assert o["scenarios"]["api_0"] == {"executor": "constant-arrival-rate", "rate": 750, "timeUnit": "1s",
        "duration": "120s", "preAllocatedVUs": 188, "maxVUs": 1500, "exec": "api_0", "tags": {"api": "a"}}
    assert o["noConnectionReuse"] is False and o["noVUConnectionReuse"] is False
    assert o["discardResponseBodies"] is True

def test_new_connection_mode():
    o = options_of(generate_script(plan_new_conn))
    assert o["noConnectionReuse"] is True and o["noVUConnectionReuse"] is True

def test_secrets_not_resolved(monkeypatch):
    monkeypatch.setenv("TOKEN", "s3cr3t-value")
    js = generate_script(plan_with_header("Authorization", "Bearer ${TOKEN}"))
    assert "s3cr3t-value" not in js and "${TOKEN}" in js

def test_exec_functions_and_metric():
    js = generate_script(plan_two_apis)
    assert "export function api_0()" in js and "export function api_1()" in js
    assert 'new Trend("lt_req", true)' in js

@pytest.mark.skipif(shutil.which("k6") is None, reason="k6 not installed")
def test_k6_accepts_script(tmp_path):
    (tmp_path / "s.js").write_text(generate_script(plan_two_apis))
    r = subprocess.run(["k6", "inspect", str(tmp_path / "s.js")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
```
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_script.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `generate_script`. Keep the static JS (imports, `render`, `uuid`, `hit`) as a module-level template string; interpolate only the two JSON lines and the exec functions.
- [ ] **Step 4: Run** — Expected: PASS (the `k6 inspect` test skips until Task 6 installs k6; rerun it then).
- [ ] **Step 5: Commit** `"feat: k6 script generation"`.

---

### Task 5: Report — aggregation, thresholds, rendering

**Files:**
- Create: `src/loadtool/report.py`
- Test: `tests/test_report.py`, fixtures built in-test as gzipped JSON lines

**Interfaces:**
- Consumes: `RunPlan`, script contract from Task 4 (`lt_req` tags; scenario keys).
- Produces (in `loadtool.report`):
  ```python
  @dataclass
  class PodRow:  value: str; requests: int; share: float; p95: float | None; status_counts: dict[str, int]
  @dataclass
  class ApiReport:
      name: str; target_rate: int; achieved_rate: float; requests: int; dropped: int
      p50: float | None; p90: float | None; p95: float | None; p99: float | None; max: float | None
      status_counts: dict[str, int]      # "200": n, ...; status "0" excluded
      network_errors: dict[str, int]     # k6 error_code -> n
      errors: int; error_rate: float
      pods: list[PodRow] | None          # None when plan.pod_header is None; sorted by requests desc
  @dataclass
  class Report:
      apis: list[ApiReport]; total_rate: int; duration_s: float; connection: str
      pod_header: str | None; interrupted: bool
  def aggregate(raw_path: Path, plan: RunPlan, interrupted: bool = False) -> Report
  def evaluate_thresholds(report: Report, plan: RunPlan) -> list[str]
  def render(report: Report, breaches: list[str], console: Console) -> None
  def write_report_json(report: Report, breaches: list[str], path: Path) -> None
  ```

Rules:
- Read `raw_path` (gzip if it ends `.gz`) line by line; use only `{"type": "Point"}` lines with metric `lt_req` (group by `tags.api`) or `dropped_iterations` (map `tags.scenario` key → api via `plan.by_key`; sum `data.value`).
- Percentiles: nearest-rank over all `lt_req` values for that API (ms). None when no requests.
- Error per Global Constraints (uses the API's `expect_status`).
- `duration_s` = `plan.duration_s` unless interrupted, then span between first and last `lt_req` timestamp (min 1 s). `achieved_rate = requests / duration_s`.
- Thresholds (effective per API from `ApiSpec.thresholds`): breach messages exactly `"{api}: p95 {x:.0f}ms > {limit:.0f}ms"`, `"{api}: error rate {x:.2%} > {limit:.2%}"`, `"{api}: {n} requests dropped"` (dropped only checked when that API has thresholds set).
- `render`: header line with connection mode, total rate, duration, `INTERRUPTED` when set; a per-API table (target/achieved rate, requests, dropped in red if > 0, p50/p90/p95/p99/max or "-", error rate, status counts, network errors); a per-pod table per API when `pods` is not None (column titled with the header name); then warnings/breaches in red, or "All thresholds passed" in green when thresholds exist and none breached.

- [ ] **Step 1: Write failing tests** (helper `write_points(tmp_path, points) -> Path` writes a `.json.gz`):
```python
def test_basic_aggregation():
    # api "a" (key api_0), 120 s plan, 10 points: durations 1..10 ms; statuses 8x"200", 1x"500", 1x"0" with err "1211"
    r = aggregate(path, plan_a).apis[0]
    assert r.requests == 10 and (r.p50, r.p90, r.max) == (5, 9, 10)
    assert r.status_counts == {"200": 8, "500": 1} and r.network_errors == {"1211": 1}
    assert r.errors == 2 and r.error_rate == pytest.approx(0.2)
    assert r.achieved_rate == pytest.approx(10 / 120)

def test_dropped_mapped_by_scenario():
    # dropped_iterations points tags {"scenario": "api_0"} values 3 and 4
    assert aggregate(path, plan_a).apis[0].dropped == 7

def test_expect_status_overrides_error_rule():   # expect_status (201,), statuses 201, 200
    assert aggregate(path, plan_expect_201).apis[0].errors == 1

def test_pod_rows():   # pod_header set; pods "p1" x3 (lat 10,20,30), "p2" x1; one point without pod tag
    pods = aggregate(path, plan_pods).apis[0].pods
    assert [(p.value, p.requests) for p in pods] == [("p1", 3), ("p2", 1), ("(none)", 1)]
    assert pods[0].share == pytest.approx(0.6) and pods[0].p95 == 30

def test_target_down_all_network_errors():
    # 5 points, status "0", err "1212", no other statuses
    r = aggregate(path, plan_a).apis[0]
    assert r.error_rate == 1.0 and r.status_counts == {}
    render(aggregate(path, plan_a), [], Console(record=True, width=200))   # must not raise

def test_no_requests_at_all():
    r = aggregate(write_points(tmp_path, []), plan_a).apis[0]
    assert r.requests == 0 and r.p95 is None and r.error_rate == 0.0

def test_interrupted_uses_observed_span():   # points at t=0s and t=4s
    rep = aggregate(path, plan_a, interrupted=True)
    assert rep.interrupted and rep.duration_s == pytest.approx(4)

def test_thresholds():   # plan api thresholds p95_ms=5, error_rate=0.1; data p95=9ms, err 20%, dropped 2
    assert evaluate_thresholds(rep, plan) == [
        "a: p95 9ms > 5ms", "a: error rate 20.00% > 10.00%", "a: 2 requests dropped"]

def test_render_mentions_key_facts():
    c = Console(record=True, width=200); render(rep, ["a: 2 requests dropped"], c)
    out = c.export_text()
    assert "reuse" in out and "a: 2 requests dropped" in out and "x-pod-name" in out

def test_write_report_json(tmp_path):
    write_report_json(rep, [], tmp_path / "r.json")
    assert json.loads((tmp_path / "r.json").read_text())["apis"][0]["name"] == "a"
```
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_report.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `src/loadtool/report.py` per Interfaces and rules.
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `"feat: report aggregation, thresholds and rendering"`.

---

### Task 6: k6 runner and safety checks

**Files:**
- Create: `src/loadtool/runner.py`, `src/loadtool/safety.py`
- Test: `tests/test_runner.py`, `tests/test_safety.py`

**Interfaces:**
- Consumes: `RunPlan`.
- Produces (in `loadtool.runner`):
  ```python
  K6_MIN = (0, 49, 0)
  class K6Unavailable(Exception): ...   # message includes install instructions from Global Constraints
  def check_k6(exe: str = "k6") -> tuple[int, int, int]   # parses "k6 v0.52.0 (...)" / "k6 v1.2.3"
  @dataclass
  class K6Result:
      exit_code: int; interrupted: bool
      raw_path: Path; summary_path: Path; dashboard_path: Path
  def run_k6(script_path: Path, out_dir: Path, exe: str = "k6") -> K6Result
  ```
  `run_k6` runs `[exe, "run", "--summary-export", out_dir/"summary.json", "--out", f"json={out_dir/'raw.json.gz'}", script_path]` with env = `os.environ` + `K6_WEB_DASHBOARD=true`, `K6_WEB_DASHBOARD_EXPORT=<out_dir/dashboard.html>`, inheriting stdout/stderr so k6's live progress shows. On `KeyboardInterrupt`: send SIGINT to the child, wait up to 30 s (then kill), return `interrupted=True`.
- Produces (in `loadtool.safety`):
  ```python
  USER_CONFIG = Path.home() / ".config" / "loadtool" / "config.yaml"
  def load_user_blocked_hosts(path: Path = USER_CONFIG) -> list[str]   # [] if file missing; key "blocked_hosts"
  def blocked_targets(plan: RunPlan, patterns: Sequence[str]) -> list[str]   # hostnames matching any fnmatch pattern, sorted, unique
  def confirmation_text(plan: RunPlan) -> str
  ```
  `confirmation_text` lists distinct target hosts, one line per API `"{name:<20} {rate}/s × {duration}s = {rate*duration:,} requests"`, then `"Total: {total_rate}/s, {sum:,} requests"` and `"Connection: {mode}"`.

- [ ] **Step 1: Install k6** — `brew install k6`; verify `k6 version` prints ≥ v0.49. Rerun `.venv/bin/pytest tests/test_script.py -v` — Expected: `test_k6_accepts_script` now PASSES.
- [ ] **Step 2: Write failing tests.** Runner tests use a fake k6: an executable script in `tmp_path` that prints a version for `version`, and for `run` writes the three output files (paths parsed from its args/env) and exits with a code from `FAKE_EXIT` env (or sleeps 30 s when `FAKE_SLEEP` is set).
```python
def test_check_k6_versions(fake_k6):      # fake prints "k6 v0.52.0 (go1.22, darwin/arm64)"
    assert check_k6(fake_k6) == (0, 52, 0)
def test_check_k6_too_old(fake_k6_old):   # "k6 v0.45.1"
    with pytest.raises(K6Unavailable, match="0.49"): check_k6(fake_k6_old)
def test_check_k6_missing():
    with pytest.raises(K6Unavailable, match="brew install k6"): check_k6("/nonexistent/k6")
def test_run_k6_paths_and_exit(fake_k6, tmp_path):
    r = run_k6(script, tmp_path, exe=fake_k6)
    assert r.exit_code == 0 and not r.interrupted
    assert r.raw_path == tmp_path / "raw.json.gz" and r.raw_path.exists() and r.dashboard_path.exists()
def test_run_k6_interrupt(fake_k6, tmp_path, monkeypatch):
    # monkeypatch the child wait so the first call raises KeyboardInterrupt
    r = run_k6(script, tmp_path, exe=fake_k6)
    assert r.interrupted
```
```python
def test_blocked_targets():
    assert blocked_targets(plan_hosts(["api.prod.example.com", "dev.example.com"]),
                           ["*.prod.example.com"]) == ["api.prod.example.com"]
def test_user_blocked_hosts(tmp_path):
    assert load_user_blocked_hosts(tmp_path / "none.yaml") == []
    (tmp_path / "c.yaml").write_text("blocked_hosts: [prod.x]")
    assert load_user_blocked_hosts(tmp_path / "c.yaml") == ["prod.x"]
def test_confirmation_text():
    t = confirmation_text(plan_two_apis)       # 750/250, 120 s
    assert "750/s × 120s = 90,000 requests" in t and "Total: 1000/s, 120,000 requests" in t
```
- [ ] **Step 3: Run** `.venv/bin/pytest tests/test_runner.py tests/test_safety.py -v` — Expected: FAIL.
- [ ] **Step 4: Implement** both modules per Interfaces.
- [ ] **Step 5: Run** — Expected: PASS.
- [ ] **Step 6: Commit** `"feat: k6 runner and safety checks"`.

---

### Task 7: CLI orchestration and prompts

**Files:**
- Create: `src/loadtool/cli.py`
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: everything above.
- Produces: Typer `app` with command `run`:
  ```
  loadtool run API_FILE [--api NAME]... [--rate INT] [--duration TEXT]
               [--connection reuse|new] [--max-vus INT=2000] [--yes]
               [--allow-blocked-host] [--results-dir PATH=results] [--k6 PATH=k6]
  ```

Flow (in this order; any `ConfigError`/`K6Unavailable` → red message, exit 2):
1. `load_api_file`; for every API `validate_placeholders`; `missing_env(all apis, os.environ)` → error listing names.
2. Missing `--api` / `--rate` / `--duration` → prompt with questionary (checkbox of API names; rate default `1000`; duration default `2m`). If stdin is not a TTY and any is missing → exit 2 naming the missing flags.
3. `build_run_plan(..., parse_duration(duration), connection, max_vus)`.
4. Blocked hosts: `file.blocked_hosts + load_user_blocked_hosts()`; matches → exit 2 unless `--allow-blocked-host`.
5. `check_k6(--k6)`.
6. Print plan warnings (yellow) and `confirmation_text`; unless `--yes`, `typer.confirm("Proceed?", default=False)`; "no" → exit 0 with "Aborted".
7. Results dir `<results-dir>/<YYYYmmdd-HHMMSS>-<api names joined by "+", cut to 60 chars>`; write `script.js` and `apis.yaml` (= `ApiFile.source_text`, secrets still `${VAR}`).
8. `run_k6`; k6 exit ≠ 0 and not interrupted → render whatever aggregates (if raw file exists), exit 3.
9. `aggregate` → `evaluate_thresholds` → `render` → `write_report_json(results_dir/"report.json")`; print results folder path.
10. Exit 130 if interrupted, else 1 if breaches, else 0.

- [ ] **Step 1: Write failing tests** with `typer.testing.CliRunner`, a fake k6 (from Task 6's fixture, moved to `tests/conftest.py`) whose `run` writes a canned `raw.json.gz`:
```python
def test_happy_path_non_interactive(tmp_path, fake_k6):
    r = invoke(["run", api_file, "--api", "a", "--rate", "10", "--duration", "5s", "--yes",
                "--results-dir", tmp_path, "--k6", fake_k6])
    assert r.exit_code == 0
    d = only_subdir(tmp_path)
    assert (d / "script.js").exists() and (d / "report.json").exists()
    assert "${TOKEN}" in (d / "apis.yaml").read_text()

def test_missing_env_var_exit_2_before_k6(tmp_path, fake_k6_that_fails_if_run):
    r = invoke([...], env_without("TOKEN"))
    assert r.exit_code == 2 and "TOKEN" in r.output

def test_non_tty_missing_flags(tmp_path):
    r = invoke(["run", api_file, "--yes"])
    assert r.exit_code == 2 and "--api" in r.output and "--rate" in r.output

def test_blocked_host_refused_and_override(tmp_path, fake_k6):
    assert invoke([... prod file ...]).exit_code == 2
    assert invoke([... prod file ..., "--allow-blocked-host"]).exit_code == 0

def test_decline_confirmation(tmp_path, fake_k6):
    r = invoke([...without --yes...], input="n\n")
    assert r.exit_code == 0 and "Aborted" in r.output and not any(tmp_path.iterdir())

def test_threshold_breach_exit_1(tmp_path, fake_k6):   # canned data p95 above api threshold
    assert invoke([...]).exit_code == 1

def test_k6_failure_exit_3(tmp_path, fake_k6):          # FAKE_EXIT=107
    assert invoke([...]).exit_code == 3

def test_interrupted_exit_130(tmp_path, monkeypatch):   # monkeypatch run_k6 to return interrupted=True
    assert invoke([...]).exit_code == 130
```
(For the non-TTY test CliRunner's stdin is not a TTY; for the confirmation test, have the CLI treat `--api/--rate/--duration` as given so only `typer.confirm` reads input.)

- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_cli.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `src/loadtool/cli.py` per the flow.
- [ ] **Step 4: Run** full suite `.venv/bin/pytest -v` — Expected: PASS.
- [ ] **Step 5: Commit** `"feat: loadtool run CLI"`.

---

### Task 8: End-to-end test with real k6, example file, README

**Files:**
- Create: `tests/integration/test_e2e.py`, `examples/apis.example.yaml`, `README.md`
- Modify: `pyproject.toml` (register pytest marker `integration`)

**Interfaces:**
- Consumes: the `loadtool` CLI.

- [ ] **Step 1: Write the e2e tests** (marked `integration`, skipped when `shutil.which("k6")` is None). A fixture starts `http.server.ThreadingHTTPServer` on `127.0.0.1:0` in a thread: `GET /ok` → 200 with `X-Pod-Name` alternating `pod-a`/`pod-b`; `GET /fail` → 500. The API file uses `defaults.pod_header: x-pod-name`.
```python
def test_e2e_rate_and_pods(tmp_path, server):
    r = invoke(["run", f, "--api", "ok", "--rate", "20", "--duration", "3s", "--yes", "--results-dir", tmp_path])
    assert r.exit_code == 0, r.output
    rep = json.loads((only_subdir(tmp_path) / "report.json").read_text())["apis"][0]
    assert 50 <= rep["requests"] <= 70 and rep["dropped"] == 0
    shares = {p["value"]: p["share"] for p in rep["pods"]}
    assert set(shares) == {"pod-a", "pod-b"} and abs(shares["pod-a"] - 0.5) < 0.1
    assert (only_subdir(tmp_path) / "dashboard.html").exists()

def test_e2e_threshold_breach(tmp_path, server):   # api "fail" with thresholds {error_rate: 0.01}
    assert invoke([..."--api", "fail", "--rate", "10", "--duration", "2s"...]).exit_code == 1

def test_e2e_placeholders_unique(tmp_path, server):
    # POST /echo records each body's "reference_id" ({{uuid}}) and "n" ({{random_int:1:5}}) server-side
    # assert all reference_ids are distinct and every n is an int in 1..5
```
- [ ] **Step 2: Run** `.venv/bin/pytest tests/integration -v -m integration` — Expected: PASS (fix any real-k6 mismatches in Tasks 4–6 code, e.g. dashboard env flags or JSON output fields, rather than loosening assertions).
- [ ] **Step 3: Write** `examples/apis.example.yaml` — `base_url: https://dev-api.example.com`, `pod_header: x-pod-name`, `blocked_hosts: ["*.prod.*"]`, a `create_order` POST to `/v1.0/store/channel/vendor/order` with `Authorization: "Bearer ${VENDOR_TOKEN}"` and a body using `{{uuid}}` for `reference_id`, and a GET example. No real hosts or credentials.
- [ ] **Step 4: Write** `README.md`: install (`brew install k6`, venv + `pip install -e .`), API file reference (every key from Task 1, `${VAR}`, placeholders incl. the number-vs-string rule), `loadtool run` flags, reading the report (dropped requests, connection modes and when to use `new`, pod header and how to get one e.g. ingress-nginx upstream address header), exit codes.
- [ ] **Step 5: Run** full suite `.venv/bin/pytest -v` — Expected: all PASS.
- [ ] **Step 6: Commit** `"test: e2e with real k6; docs and example"`.
