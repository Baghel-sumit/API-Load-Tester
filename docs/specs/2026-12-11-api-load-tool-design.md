# API Load Testing Tool — Design

Date: 2026-12-11
Status: Draft, awaiting approval

## Intent

A command-line tool that fires a fixed rate of HTTP requests (target: 1000
requests per second) at a list of APIs for a set duration, and reports how
the service held up. The user wants it to understand how the load balancer
and the Kubernetes pods behind it behave under that load.

The user provides: the list of APIs, each with method, URL, headers and
request payload. The tool asks for: requests per second and duration. Then it
runs and reports.

Existing prior art: a Locust suite at
`~/Documents/pidge-api-automation/loadtest_locust/` (order create, rider
flows). This tool does not replace it; it is a separate, simpler "hit these
endpoints at N/sec" tool.

## Goals

- Hold a steady total request rate (e.g. 1000/sec, split across the
  selected APIs) for a user-chosen duration,
  **regardless of how slow responses get** (open-loop / constant arrival
  rate). Slow responses must not quietly lower the rate.
- APIs defined in a file the user writes once and reuses.
- Interactive prompts for rate, duration and which APIs to hit; the same
  values also accepted as flags so it can run unattended (e.g. CI).
- A clear report per API: achieved rate, latency percentiles, errors by
  status code, and requests the tool failed to send.
- If responses carry a pod-identifying header, count requests per pod, so
  the user can see how the load balancer spread the traffic.

## Non-goals (v1)

- Chained flows (login → use token → next call). Each request is
  independent. Tokens are supplied as static headers.
- Distributed load from multiple machines. 1000/sec from one machine is the
  ceiling we design for.
- Reading Kubernetes directly (`kubectl`, metrics server, HPA events). Pod
  visibility comes only from a response header in v1.
- A web UI.

## Anti-goals

- **Silently under-delivering load.** If the tool cannot sustain the asked
  rate, it must say so loudly (dropped requests, achieved vs. target rate).
  A report that says "1000/sec" when only 600/sec went out is a failure.
- **Accidentally load-testing production.** A run must show the target
  hosts and total request count and ask for confirmation first.
- **Secrets committed in API files.** Tokens come from environment
  variables, not literal values in the file.

## Constraints

- Runs on the user's Mac; should also run in CI (Linux).
- Team works in Python.
- Load generation by k6 (chosen approach, below); k6 must be installed
  (`brew install k6` / package on CI).

## Approaches considered

1. **Python CLI driving k6 — chosen.** Python handles the API file, prompts,
   and report; k6 generates the load using its `constant-arrival-rate`
   executor, built exactly for "N per second for T" and comfortable at
   1000/sec on one machine. Trade-off: extra install (k6); generated test
   scripts are JavaScript, but the user never edits them.
2. **Extend the existing Locust suite.** All Python, reuses login helpers.
   Rejected: Locust waits for each reply before the next request by default,
   so it slows down with the server (hiding the overload we want to see),
   and 1000/sec needs multiple worker processes and tuning.
3. **Custom Python asyncio tool.** Full control, no extra install. Rejected:
   most work, and 1000/sec over HTTPS is near a single Python process's
   limit, so results could reflect the tool's limits rather than the
   server's.

User picked option 1.

## Design

### API file (`apis.yaml`)

```yaml
defaults:
  base_url: https://dev-api.example.com
  headers:
    Content-Type: application/json
  pod_header: x-pod-name        # optional; response header naming the pod

apis:
  - name: create_order
    method: POST
    url: /v1.0/store/channel/vendor/order     # joined to base_url if relative
    headers:
      Authorization: "Bearer ${VENDOR_TOKEN}"  # env var substitution
    body:
      reference_id: "{{uuid}}"                 # fresh value per request
      created_at: "{{timestamp_ms}}"
      # ... rest of the payload as JSON-like YAML

  - name: rider_assigned
    method: GET
    url: /v1.0/rider/orders/assigned-v2
    headers:
      Authorization: "${RIDER_TOKEN}"
```

- `${VAR}` — replaced from environment variables at start; missing var is an
  error before any request is sent.
- `{{...}}` placeholders — evaluated **per request** inside k6, so payloads
  that must be unique (e.g. order `reference_id`) don't collide. v1 set:
  `{{uuid}}`, `{{timestamp_ms}}`, `{{random_int:MIN:MAX}}`.
- Accept JSON as well as YAML (same structure).
- Body may also be given as `body_file: payloads/create_order.json`.

### Running

```
$ loadtool run apis.yaml
? Which APIs?        [x] create_order  [ ] rider_assigned
? Requests/second:   1000
? Duration:          2m

Target: https://dev-api.example.com
  create_order    1000/s × 120s = 120,000 requests
Total: 1000/s, 120,000 requests
Proceed? [y/N]
```

Flags for unattended use: `--api create_order --rate 1000 --duration 2m --yes`.

