#!/usr/bin/env bash
# Entrypoint of the `hindsight` service (FRE-1856, AC8). The server writes its log to stdout only, and the shipper
# reads files. This script runs /app/start-all.sh with its stdout and stderr sent to log-rotate.py, which copies
# them to stdout and to a rotating file. If the rotator cannot write the file, it still copies to stdout.
#
# This shell is PID 1. It does not `exec` the server, because an `exec` with a process substitution ends the
# container when the server ends, and the rotator may not have read the last lines yet (the lines of a crashing
# start are the ones that matter). Instead:
#   - the server writes into a FIFO, and the rotator reads it, so the rotator sees EOF when the server and its
#     children have closed their output;
#   - SIGTERM and SIGINT go to the server only. start-all.sh traps them and drains for up to 60 s (the service
#     has stop_grace_period 75s). The rotator keeps reading all that time;
#   - after the server ends this script waits for the rotator to reach EOF (at most 10 s, in case a child of the
#     server keeps the pipe open), and then exits with the status of the server.
set -uo pipefail

START=/app/start-all.sh
PYTHON=/app/api/.venv/bin/python
ROTATE=/opt/hindsight/log-rotate.py
LOG=/var/log/hindsight/hindsight.log

fifo_dir="$(mktemp -d)"
fifo="$fifo_dir/log.fifo"
mkfifo "$fifo"

"$PYTHON" "$ROTATE" "$LOG" <"$fifo" &
rotator=$!
"$START" >"$fifo" 2>&1 &
server=$!

# A trapped signal ends `wait`, so the loop below waits again until the server is gone.
trap 'kill -TERM "$server" 2>/dev/null' TERM INT

while :; do
  wait "$server" 2>/dev/null
  status=$?
  # A trapped signal ends `wait` while the server still runs: wait again.
  kill -0 "$server" 2>/dev/null || break
done
# If a signal ended the last `wait` just as the server exited, the status is still to be read. A second wait on a
# child that is already reaped answers 127: then the first status stands.
wait "$server" 2>/dev/null
again=$?
[ "$again" -eq 127 ] || status=$again

for _ in $(seq 1 100); do
  kill -0 "$rotator" 2>/dev/null || break
  sleep 0.1
done
if kill -0 "$rotator" 2>/dev/null; then
  kill -TERM "$rotator" 2>/dev/null
fi
wait "$rotator" 2>/dev/null
rm -f "$fifo"
rmdir "$fifo_dir" 2>/dev/null
exit "$status"
