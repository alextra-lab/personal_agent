#!/usr/bin/env bash
# PreToolUse hook: guard psql in the Postgres containers (FRE-867, FRE-1926).
#
# FRE-1926 changed what this hook does. It no longer auto-allows anything for the PRODUCTION container
# (cloud-sim-postgres). prod_substrate_guard.py denies SQL text there (-c, --command, a pipe, a heredoc,
# a here-string, `-f`, an interactive session) and gives "ask" for one exact command line only: one
# `docker exec ... psql [-U -d] < FILE` where FILE is a plain .sql file that git tracks under
# docker/postgres/ and that equals its blob in HEAD. The same module denies cypher-shell, a graph load
# and an HTTP query in the production Neo4j container (cloud-sim-neo4j), with no ask form. Production reads go through scripts/diag/seshat-diag pg '<query>'. The
# FRE-867 read-only shape check below stays for the EVAL container only (cloud-sim-postgres-eval, FRE-1706):
# it holds no production data. Test-stack containers never reach this hook's decision: no rule or
# decision names them, and the bare `Bash` allow rule in settings.json runs them.
#
# Fail mode, per path. The dispatch policy stays `open`: a missing script must not block every Bash
# call, and a `closed` policy would do exactly that. A payload that is not JSON, or a command that bash
# itself cannot parse, says nothing (exit 0): there is nothing to guard. An unexpected error in the guard
# never exits non-zero. It asks when the raw text names cloud-sim-postgres and psql, and says nothing
# otherwise. A hook that exits 1 is a non-blocking error in Claude Code, so a crash fails open and loud
# (stderr); only exit 2 blocks.
#
# The text below is the FRE-867 rationale. Read it as the reason for the eval-container check.
#
# Why this exists. Worker seats do substrate diagnosis constantly, and every one of those
# queries hits the `Bash(docker exec:*)` ask-rule and stops the seat dead on a permission
# dialog nobody is watching. Measured cost so far: three stalls, ~17.5 seat-hours, every one
# of them a SELECT.
#
# Why a hook and not an allow-rule. Permission rules prefix-match the command string, so the
# narrowest expressible rule is per-CONTAINER ("docker exec cloud-sim-postgres psql:*") — which
# would also authorize DROP/UPDATE against production Postgres with no prompt. The boundary
# that matters here is the SHAPE of the statement, not the container, and only a hook can read
# it. Test-stack containers keep their existing blanket allow-rules; this covers the rest.
#
# Contract: emit an `allow` decision ONLY when every segment of the command is provably
# read-only. Anything else prints nothing and exits 0, which falls through to the normal
# permission flow (i.e. the seat prompts exactly as it does today). Registered with the `open`
# dispatch policy for the same reason: a missing script must degrade to prompting, never to
# allowing.
#
# The decider lives in allow-readonly-psql.py, NOT in a heredoc here. It used to be carried as
# `decider=$(cat <<'PY' ... PY)` and handed to `python3 -c`; bash 3.2 (still /bin/bash on macOS)
# scans a command-substitution body before honouring the quoted heredoc delimiter, so the
# program's own backticks and apostrophes became shell syntax and the hook failed to parse
# entirely — which the dispatcher then reported on EVERY Bash call. See that file's header.
#
# exec, so the decider inherits this process's stdin: the hook payload arrives there, and a
# heredoc would have consumed it (leaving a guard that declines everything while looking fine).
set -uo pipefail

exec python3 "$(dirname "$0")/allow-readonly-psql.py"
