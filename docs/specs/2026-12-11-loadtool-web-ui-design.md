# loadtool Web UI — Design

Date: 2026-12-11
Status: Approved 2026-12-11
Builds on: `docs/specs/2026-12-11-api-load-tool-design.md` (the `loadtool run` CLI).
That design listed "a web UI" as a v1 non-goal; this adds it on top of the finished CLI.

## Intent

A local browser UI for `loadtool` so that load-testing is point-and-click instead of
hand-writing YAML and typing flags. The user asked for three things:

1. Keep a **collection of APIs** in the UI.
2. **Test several APIs together** in one run.
3. Make running a test **clean and simple**.

Later in the conversation they added:

4. **Import a Postman collection**; each import becomes a **new collection file**.

It is for whoever runs it on their own machine. There is **no login and no database**;
the UI works on the current state held in files (collections, `results/`) and in memory
(secret values).

## Goals

- `loadtool ui` starts a local server and opens a browser tab. One command, no other setup.
- Several collections, each a YAML file in a collections folder; a switcher picks the
  open one. Create a new (empty) collection from the UI.
- In the open collection: list APIs with checkboxes; add, edit, duplicate, delete an API;
  edit the collection's `defaults` (base_url, headers, thresholds, blocked_hosts,
  pod_header, connection). Saving writes the YAML file, so the CLI (`loadtool run`) and the
  UI always see the same collection.
- Tick any number of APIs in the open collection, set rate / duration / connection mode,
  and run them together (rate split by `weight`, exactly as the CLI does).
- Variables panel for every `${VAR}` the selected APIs use; values held in memory only.
- Import a Postman collection (v2.1 JSON), optionally with a Postman environment file,
  into a new collection file, with a preview of what will and won't come across.
- Runs tab: progress while running, Stop button, link to k6's live charts, the final
  report (same numbers as the CLI), and a list of past runs read from `results/`.

## Non-goals

- Login, users, permissions, sharing, hosted deployment.
- Any database. State is the collection files, the `results/` folder, and memory.
- Running two load tests at once (one machine's capacity would be split and both results
  muddied). One run at a time; Run is disabled while one is going.
- Selecting APIs across different collections in a single run (each collection has its
  own defaults/base_url/thresholds; a run uses the open collection only).
- Chained requests (login → token → next call), pre-request/test scripts. Same as the CLI.
- Non-JSON bodies (form-data, x-www-form-urlencoded, file upload, GraphQL, binary). The
  engine only sends JSON bodies; such Postman requests are skipped with a warning.
- Exporting back to Postman.

## Anti-goals

- **Secrets written to disk.** Token values typed into the UI, read from the shell, or
  taken from a Postman collection/environment must never be written to a collection
  file, the results folder, logs, or browser storage. Files keep `${VAR}` only.
- **Load-testing production by accident.** The UI must keep the CLI's protections: a
  confirm step showing target host(s) and total request count before anything is sent,
  and the `blocked_hosts` check (file + `~/.config/loadtool/config.yaml`).
- **Another web page triggering a load test.** A local server that can launch traffic is a
  target for cross-site requests from any site the user has open. It must not be
  triggerable by anything but the UI it served (see Security).
- **Silently mangling the user's YAML.** Saving from the UI must keep comments and key
  order in files the user hand-edited.
- **The UI reporting different numbers from the CLI.** It reuses the CLI's planning,
  script generation, k6 runner, and report aggregation; it does not reimplement them.

## Constraints

- Runs on the user's Mac (Python ≥ 3.10, k6 ≥ 0.49 already required by the CLI).
- Must work offline: no CDN assets; all JS/CSS shipped inside the package.
- Reuse existing modules: `config.load_api_file`, `templates` (placeholder + env checks),
  `plan.build_run_plan`, `safety` (blocked hosts, confirmation text), `script.generate_script`,
  `runner.run_k6`, `report.aggregate` / `evaluate_thresholds` / `write_report_json`.
- k6 already reads `${VAR}` from its process environment (`__ENV`), so UI variables reach
  k6 by being placed in the k6 subprocess's environment — never in the script or files.

