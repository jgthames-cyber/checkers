#!/usr/bin/env bash
# One full watchdog check: fast Sleeper pass (phone pages) + full pass (feed report).
# Called once per check by the workflow loop. Never exits non-zero for a check failure:
# failures are reported to the feed as "fantasy ERROR" by relay.py.
set -u
# Public repo: never write reports to the run page summary.
unset GITHUB_STEP_SUMMARY

# Pass 1: fast Sleeper-only check (no Fantasy Footballers login), so urgent
# inactive/Out starters reach the phone even if the browser check hangs later.
# It must not change the daily dedup file, so pass 2 reports normally.
if [ -f .alert_state.json ]; then cp .alert_state.json /tmp/alert_state.bak; else rm -f /tmp/alert_state.bak; fi
rc1=0
ALWAYS_NOTIFY=false env -u FF_USERNAME -u FF_PASSWORD -u FF_STORAGE_STATE_B64 \
  timeout 180 python monitor.py > sleeper.txt 2>&1 || rc1=$?
if [ -f /tmp/alert_state.bak ]; then cp /tmp/alert_state.bak .alert_state.json; else rm -f .alert_state.json; fi
o1=success; [ "$rc1" -eq 0 ] || o1=failure
OUTCOME=$o1 RELAY_MODE=phone REPORT_FILE=sleeper.txt python relay.py || true

# Pass 2: full check including the Fantasy Footballers lineup optimizer.
rc2=0
ALWAYS_NOTIFY="${PASS2_ALWAYS_NOTIFY:-false}" timeout 300 python monitor.py > report.txt 2>&1 || rc2=$?
o2=success; [ "$rc2" -eq 0 ] || o2=failure
OUTCOME=$o2 OTHER_OUTCOME=$o1 RELAY_MODE=feed REPORT_FILE=report.txt python relay.py || true
exit 0
