# Read-only diagnostics (FRE-1490)

Use `scripts/diag/seshat-diag` for every diagnostic read of the live Postgres or Neo4j. Do not run
`docker exec ... psql` or `cypher-shell` against a production container by hand.

```bash
/opt/seshat/scripts/diag/seshat-diag pg    'select count(*) from sessions'
/opt/seshat/scripts/diag/seshat-diag neo4j 'MATCH (n) RETURN count(n)'
```

Engines: `pg` and `neo4j` (production containers), `pg-test` and `neo4j-test` (the test stack, where
you may try a new query shape first).

## What the wrapper accepts

Exactly two arguments: the engine and one query. There is no flag, no environment switch and no
second statement.

| Rejected | Why |
|----------|-----|
| Any other argument count, an unknown engine | The user, the database and the access mode are not arguments. |
| A query that starts with `-` | It would read as an option. Start with `SELECT`, `WITH`, `MATCH`, `CALL`. |
| A query that starts with `\` (SQL) | `psql` reads a meta-command at the first character of a `-c` value. `\!` runs a shell. |
| A line that starts with `:` (Cypher) | `cypher-shell` command prefix. |
| Cypher that holds `apoc`, `load csv` (any whitespace), `dbms.` (any case), any comment (`//`, `/*`), any backtick or any backslash-u escape | The server's read mode does not stop these. See the Neo4j section. |
| A `;` that is not the last character | One statement only. See the next section. |

A query with a `;` inside a string literal is rejected too. Use `chr(59)` or write the query without it.

## Why a wrapper and not a permission rule

A permission rule matches a prefix of the command line. `psql -U a -U b` connects as `b`, and `-c '\! id'`
runs a shell in the container. `cypher-shell --access-mode read --access-mode write` writes. No prefix
can pin the principal, so the wrapper builds the argument vector itself, with a fixed user
(`seshat_diag_ro`), a fixed database, `--access-mode read` and a scrubbed environment. The one rule in
`.claude/settings.json` names the copy of the wrapper in the production tree
(`/opt/seshat/scripts/diag/seshat-diag`), because a file in a worktree can be edited by the session
that runs it.

## What blocks what (Postgres)

| Attempt | Blocked by the role | Blocked only by the wrapper |
|---------|:---:|:---:|
| `INSERT`, `UPDATE`, `DELETE`, `TRUNCATE`, `DROP`, `CREATE TABLE` | yes (no privilege) | |
| `lo_create`, `lo_creat`, `lo_from_bytea` | yes (`REVOKE` from `PUBLIC`; holds under any startup option, **in the `personal_agent` database only**, because `pg_proc` is per database) | |
| `ALTER ROLE CURRENT_USER SET ...` or `PASSWORD` | no (the read-only default is only a default) | yes |
| `CREATE TEMP TABLE` (the documented exception: `TEMPORARY` stays granted to `PUBLIC`) | no | yes |
| `COMMIT; BEGIN READ WRITE; ...` and any second statement | no | yes (one statement, in `BEGIN TRANSACTION READ ONLY`) |
| `-U agent`, a second `-U`, `\! id`, `\copy`, `\o`, `PGOPTIONS` | no | yes (no passthrough, no startup option) |

The role has a default `default_transaction_read_only = on`. It refuses an `ALTER ROLE` that arrives as one
statement, but a client startup option or a `COMMIT; BEGIN READ WRITE;` prefix overrides a default. Both were
observed on the test stack. The role has no password. Its local socket login is `trust` inside the container, and the network line
(`host all all all scram-sha-256`) cannot match a role without a password.

PostgreSQL lets every role change its own settings and password, and no grant removes that. Do not
describe the role alone as a boundary. Connect as the role by hand only on the test stack.

## Neo4j

`cypher-shell --access-mode read` is enforced by the server. The mode sits in a fixed script and the query
reaches it as `$1` after `--`. The password stays inside the container (`NEO4J_AUTH`). Community has one user, who
is an admin, and read mode also refuses the admin writes (`ALTER CURRENT USER`, `CREATE USER`, `CREATE DATABASE`).

**Read mode is not enough.** Production installs APOC, and the server does not refuse every procedure. I probed
each of these on the test stack in `--access-mode read`, with the wrapper's filter off:

| Probe | The server |
|-------|------------|
| `apoc.load.jsonParams` with `method: 'POST'` to the server's own HTTP endpoint | **Allows it. It created a node.** |
| `apoc.load.json` (GET), `LOAD CSV FROM 'http://...'` | **Allows it.** The server makes an outbound request. |
| `dbms.listConfig`, `dbms.components` | Allows it (reads). |
| `apoc.cypher.runTimeboxed('CREATE ...')` | Runs, creates nothing. |
| `apoc.cypher.doIt`, `apoc.create.node`, `apoc.periodic.submit`, `db.createLabel`, `CREATE INDEX` | Refuses ("Writing in read access mode not allowed"). |
| `apoc.export.csv.all` | Refuses, but only because file export is off in the configuration. |
| `dbms.setConfigValue` | No such procedure in Community. |

So the wrapper refuses, in any letter case, a Cypher query that contains `apoc`, `load` and `csv` split by any
whitespace, or `dbms` followed by a dot. It refuses every comment, so a comment cannot split one of those words. It
refuses every backtick, so a quoted name cannot hide one. It also refuses every backslash-u escape: the Cypher
parser reads one inside a name, and a four-digit escape for the letter `a` followed by `poc` ran
`apoc.load.json` in read mode (observed). The cost: a legal query with a comment, a backtick-quoted name or one
of those words in a string is rejected. Rewrite it without them.

## The hook that denies the old way (FRE-1926)

