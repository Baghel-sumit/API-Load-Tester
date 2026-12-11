# Load Testing Tool — Working Notes

Running log of decisions and progress. Start Claude Code from this folder
(`cd ~/Documents/claude-chats/load-testing && claude`) so chat history stays
grouped here; resume with `claude --resume`.

## 2026-12-11
- Kicked off the load testing tool project.
- Existing prior art: Locust suite at `~/Documents/pidge-api-automation/loadtest_locust/`
  (order create, order update, rider flows; run via `run_locust.sh`,
  `run_headless_locust.sh`, `run_headless_ci_locust.sh`).
- Open question: what should the tool find or catch that the current Locust scripts don't?
- Decided: new standalone CLI (Python) that drives k6 at a constant arrival rate.
  Rate = total across selected APIs (weighted split); connection reuse by default with
  a "new connection per request" option; runs up to ~15 min; per-pod counts via an
  optional response header (services don't send one yet).
- Design approved: docs/specs/2026-12-11-api-load-tool-design.md
- Build plan (8 tasks): docs/superpowers/plans/2026-12-11-api-load-tool.md