## Approaches considered

1. **Local web page started from the CLI — chosen by the user.** `loadtool ui` runs a small
   Python web server inside the existing package and opens a browser tab. Reuses all
   existing code; easiest place to edit JSON bodies, tick many APIs, and show tables.
   Cost: some HTML/JS to maintain beside the Python.
2. **Terminal UI (e.g. Textual).** All-Python, no browser. Rejected: editing multi-line
   JSON bodies and reading wide report tables in a terminal works against "clean and simple".
3. **Desktop app (Electron/Tauri).** Postman-like feel. Rejected: a second codebase plus
   packaging — far too heavy for a single-user tool.

Layout: the user picked **A — sidebar collection + editor (Postman-style)** over a
single top-to-bottom page. Mockups: `.superpowers/brainstorm/*/content/layout*.html`.

## What the user decided

- Local web page, no login, no database.
- Layout A (below).
- Variable values come back after a restart via a "Load Postman environment" button (not
  saved by the UI).
- Postman import, and an import creates a **new collection file** (not merged into an
  existing one). This implies several collections with a switcher.

## Design

### Starting it

`loadtool ui [COLLECTIONS_DIR]` — *my call:* default `COLLECTIONS_DIR` is `./collections`,
created if missing. Every `*.yaml` / `*.yml` / `*.json` file in it is a collection.
Options: `--port` (default 8089; if taken, pick a free one), `--results-dir` (default
`results`, same as `run`), `--k6`, `--no-open`. Binds to `127.0.0.1` only. Prints the URL
(with its session key) and opens it in the default browser.

*My call:* the existing `apis.yaml` moves to `collections/pidge-backend.yaml` as part of
this work, so it shows up as the first collection.

### Screen (layout A)

```
┌ Run bar ───────────────────────────────────────────────────────────────┐
│ Rate [1000]/s  Duration [2m]  Connection [reuse ▾]   2 selected [▶ Run] │
├ Sidebar ──────────────────┬ Main ──────────────────────────────────────┤
│ Collection [pidge-backend▾]│ [Edit] [Runs]                              │
│ [+ API] [Import Postman]  │  Name   [rider_active_task]                 │
│ ☑ GET  rider_active_task  │  [GET▾] [/v1.0/rider/orders/active-task]    │
│ ☑ GET  rider_assigned     │  Headers  key │ value      [+]              │
│ ☐ POST create_order       │  Body (JSON)  [ ... ]                       │
│ ─ Variables (memory only) │  Weight [1] Timeout [10s] Expect [200]      │
│ RIDER_TOKEN  [••••••]     │  [Save] [Duplicate] [Delete]                │
│ VENDOR_TOKEN [missing]    │                                             │
│ ─ Collection settings     │                                             │
└───────────────────────────┴─────────────────────────────────────────────┘
```

**Collection switcher:** dropdown of collection files, plus "New collection" (asks for a
name, creates a file with empty `defaults` and an empty `apis` list). Switching with
unsaved edits asks to save or discard. Ticked APIs are per collection and reset on switch.

**API list:** method + name, checkbox to include in the next run. Select all / none.
Clicking a row opens it in the Edit tab. APIs that fail validation (bad JSON body,
unknown `{{placeholder}}`, missing url) show a warning marker and can't be ticked.

**Edit tab — an API:** name, method, URL (absolute, `/relative` to base_url, or
`${VAR}`-prefixed), headers (key/value rows), body (JSON text area, validated as you type;
hidden for GET/HEAD), weight, timeout, expect_status, per-API thresholds (p95_ms,
error_rate), per-API connection. A short help line lists the dynamic placeholders
(`{{uuid}}`, `{{timestamp_ms}}`, `{{random_int:MIN:MAX}}`) and `${VAR}`. Save validates
with the same rules as `config.load_api_file` (e.g. unique names) before writing.
Duplicate creates `<name>_copy`. Delete asks to confirm.

**Edit tab — collection settings:** the file's `defaults`: base_url, headers,
pod_header, blocked_hosts, thresholds, connection.

