#!/usr/bin/env bash
# Entrypoint of the `hindsight` service (FRE-1856, AC8). The server writes its log to stdout only, and the shipper
# reads files. `exec` keeps the server as PID 1 (it gets SIGTERM from `docker stop`), and the process
# substitution hands its stdout and stderr to log-rotate.py, which copies them to stdout and to a rotating file.
# If the rotator cannot write the file, it still copies to stdout.
set -euo pipefail
exec /app/start-all.sh > >(exec /app/api/.venv/bin/python /opt/hindsight/log-rotate.py /var/log/hindsight/hindsight.log) 2>&1
