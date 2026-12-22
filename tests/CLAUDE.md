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
make test-infra-down  # stop
make test-infra-reset # stop + wipe volumes
```

**Escape hatch** (acceptance tests against prod-equivalent stack only):
```bash
AGENT_ALLOW_TEST_WRITES_TO_PROD_SUBSTRATE=1 make test
```

**Pre-commit enforcement:** `scripts/check_no_direct_substrate_in_tests.py` blocks new hardcoded prod URIs or bare `MemoryService()` instantiations in `tests/` and `scripts/eval/`. Use `# fre-375-allow: <reason>` on the specific line to exemption when intentional.

**Eval isolation:** `docker-compose.eval.yml` has its own `postgres-eval`, `neo4j-eval`,
`elasticsearch-eval`, `redis-eval` (FRE-1342) services with isolated volumes. Use
`make eval-infra-up` before running evals.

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