**Rate semantics (user decision):** the rate is the **total** across all
selected APIs, split between them. By default the split is equal (4 APIs at
1000/s → 250/s each); an optional per-API `weight` (default 1) changes the
share. Each API's share becomes its own k6 scenario rate. The confirmation
screen lists each API's share and the total. Rates above 1000/s total are
allowed but warned about (single-machine ceiling).

**Connection mode (user decision):** `connection: reuse | new` per API or in
defaults, default `reuse`, also settable as a `--connection` flag.
- `reuse` — k6 default keep-alive. Fast; easily sustains 1000/s.
- `new` — no connection reuse (k6 `noConnectionReuse` / `noVUConnectionReuse`),
  so each request is a fresh TCP+TLS connection, mimicking many separate
  clients. Use it to see how a connection-based (L4) load balancer spreads
  real clients. At 1000/s this is ~1000 TLS handshakes/sec from one
  machine; the report's dropped-requests and achieved-rate figures show if
  the tool itself became the bottleneck.
The report header states which mode was used.

**Duration (user decision):** typical runs are up to ~15 minutes. Durations
over 15 minutes are allowed but warned about (raw-data size). Soak tests of
an hour or more are a non-goal for v1.

### Load generation

- Python generates a k6 script into the run's output folder: one k6
  scenario per API, executor `constant-arrival-rate`, `rate` = requests/sec,
  `timeUnit: 1s`, `duration` as given.
- Virtual users: `preAllocatedVUs` sized from the rate (start ~rate/4,
  min 50), `maxVUs` capped (default 2000, overridable). If k6 runs out of
  VUs because responses are slow, it records `dropped_iterations`; the
  report surfaces that prominently (anti-goal 1).
- Request timeout default 30s, overridable per API.
- Python runs `k6 run --summary-export ... --out json=...`, streams k6's
  live progress to the terminal, and parses results after.

### Report

Printed to terminal and saved under `results/<timestamp>-<api names>/`:

Per API:
- Target vs. achieved requests/sec; **dropped requests** (red if > 0)
- Latency p50 / p90 / p95 / p99 / max
- Count by HTTP status code; network errors (timeouts, connection
  refused/reset) counted separately
- If `pod_header` is set: requests per header value, with each value's
  share, its own p95 latency and status-code counts — shows uneven spread
  or one bad pod. Values are grouped as-is (pod name or upstream IP:port);
  the report labels the column with the header name rather than assuming
  pod names. Requests missing the header are counted as "(none)".

Per-pod numbers can't come from k6's end-of-run summary (pod names aren't
known in advance), so Python computes them from k6's raw per-request
output after the run. Given the ≤15-minute typical duration (~1M requests),
a single post-run pass in Python is sufficient. The builder may slim the
raw output (e.g. a custom k6 output with only the fields the report needs)
if the default JSON output proves too large.

**Pod header status (user):** the target services are not known to send a
pod-identifying header today. v1 builds and tests the per-pod feature
against a mock server that sets one; using it on real services needs the
header added in the service or ingress (e.g. ingress-nginx can add the
upstream address). That setup is outside this tool.

Files saved: generated k6 script, k6 summary JSON, raw results, the
resolved config (secrets redacted), and k6's built-in HTML dashboard export
(latency/rate over time) for charts at no extra build cost.

### Pass/fail (optional)

Per API or in defaults: `thresholds: { p95_ms: 500, error_rate: 0.01 }`.
If set, the tool exits non-zero when breached, so CI can fail the build.
Dropped requests > 0 also count as a failure when thresholds are set.

### Safety

- Confirmation prompt (skipped only with `--yes`).
- Optional `blocked_hosts` list in a user config; a target matching it is
  refused unless `--allow-blocked-host` is passed. *(My call.)*

### Tech

- Python 3.10+, packaged as a CLI (`loadtool`). Libraries: Typer (CLI),
  questionary (prompts), PyYAML, Rich (terminal tables).
- k6 ≥ 0.49 (for HTML dashboard export). Tool checks k6 is installed and
  prints install instructions if not.
- Code lives in this folder (`~/Documents/claude-chats/load-testing`).
- Tests: unit tests for config parsing, placeholder/env substitution,
  script generation, and report parsing (using captured k6 output); one
  integration test against a local mock HTTP server at low rate.

## Settled by Claude after review (user may override)

- Secrets: resolved `${VAR}` values are passed to k6 via environment
  variables (`__ENV`), never written into the saved generated script.
- `{{...}}` placeholders work in URLs and header values as well as bodies.
- "Error" for thresholds = HTTP status ≥ 400 or a network error (timeout,
  connection refused/reset). Per-API `expect_status` can override (e.g.
  `[200, 201]`).
- `blocked_hosts` lives in the API file's `defaults` (so it travels into
  CI) and may also be set in `~/.config/loadtool/config.yaml`; both lists
  apply.
- `maxVUs` cap applies per scenario, sized from that API's share of the
  rate; the default overall budget is 2000 VUs split by share.

## Left to the builder

- Exact k6 script structure and how placeholders are compiled into JS.
- VU sizing heuristics beyond the defaults above.
- Terminal layout details of the report.
- How results folders are named beyond timestamp + API names.
