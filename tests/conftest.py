import os
import stat
import textwrap

import pytest

FAKE_K6 = r"""#!/bin/sh
# Fake k6 for tests. Behaviour controlled by env vars:
#   FAKE_VERSION, FAKE_RAW (file copied to the --out json= path), FAKE_EXIT,
#   FAKE_SLEEP (seconds; traps SIGINT and records it in FAKE_SIGNAL_FILE),
#   FAKE_IGNORE_INT (with FAKE_SLEEP: SIGINT is recorded but k6 keeps running),
#   FAKE_ARGS_FILE (records argv and dashboard env), FAKE_NO_DASHBOARD.
if [ "$1" = "version" ]; then
  echo "${FAKE_VERSION:-k6 v0.52.0 (go1.22, darwin/arm64)}"
  exit 0
fi
summary=""; raw=""
while [ $# -gt 0 ]; do
  case "$1" in
    --summary-export) summary="$2"; shift ;;
    --out) raw="${2#json=}"; shift ;;
  esac
  shift
done
if [ -n "$FAKE_ARGS_FILE" ]; then
  echo "summary=$summary raw=$raw dash=$K6_WEB_DASHBOARD port=$K6_WEB_DASHBOARD_PORT export=$K6_WEB_DASHBOARD_EXPORT host=$K6_WEB_DASHBOARD_HOST token=$LT_TEST_TOKEN" > "$FAKE_ARGS_FILE"
fi
if [ -n "$FAKE_SLEEP" ]; then
  trap 'echo SIGINT > "$FAKE_SIGNAL_FILE"; kill $! 2>/dev/null' INT
  sleep "$FAKE_SLEEP" &
  [ -n "$FAKE_READY_FILE" ] && touch "$FAKE_READY_FILE"
  if [ -n "$FAKE_IGNORE_INT" ]; then
    trap 'echo SIGINT > "$FAKE_SIGNAL_FILE"' INT
    while :; do wait $!; done
  fi
  wait $!
fi
echo '{}' > "$summary"
if [ -n "$FAKE_RAW" ]; then cp "$FAKE_RAW" "$raw"; else printf '' | gzip -c > "$raw"; fi
if [ -z "$FAKE_NO_DASHBOARD" ]; then echo '<html></html>' > "$K6_WEB_DASHBOARD_EXPORT"; fi
exit "${FAKE_EXIT:-0}"
"""


@pytest.fixture
def fake_k6(tmp_path_factory):
    d = tmp_path_factory.mktemp("bin")
    exe = d / "k6"
    exe.write_text(FAKE_K6)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe)