**Variables panel:** lists every `${VAR}` referenced by the ticked APIs and the
collection defaults (base_url, headers). Each value is seeded, in priority order, from:
a value typed in this session → a value from a Postman import or "Load Postman environment" this session → the shell
environment `loadtool ui` was started from. Values are masked with a reveal toggle.
Missing ones are red, and Run is disabled until every needed variable has a value.
Values live only in the server process's memory and vanish when it stops.

**Load Postman environment (user's choice):** a button in the Variables panel, available
on any collection, that takes a Postman environment `.json` and fills in every variable it
defines (names mapped to `${NAME}` the same way as on import), overwriting values from the
shell but not ones typed this session. Nothing is written to disk; the Postman file is the
place values persist between sessions. Variables in the file that the collection doesn't
use are ignored; the panel says how many were loaded.

**Run bar:** rate (total req/s, default 1000), duration (`90s`/`2m`/`1h`, default `2m`),
connection (`from file` / reuse / new), Run button showing how many APIs are ticked.
Clicking Run validates and plans (same steps 1–5 as `loadtool run`: load + placeholder
checks, `build_run_plan`, missing variables, blocked hosts, k6 present) and shows errors
inline. If valid, a confirm dialog shows `safety.confirmation_text(plan)` and any plan
warnings (rate > 1000/s, duration > 15 min). A target matching `blocked_hosts` shows the
CLI's error; the dialog offers an explicit "Run anyway" override that must be typed/clicked
deliberately (equivalent of `--allow-blocked-host`).

### Runs tab

**While running:** APIs, rate, target host(s), elapsed / total with a progress bar,
**Stop** button, and a link to k6's live web dashboard. *My call:* for UI runs the runner
sets `K6_WEB_DASHBOARD_PORT` to a free local port (instead of `-1`) so the dashboard is
live during the run, and still exports `dashboard.html` at the end. Stop sends one SIGINT
to k6, as Ctrl-C does in the CLI, so partial results are still aggregated and the report
is marked interrupted.

**After a run:** the report — per-API Target/s, Achieved/s, Dropped, p50/p90/p95/p99/max,
error %, status codes, network errors, per-pod table when present, threshold pass/breach,
the "achieved below target" warning — rendered from `report.json`. Links to the run's
`dashboard.html` and folder.

**Past runs:** a list built by reading `results/*/report.json` (newest first): time,
APIs, rate × duration, pass/breach/interrupted. Clicking one shows its report.

If the browser tab is closed or reloaded mid-run, the run keeps going; reopening the page
shows it in progress. Stopping the `loadtool ui` process (Ctrl-C) stops any run in
progress the same way as Stop.

### Postman import

**Input:** a Postman Collection v2.1 export (`*.postman_collection.json`); optionally a
Postman environment export. v2.0 is accepted if it parses the same way; v1 is rejected
with a message to re-export as v2.1.

**Preview dialog:** every request with a checkbox, its mapped name, method and URL, and
per-request warnings; a summary of skipped items and ignored scripts; the new collection's
file name (defaults to the Postman collection name, slugified; must not overwrite an
existing file). Import writes the new file and switches to it.

**Mapping:**

| Postman | loadtool |
|---|---|
| Folders (nested) | Flattened; name = `folder_subfolder_request`, slugified to `[a-z0-9_]`, de-duplicated with `_2`, `_3` |
| `request.method` | `method` (unsupported methods such as OPTIONS → skipped with warning) |
| `request.url.raw` | `url` |
| `{{name}}` collection/environment variable | `${NAME}` (upper-cased, non-alphanumerics → `_`); value goes to the Variables panel in memory, never to the file |
| Shared URL prefix variable (e.g. every URL starts `{{baseUrl}}`) | `defaults.base_url: "${BASEURL}"`, URLs made relative |
| `{{$guid}}` / `{{$randomUUID}}` | `{{uuid}}` |
| `{{$timestamp}}` (seconds) | needs a seconds placeholder — see "Left to the builder" |
| `{{$randomInt}}` | `{{random_int:0:1000}}` (Postman's range) |
| Other `{{$random…}}` dynamic values | replaced by `{{uuid}}`, with a warning naming the request and field |
| `request.header` (non-disabled) | `headers` |
| Auth: bearer | `Authorization: Bearer ${…}`; inherited auth from collection/folder applied too |
| Auth: apikey (header) | that header; apikey in query → appended to URL |
| Auth: basic / other types | skipped auth with a warning |
| Body `raw` with JSON (language json or parses as JSON, after variable substitution) | `body` |
| Body `raw` non-JSON, `urlencoded`, `formdata`, `file`, `graphql` | request skipped with warning |
| Pre-request / test scripts (collection, folder or request level) | ignored with a warning (count shown) |
| Query params | kept in the URL |

Imported collections get no thresholds or blocked_hosts of their own; the user's
`~/.config/loadtool/config.yaml` blocked hosts still apply.

### Security (local server)

- Bind `127.0.0.1` only.
- A random session key generated at start, included in the URL opened in the browser.
  Every API call must carry it (cookie set on first load + header on each request);
  requests without it get 403.
- Reject requests whose `Host` header isn't `127.0.0.1:<port>` / `localhost:<port>`
  (DNS-rebinding), and state-changing requests whose `Origin` doesn't match.
- Variable values are never sent back to the browser unless the user clicks reveal;
  never logged.
- *My call (from builder check):* k6 fills in `${VAR}` at request time and by default
  records each request's real URL as a `url` tag in `raw.json.gz`, so a token in a URL
  (e.g. imported apikey-in-query, or `${BASEURL}`) would land on disk. The generated
  script sets k6's `systemTags` to exclude `url` (the report doesn't use it; requests are
  already tagged with the API `name`). This applies to CLI runs too, and the README notes it.

### Saving YAML

*My call:* round-trip with `ruamel.yaml` so comments, key order and quoting in files are
preserved; only the changed API / defaults block is rewritten. Writes go to a temp file,
then rename. If the file changed on disk since the UI loaded it (edited in an editor), the
save warns and offers reload or overwrite.

*My call (from builder check):* validation becomes per-API.
- `config.py` gains a tolerant loader used by the UI: it parses `defaults` and each API
  separately and returns the valid `ApiSpec`s plus a list of per-API errors, instead of
  raising on the first bad one. An empty `apis: []` is allowed by this loader. The strict
  `load_api_file` used by `loadtool run` keeps its current behaviour and tests.
- A save validates the part being saved (that API, or `defaults`) plus file-level rules
  (unique names). Another API that is already broken in the file doesn't block the save; it
  stays marked broken. So "New collection" can create `apis: []`, and deleting the last API
  is allowed.
- Planning a run uses only the ticked (valid) APIs, so the CLI's run-time checks are
  unchanged.

### Tech choices (my calls)

- Server: FastAPI + uvicorn (new runtime deps, plus `ruamel.yaml`). JSON endpoints for
  collections, variables, import, run, stop, run status, results. The browser polls run
  status every second while a run is going.
- Front end: one HTML page, plain JS and CSS, no build step, shipped as package data.
- The run executes in a background thread in the server process. `runner.run_k6` needs a
  small change so the server can stop k6 from another thread (today stop is driven only by
  KeyboardInterrupt in the main thread) and to accept extra environment (variables, live
  dashboard port).
- The CLI's run steps (validate → plan → env → blocked hosts → k6 check → results dir →
  script → run → report) are pulled into a shared function used by both `loadtool run`
  and the UI, so the two can't drift.

## Left to the builder

- Exact visual styling (clean, light/dark following the OS), keyboard shortcuts.
- How `{{$timestamp}}` (Postman, seconds) is mapped: either add a `{{timestamp_s}}`
  placeholder to the engine (small, preferred) or map to `{{timestamp_ms}}` with a warning.
- Whether "Duplicate" and multi-select delete exist beyond single-API delete.
- Endpoint shapes and module layout under `src/loadtool/ui/`.
- Test approach (API-level tests with FastAPI's test client; import mapping tests from
  sample Postman files; one e2e run against the existing local mock server).
