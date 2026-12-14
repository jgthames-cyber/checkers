#!/usr/bin/env bash
# Runs a command with its output kept out of the public run log.
# Prints "ok", or on failure the exit code and the error lines only (no data).
# Secrets (feed names, logins) are masked by GitHub in anything that is printed.
log="${RUNNER_TEMP:-/tmp}/quiet-$$.log"
"$@" > "$log" 2>&1
rc=$?
if [ "$rc" -eq 0 ]; then
  echo "ok"
else
  echo "error (exit $rc)"
  grep -E '^(Traceback|  File "|[A-Za-z_.]*(Error|Exception|Exit)\b|state invalid)' "$log" | tail -15
fi
rm -f "$log"
exit "$rc"
