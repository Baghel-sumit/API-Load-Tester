# Load Testing Tool — Working Notes

Running log of decisions and progress. Start Claude Code from this folder
(`cd ~/Documents/claude-chats/load-testing && claude`) so chat history stays
grouped here; resume with `claude --resume`.

## 2026-12-11
- Kicked off the load testing tool project.
- Decided: new standalone CLI (Python) that drives k6 at a constant arrival rate.
  Rate = total across selected APIs (weighted split); connection reuse by default with
  a "new connection per request" option; runs up to ~15 min; per-pod counts via an
  optional response header (services don't send one yet).
- Design approved: docs/specs/2026-12-11-api-load-tool-design.md
- Build plan (8 tasks): docs/superpowers/plans/2026-12-11-api-load-tool.md
