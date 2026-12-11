# loadtool UI — Import from cURL (short design)

Date: 2026-12-11
Status: Approved 2026-12-11
Builds on: `docs/specs/2026-12-11-loadtool-web-ui-design.md`

## Intent

Paste a curl command (Chrome/Firefox "Copy as cURL", or one from a teammate) and get an API in the open
collection without retyping it. Pasted curls nearly always carry a real token or cookie, so the
web UI design's anti-goal applies unchanged: **secret values never reach the collection file, results,
logs, browser storage, or any response except reveal.**

## Approaches

1. **Server-side parser + "Import cURL" dialog that pre-fills the editor — chosen.** Python parses the
   command (shlex-based), reuses the Postman import's secret rule, returns an API mapping; the page opens
   it in the editor as a new unsaved API and the user presses Save (normal validation, conflict handling).
2. Parse in the browser (JS). Rejected: secret values would sit in page JS longer, and the secret rule
   would be duplicated outside Python.
3. Save straight to the file from the dialog. Rejected: skips the review step and the editor's checks.

## Design (user-approved)

- **Button** "Import cURL" next to "Import Postman". Dialog: textarea → Preview → shows method, URL,
  headers (secret values already shown as `${VAR}`), warnings, editable name → **Add to collection**
  opens the editor pre-filled (unsaved); **Save** writes it. Requires an open collection.
- **Destination:** the open collection (one request, not a new file).
- **Understood:** URL (positional or `--url`), `-X/--request`, `-H/--header`, `-I/--head`,
  `-d/--data/--data-raw/--data-binary/--data-ascii`, `--json`, `-G/--get` (data → query string),
  `-b/--cookie` (→ `Cookie` header), `-A/--user-agent`, `-e/--referer`, `\` line continuations, Chrome's
  `$'…'` quoting. Method defaults: POST when there's data (and no `-G`), else GET.
- **Skipped with a warning (request not importable):** `-F/--form`, `--data-urlencode`, `@file` data,
  non-JSON bodies, more than one URL. `-u/--user` (basic auth): imported without auth, with a warning.
- **Ignored, listed in warnings:** `--compressed`, `-k/--insecure`, `-L/--location`, `-s/-S/-v/-i`,
  `--http1.1/--http2`, and value-taking options like `-m/--max-time`, `--connect-timeout`, `-o`,
  `-w`, `--retry`, `-x/--proxy`, `-c/--cookie-jar`, `--resolve`. Unknown options → "ignored" warning.
- **Secrets:** same rule as Postman import — values of headers whose name matches
  `authorization|token|api[-_]?key|secret|cookie` (case-insensitive) and of such query params become
  variables (`AUTH_TOKEN`, `AUTH_TOKEN_2`, …), held in memory via `Variables.set_imported`.
  *Builder's call made here:* a new name must not collide with a variable the collection already
  references or the session already holds with a different value; the same value reuses its name.
- **base_url:** if the URL starts with the collection's `defaults.base_url`, it is made relative.
- **Name:** from the URL path — drop version segments (`v1`, `v1.0`) and numeric ids, take the last
  three segments, slug with `_` (`/v1.0/rider/orders/active-task` → `rider_orders_active_task`);
  `request` if empty; `_2`, `_3` if the collection already has that name.

## Non-goals

Multiple curls in one paste; form/file bodies; basic auth; Windows `cmd` "Copy as cURL" (`^` escapes);
literal secrets inside JSON bodies (same as Postman import).
