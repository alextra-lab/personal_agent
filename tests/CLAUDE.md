# Tests — substrate isolation (FRE-375)

**Policy** (stated in the root `CLAUDE.md`, restated here because this is where it bites): test and eval
scripts must never write to production substrate (Neo4j, Elasticsearch, Postgres, Captain's Log) without
explicit opt-in. Binds `tests/` and `scripts/eval/`.

**How it works:**
- `tests/conftest.py` sets `APP_ENV=test` and redirects substrate URIs to the test stack (Neo4j :7688, ES :9201, Postgres :5433) before any module import.
- `MemoryService.connect()` refuses to attach to prod-fingerprint URIs when `settings.environment == TEST`.
- `AppConfig` raises `ValidationError` at startup if `environment=TEST` and URIs match prod defaults.

**Running the test substrate:**
```bash
make test-infra-up    # start isolated Neo4j/ES/Postgres (test stack)
make test-infra-up HOLD=240  # same, and keep it up 240 minutes after the last use
make test-infra-down  # stop and remove the containers (the volumes stay)
make test-infra-reset # stop + wipe volumes
```

**The stack runs only while tests need it (FRE-1979).** It holds about 2.3 GB, so it is not left up.
- A run that selects an `integration` test starts it by itself (`pytest_collection_finish` in `tests/conftest.py`,
  `scripts/infra_test_stack.py`). A unit run (`-m "not integration"`), a CI run (`CI` set), a `--collect-only`
  run and an xdist worker start nothing. `SESHAT_TEST_STACK_AUTOSTART=0` turns the start off.
- A timer stops it when no run used it for 30 minutes (`docker/test-stack/`, installed by master). The stop
  takes `/tmp/seshat-pytest.lock` without waiting and does nothing when a run holds it. It runs `stop` on the
  three test services only, never `down`: containers and volumes stay, so the data stays. The compose project
  name `seshat` is shared with production services, so the code never runs `down` or `--remove-orphans`.
- Why a timer, not a stop at the end of a run: every run holds the lock until it ends, so the run cannot take
  the lock to stop the stack. A timer also stops a stack that someone started by hand and forgot.
- A test that needs a database carries the `integration` mark (a module `pytestmark`, a class or a test). A unit
  run does not start the stack, so an unmarked database test would skip there. Do not rely on a stack that
  happens to be up. The end of a run lists every unmarked test that skipped because a test database was not
  reachable (`pytest_terminal_summary` in `tests/conftest.py`). The list is a warning, not a failure.
- A run that does not hold the pytest lock is not protected from the stop for longer than the idle time.
  Every pytest run on this host holds the lock (`flock /tmp/seshat-pytest.lock ...`).
- A test database older than `docker/postgres/init.sql` is built again (FRE-2032). `CREATE TABLE IF NOT EXISTS` adds no column to an old table, so
  a volume older than a migration fails the tests that need the column. `ensure` compares the SHA-256 of `init.sql` (main checkout) with the
  comment of the database `personal_agent`. When they differ, or the comment is missing, it drops that database and builds it from `init.sql`
  (only inside `postgres-test`; no volume, no other service). It needs the pytest lock: a run (the conftest hook) and the nightly script pass
  `lock_held` / `--lock-held`; a by-hand `make test-infra-up` takes the lock without waiting. It does nothing, with a warning, when the lock is
  busy or another session is connected. Test data in that database is lost at a rebuild. A failed build stores no hash, so the next run tries again.
- Limits: Neo4j has a 256 MB heap, a 64 MB page cache and a 1 GB cap. Elasticsearch has a 256 MB heap and a 1 GB cap.

**Every integration test runs somewhere (FRE-1156).** CI runs a part of the `integration` tests (the `-k` expression of the
`backend-integration` job). A nightly run on the VPS runs the part that needs only the test databases. Nothing else runs them.
`tests/integration_coverage.toml` is the one list: the folders of the nightly run, and the files that no run executes, each with
a reason (a live model, Docker images, another stack). `scripts/check_integration_coverage.py` runs in CI (`backend-unit`) and fails
for an integration test in no group, for an entry that matches no file, and for an exception without a reason. When it fails for
your new test, put its folder under `nightly`, or its file under `exception`. A test with `requires_llm_server` or `evaluation`
is never in the nightly run, so its file belongs under `exception`. The nightly script is `scripts/nightly_integration_tests.py`
(timer: `infrastructure/systemd/seshat-nightly-tests.*`, installed by master). It works in its own clone of `main` with no
`.env` file, takes the pytest lock, starts the stack, and sends one push only when something is wrong. A skipped test did not run:
a test that skips because a database is not reachable counts as "did not run", and so does any skip that `[[allowed_skip]]` in the toml does not accept: the push says how many and the first reason.

**Escape hatch** (acceptance tests against prod-equivalent stack only):
```bash
AGENT_ALLOW_TEST_WRITES_TO_PROD_SUBSTRATE=1 make test
```

**Pre-commit enforcement:** `scripts/check_no_direct_substrate_in_tests.py` blocks new hardcoded prod URIs or bare `MemoryService()` instantiations in `tests/` and `scripts/eval/`. Use `# fre-375-allow: <reason>` on the specific line to exemption when intentional.

**Eval isolation:** `docker-compose.eval.yml` has its own `postgres-eval`, `neo4j-eval`,
`elasticsearch-eval`, `redis-eval` (FRE-1342) services with isolated volumes. Use
`make eval-infra-up` before running evals.

**Eval stack on the Mac (FRE-1925):** the eval stack can run on the owner's MacBook with
`docker-compose.eval.mac.yml` layered on `docker-compose.eval.yml` (never on the cloud file), through
`make eval-mac-up|down|status|remove|parity|isolation`. The targets refuse to run on a host that is not a Mac.
`EVAL_ENV_FILE` (default `/opt/seshat/.env`) names the env file. Steps, memory limits and what a missing key
does: `docs/reference/EVAL_STACK_MAC.md`. Tests: `tests/scripts/test_fre1925_*.py`.

**Credentials (FRE-733):** neither stack holds a production database password. The test stack
uses committed test-only literals (`agent_dev_password`, `neo4j_dev_password`) with no variable.
The eval stack reads `EVAL_POSTGRES_PASSWORD` and `EVAL_NEO4J_PASSWORD` (dev defaults when
unset), never `POSTGRES_PASSWORD` or `NEO4J_PASSWORD`. A database keeps the password of its
first start: when you change one, recreate the volume or rotate the password in place.
`tests/scripts/test_fre733_test_eval_credentials.py` renders both stacks and checks this.

**Cross-arm isolation within one run (FRE-1372):** a shared eval Neo4j persists across an
eval run's arms, so one arm's entity extraction can leak into a later arm's `search_memory`
recall (FRE-1338's incident). Drive eval-gateway turns through
`scripts/eval/eval_isolation.py`'s `IsolatedArmRunner` instead of a bare HTTP POST — it
wipes and, if given a `reseed` coroutine, replays any fixture state before every turn, so
a new eval script inherits isolation without writing wipe/restore code of its own.

**Model bindings (FRE-1920):** `tests/personal_agent/config/catalog_snapshot_golden.json` is the only
place that states which deployment each role uses, in which mode, and whether it is open. Another test
that needs a role's model reads the key with `resolve_role_model_key(role)` and names no model. When
the property under test belongs to a model (local or cloud, thinking mode, price), the test passes that
deployment as an explicit input and says so. A swap of a binding edits `config/model_roles.yaml` and the
golden (hand-edit the changed cells; `--write` outside pytest reads the local `.env`). Policy tests
(for example "only `artifact_builder` binds Sol", "`entity_extraction` is pinned to temperature 0.0")
stay, and they fail only when their rule breaks.

Known residue (FRE-1920): the tests of local-primary behaviour (`test_local_turn_limits.py`,
`test_content_widening.py`, `test_fre1515_primary_request_parity.py`, the vision branch of
`test_seshat_effort_primary_mode.py`) still read the bound primary. A move of `primary` from a local to
a cloud deployment breaks them. A swap inside the same placement does not.

**Base prompt size (FRE-1944):** `tests/personal_agent/orchestrator/test_fre1944_base_prompt_size.py` fails when
the first call of an owner conversation (system prompt and every tool definition) grows past `LIMIT_CHARS`. When it
fails, shorten or move the text that you added (a skill-provided tool is not in the first call). To keep it, raise
`LIMIT_CHARS` in the same PR and name the price in the PR body. Never raise it to make CI pass without that.
