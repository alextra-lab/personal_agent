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
| `INSERT`, `UPDATE`, `DELETE`, `TRUNCATE`, `DROP`, `CREATE TABLE` | yes | |
| `lo_create`, `lo_creat`, `lo_from_bytea` as one statement | yes (`REVOKE` from `PUBLIC`) | |
| `ALTER ROLE CURRENT_USER SET ...` or `PASSWORD`, as one statement | yes (read-only default) | |
| `COMMIT; BEGIN READ WRITE; ALTER ROLE CURRENT_USER SET ...` | no | yes (one statement, in `BEGIN TRANSACTION READ ONLY`) |
| `-U agent`, a second `-U`, `\! id`, `\copy`, `\o` | no | yes (no passthrough) |
| `CREATE TEMP TABLE` (the documented exception: `TEMPORARY` stays granted to `PUBLIC`) | as one statement (read-only default) | yes (a multi-statement direct connection can create one) |

The role has no password. Its local socket login is `trust` inside the container, and the network line
(`host all all all scram-sha-256`) cannot match a role without a password.

PostgreSQL lets every role change its own settings and password, and no grant removes that. Do not
describe the role alone as a boundary. Connect as the role by hand only on the test stack.

## Neo4j

`cypher-shell --access-mode read` is enforced by the server. The mode sits in a fixed script and the query
reaches it as `$1` after `--`. The password stays inside the container (`NEO4J_AUTH`).

## Tests

`tests/scripts/test_fre1490_diag_wrapper.py` (argument handling, no database) and
`tests/scripts/test_fre1490_diag_readonly_live.py` (test stack; acceptance criteria AC-1 to AC-6, with
the seeded negative that runs the same probes against a wrapper with the filter off).