`.claude/settings.json` holds a bare `Bash` allow rule. A command that no `ask` or `deny` rule names runs
with no prompt, and no rule names `docker exec cloud-sim-postgres psql -U agent` or
`docker exec cloud-sim-neo4j cypher-shell`. So a hook enforces the rule.
`.claude/hooks/allow-readonly-psql.py` (module `prod_substrate_guard.py`) reads each Bash command and judges
the commands that it **runs**. A commit message, a PR body, a comment, `grep psql file` and a heredoc that
writes a document are text, and they pass.

| Command | Decision |
|---------|----------|
| `psql` in `cloud-sim-postgres` (or the compose service `postgres`), in any form: `-c`, `--command`, `-f`, a pipe, a heredoc, `<<<`, `<(...)`, a `<` redirect, an interactive session | **deny**. The message names `seshat-diag pg`. |
| Exactly one command line (below) that reads one committed migration file with `<` | **ask** |
| `cypher-shell` in `cloud-sim-neo4j` (or the compose service `neo4j`), in any form, also in `sh -c '...'` | **deny**, no ask form. The message names `seshat-diag neo4j`, a reviewed script and the owner. |
| `neo4j-admin` in that container, except `database info`, `database check`, `database dump`, `server report`, `--version` and `help` (so `database load`, `import`, `copy`, `migrate` and the `dbms` commands are denied) | **deny** |
| `curl` or `wget` in that container with a `/db/`, `/tx` or `/query/v2` path (an HTTP query) | **deny** |
| `psql` or a Neo4j client in a container that the hook cannot name (`"$PG"`, `$(docker ps -q)`, a container id) | **ask** |
| `psql -l`, `--version`, `--help`; `pg_dump`, `pg_isready`, `neo4j --version`, `cat` of a log and other tools in the containers | no decision |
| `cloud-sim-postgres-eval`, `cloud-sim-neo4j-eval`, the test-stack containers, `seshat-diag` | no decision. The Postgres eval container keeps the read-only shape check of FRE-867 (`allow`). |

The hook sees through `bash -c`, `sh -c` (also inside the container, which is how a session uses the password in
`NEO4J_AUTH`), `sudo` (also `sudo -u root`), `env`, `timeout`, an env prefix, `cd x && ...`, `docker container exec`,
`docker -H ... exec`, `docker compose ... exec`, `$(...)`, backticks, `eval`, and a script that a shell reads from a
heredoc, a here-string or an `echo` pipe.

What it does not see: a command that a script runs (`harness.sh`, `seshat-backup`, `seshat-restore-check`, `make`
targets), `python -c` that starts a process, `ssh host '...'`, `docker run ... psql -h cloud-sim-postgres`, a Neo4j query
by another client (the bolt driver, `nc`) or by an HTTP tool that the match does not know, and a psql on the host (the
`ask` rule `Bash(psql:*)` covers a command that starts with `psql`). The hook stops mistakes. It is not a sandbox.

### The one form that asks

To apply a migration from a Claude session, type exactly this, and nothing before or after it:

```bash
docker exec -i cloud-sim-postgres psql -U agent -d personal_agent -v ON_ERROR_STOP=1 < docker/postgres/migrations/NNNN_name.sql
```

The whole command line must be: an optional `sudo`; `docker exec` (or `docker compose [-f docker-compose.cloud.yml] exec -T postgres`)
with the exec flags `-i`, `-t`, `-T`; `psql` as the direct program; only `-U NAME`, `-d NAME`, `-v ON_ERROR_STOP=1`, `-X`, `-q`, `-1`
as options; one stdin redirect, `< FILE` or `0< FILE`; and at most an output filter (`2>&1`, `| tail -N`, `| head -N`). It
holds no quote, variable, substitution, glob or newline. No earlier command may stand before it, because an earlier
`cd`, `cp` or `echo > file` changes which file the path names. A shell wrapper, an env prefix, a second redirect, a
descriptor other than 0, a `-c`, a pipe into psql and a command inside the container (`sh -c 'psql < ...'`) are denied.
FILE must be a plain `.sql` file under `docker/postgres/`, tracked by git in the repository of the session's working
directory, and equal to its blob in `HEAD`. A symlink is resolved first. An edit, a staged change and a new file are
denied. `psql -f` is always denied: it names a path inside the container, and the container mounts `docker/postgres/init.sql`
only, so the committed host file proves nothing about it. The file can change between the check and the run, and the owner
sees the command when it asks.

The host form `psql "$AGENT_DATABASE_ADMIN_URL" -f docker/postgres/migrations/NNNN_name.sql` is not seen by the hook;
the `ask` rule `Bash(psql:*)` covers it.

Fail mode: the dispatch policy is `open`. A missing script, a payload that is not JSON and a command that
bash cannot parse give no decision, so a hook fault never blocks every Bash call. An unexpected error in
the guard asks when the text names `cloud-sim-postgres` and `psql`, or `cloud-sim-neo4j` and `cypher-shell`,
`neo4j-admin` or `/db/`, and gives no decision otherwise.

## Tests

`tests/scripts/test_fre1490_diag_wrapper.py` (argument handling, no database) and
`tests/scripts/test_fre1490_diag_readonly_live.py` (test stack; acceptance criteria AC-1 to AC-6, with
the seeded negative that runs the same probes against a wrapper with the filter off).
`tests/scripts/test_fre1926_prod_psql_hook.py` feeds each form above to the hook, with the seeded negatives
(the hook of commit `1ac27503` auto-allows the five Postgres commands of FRE-1926 and says nothing about `cypher-shell`). `.claude/hooks/test_allow_readonly_psql.sh`
tests the eval-container shape check.
