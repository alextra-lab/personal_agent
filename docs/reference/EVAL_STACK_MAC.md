# The eval stack on the Mac (FRE-1925)

For: the session that runs the eval stack on the owner's MacBook (cc-local-pa). The repo part was
built on the VPS. On 2026-12-24 the control gateway and the four stores ran on the Mac (see "Run of
2026-12-24"). Still open: the treatment gateway, a real turn through the gateway's own client
(AC-2), the parity check with real keys (AC-3) and AC-5. Report what you see, and fix this file when
it is wrong.

The stack: two gateways (control and treatment), Postgres, Neo4j, Elasticsearch and Redis, all with
the `-eval` names. It calls the local model server (Splash) at `http://host.docker.internal:8000/v1`.
Model names: `unsloth/muse-glimmer-1.5-ud-iq4-xs` (the catalog entry of the primary) and `unsloth/qwen4-35b-a3b` (the `sub_agent` role, FRE-2028). Port 8502 is the engine. Never
use it.

## What is in the repo

| Piece | File |
|---|---|
| Compose override. It loads on `docker-compose.eval.yml` and on nothing else. | `docker-compose.eval.mac.yml` |
| Make targets | `eval-mac-up`, `eval-mac-down`, `eval-mac-status`, `eval-mac-remove`, `eval-mac-parity`, `eval-mac-isolation`, `eval-parity-manifest` |
| Env file, names only | `config/eval-mac.env.example` |
| Parity check (AC-3) | `scripts/eval/eval_env_parity.py` |
| Isolation check (AC-4) | `scripts/eval/eval_mac_isolation.py` |

The Mac project never loads `docker-compose.cloud.yml`. No production service exists in it, so no plan
can touch one. The plan guard still runs before every real command. Networks and volumes are local to
Docker Desktop. The project name is `seshat-eval-mac`.

## Rules of the model server

* One request in flight. The gateway clamps itself to one (`AGENT_LOCAL_INFERENCE_CONCURRENCY_CAP=1`).
  The clamp is per process, so **only one gateway runs at a time**. `make eval-mac-up GATEWAY=treatment`
  stops the control gateway first. There is no target that starts both.
* Every model request carries `X-Session-Id` with a value that starts with `seshat-eval-`
  (`AGENT_LLM_SESSION_ID_PREFIX`). A request with no session (a background call) carries
  `seshat-eval-system`.
* The Mac sets these switches off, because the calls they make bypass the clamp or carry no session
  (the warm-up sends no session header on purpose and takes no slot):
  the SLM health probe, its generation check, the thinking canary and the prefix warm-up.
* The reranker is the managed service of production (Voyage rerank-3), as the owner allowed on
  2026-12-24. Its fallback is off (`AGENT_RERANKER_FALLBACK_ENABLED=false`). That fallback posts to
  `/v1/rerank` on the model server, outside the clamp, and the Mac serves chat only. If Voyage fails
  or the key is empty, the candidates keep their order (passthrough) and the gateway logs
  `reranker_failed` and `reranker_fallback_disabled`.
* No run during a model window or a speed test. Stop when production turns get slow. The test
  conversations share the prompt store of Splash with production and can push saved prompts out.

## Steps, in order

1. **Update the clone.** `git fetch origin` and check out `main` (or the branch that master names).
   The clone was behind `main` on 2026-12-21.
2. **Docker Desktop.** Give the VM at least 8 GiB of memory. The limits of the six containers add up
   to 4.6 GiB (see Memory). `uv` must be on the PATH: the targets run the plan guard through it.
   `uv` needs network access, or a prepared environment. Without network, set
   `UV_OFFLINE=1 UV_NO_SYNC=1` for the `make` calls.
3. **Budget file.** `config/governance/budget.yaml` must exist. It is not in git. Copy the example:
   `cp config/governance/budget.yaml.example config/governance/budget.yaml`. Without it the gateway
   exits at start with `BudgetConfigError`. Put the real caps in it before you give the stack a paid
   key.
4. **Build the env file** outside the repository, mode 600 (`umask 077` before you write it), from
   the secret store. List of names and rules: `config/eval-mac.env.example`. Never print a line of
   it, never source it. Where the file says `DUMMY: yes`, you may give a made-up non-empty value.
   An empty value is not a dummy: the parity check reports it as `MISSING`, and `--allow-dummy` does
   not change that. Only a made-up non-empty value counts as `DUMMY`.
   Run `make` in a clean environment, for example
   `env -i HOME="$HOME" PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" make eval-mac-up ...`
   (add the few names that Docker needs, such as `DOCKER_HOST`). The shell has priority over
   `--env-file`: a real key in your shell silently replaces a dummy in the file, with no message.
5. **Parity (AC-3, FRE-1992).** Two checks run in one command. The first compares the names that the
   compose file passes (non-secret values, salted digests of secrets). The second compares ALL
   effective settings (every `AppConfig` field, about 390) by salted digest. A setting that the copy
   does not pass falls to its default, so only the second check sees it. No value leaves either side
   and none is printed. On the VPS, make the two manifests. Over SSH, `make` does not find `uv`, so
   set the PATH, and use `-s` so that `make` prints no command:
   `ssh <vps alias> 'cd /opt/seshat && PATH=$HOME/.local/bin:$PATH make -s eval-parity-manifest' > <manifest file>`
   `ssh <vps alias> 'cd /opt/seshat && PATH=$HOME/.local/bin:$PATH make -s eval-parity-settings' > <settings manifest file>`.
   The second one runs `python -m personal_agent.config.settings_digest` inside the running
   production gateway. It works only after the image holds that module (FRE-1992 deployed and the
   gateway rebuilt). On the Mac, run `umask 077` first, so that the files are private. The image of
   the copy must be built from the same tree (`make eval-mac-up`). Then:
   `make eval-mac-parity EVAL_ENV_FILE=<mac env> PROD_MANIFEST=<manifest file> PROD_SETTINGS_MANIFEST=<settings manifest file> PARITY_ARGS='--allow-dummy AGENT_OPENAI_API_KEY'`
   (one `--allow-dummy NAME` for each secret that you made a dummy on purpose, with a non-empty
   value). The Mac runs the digest in a one-off container of the gateway image, with the salt of the
   production manifest and the environment that the eval compose files give. The output of the first
   check is one line per name: `MATCH`, `DIFF`, `MISSING` or `DUMMY`. The output of the second check
   lists the settings that do not match: `ALLOWED` (on the committed list, with its reason), `DUMMY`,
   or a failure (`DIFF`, `ONLY_IN_PRODUCTION`, `ONLY_IN_COPY`) that names the setting and shows no
   value. Exit code 0 is a pass of both. A failure means one of three things. Pass the setting to the
   copy (the compose file and the env file), or put it on `config/eval_parity_allowed_differences.yaml`
   with a category and a reason (a PR, never a local edit), or accept the difference with the owner.
   The saved choices of the owner (the override store) apply only inside the running gateway, so the
   check does not see them. Delete both manifests afterwards. Keep them out of git and out of
   tickets: a digest of a low-entropy value, such as a switch, can be guessed.
6. **Start (AC-1).** `make eval-mac-up EVAL_ENV_FILE=<mac env> GATEWAY=control`. It checks the host
   and the arguments, plans with `--dry-run`, passes the plan to the plan guard, starts the substrate
   with `--wait`, loads the Elasticsearch templates, and builds and starts the gateway with the build
   fingerprint of the tree. Cold starts of Neo4j and Elasticsearch take up to two minutes.
   With no trace collector on the Mac, the gateway log shows trace export errors to
   `localhost:4319` and one warning that it cannot connect to "sysgraph". Both are expected. They
   do not stop the gateway.
7. **Status.** `make eval-mac-status EVAL_ENV_FILE=<mac env> GATEWAY=control`: container state, memory
   against the limits, and the gateway's build fingerprint against the tree. `http://localhost:9002`
   is control, `http://localhost:9003` is treatment.
8. **The model (AC-2).** After the first turn, read the gateway log:
   `docker logs cloud-sim-seshat-gateway-control 2>&1 | grep model_call_started`. The `endpoint` field
   must read `http://host.docker.internal:8000/v1`, and the model of a primary call must be `unsloth/muse-glimmer-1.5-ud-iq4-xs` (a sub-agent call reads `unsloth/qwen4-35b-a3b`). If
   the container cannot reach Splash, test from inside it:
   `docker exec cloud-sim-seshat-gateway-control python -c "import urllib.request as u; print(u.urlopen('http://host.docker.internal:8000/v1/models', timeout=5).status)"`.
9. **Isolation (AC-4).** Put `EVAL_ISOLATION_PROBE_TARGETS` (comma-separated `label=host:port`, the
   production Postgres, Neo4j and Elasticsearch as the Mac would reach them) in the env file or in the
   shell. The values come from the production environment, never from the repository. Then
   `make eval-mac-isolation EVAL_ENV_FILE=<mac env> GATEWAY=control`. It opens TCP connections from
   inside the gateway. The four eval services must connect (the controls). Every production address
   must fail. Exit code 0 is a pass, 1 means a production address answered (stop and report), 2 means
   inconclusive (a control failed). It prints labels and never addresses. It also probes the
   production compose service names and `host.docker.internal` on the three store ports: an SSH
   forward on the Mac would show up there.
10. **Switch gateway.** `make eval-mac-up ... GATEWAY=treatment`. It stops control first.
11. **Run the eval scripts** against `localhost:9002` or `localhost:9003`. Pace them: one request in
    flight means a sub-agent fan-out waits in a queue.

The compose project keeps the container names of the VPS stack (`cloud-sim-*`) and the same loopback
ports (9002, 9003, 9202, 7689, 5434, 6380), so the eval scripts run unchanged.

## Stop and remove

* Stop: `make eval-mac-down EVAL_ENV_FILE=<mac env>`. It removes the containers and keeps the
  volumes (and so the data).
* Remove everything, volumes included: `make eval-mac-remove EVAL_ENV_FILE=<mac env> CONFIRM=yes`.
  The project holds only eval data, so nothing else is lost.
* A database keeps the password of its first start. After a password change, remove the volumes.

## Memory

Limits in `docker-compose.eval.yml` (a test sums them and fails at 5 GiB):

| Container | Limit |
|---|---|
| Postgres | 512 MiB |
| Neo4j | 1.5 GiB |
| Elasticsearch | 1 GiB |
| Redis | 128 MiB |
| Gateway (each) | 768 MiB |
| **All six** | **4.6 GiB** |
| **Five (one gateway)** | **3.9 GiB** |

The Docker VM needs more than the limits, for its own use. The owner's ceiling for tests and the
eval stack together is 30 GiB.

## What each missing key does

The eval profile starts with an empty key (checked: the settings load with empty Anthropic and OpenAI
keys). The calls that need the key fail at call time.

| Without | Effect |
|---|---|
| `AGENT_MANAGED_EMBEDDING_TOKEN` | Every embedding call fails. The failure is swallowed (fail-open) and a zero vector is stored. A memory evaluation is **not valid**. There is no local embedder on the Mac, and no fallback endpoint is passed. |
| `AGENT_VOYAGE_API_KEY` | Reranking is off: the candidates keep their order, and each recall logs `reranker_failed` and `reranker_fallback_disabled`. The key must equal production's, or the recall order differs. The VPS eval stack never held this key (FRE-1372); only `docker-compose.eval.mac.yml` passes it. |
| `AGENT_OPENAI_API_KEY` | No role binds `gpt-5.4-mini` since FRE-2030. `entity_extraction` (FRE-2030) and `compressor` (FRE-2029) are local Glimmer in its `worker` mode, served by the model server of the Mac. `artifact_builder` still binds `gpt-6.1-sol` (OpenAI): without a real key an artifact build fails. An evaluation that builds no artifact can use a dummy. When that server does not answer, the compaction falls back to the static `[Earlier messages truncated]` marker (a compaction inside a turn: the shortened results with no summary), and a compaction study (FRE-1986) is not valid. Entity extraction writes nothing and leaves the capture open for a later try, so the knowledge graph stays empty and a memory evaluation is not valid. A local extraction starts only when the chat is quiet (`second_brain_local_quiet_seconds`, 60 s): an evaluation that reads the graph after a turn waits that long, or longer. |
| `AGENT_ANTHROPIC_API_KEY` | Roles bound to an Anthropic deployment fail. An evaluation of the local model alone calls none. |
| Web search | The Exa and Brave keys are not passed to the eval gateways. Each provider fails with `no API key configured` and the tool returns no result. |

A real key is a paid call. The owner decides before one goes into the Mac env file. The owner
allowed the managed embedding token and the Voyage key on 2026-12-24 ("Embedding and reranking costs
very little"). The OpenAI key is not included.

**Place for a local page server (FRE-1986).** Nothing is built. The two provider addresses are the
constants `EXA_SEARCH_URL` and `BRAVE_LLM_CONTEXT_URL` in `src/personal_agent/tools/web.py`, called
from `_call_provider` in the same file. They are not settings today. A local page server needs those
two addresses (or one provider) to become a setting, set in `docker-compose.eval.mac.yml`.

## arm64 (Apple silicon)

Checked from the VPS, by reading the registry manifests of the pinned digests. The digests are
manifest lists, so Docker Desktop pulls the arm64 image of each.

| Image | arm64 |
|---|---|
| `python:3.14.10-slim` (base of `Dockerfile.gateway`) | yes |
| `docker:29.10.1-cli` (the `docker` binary copied into the gateway) | yes |
| `ghcr.io/astral-sh/uv:0.13.12` (the `uv` binary) | yes |
| `pgvector/pgvector:0.8.2-pg17` | yes |
| `neo4j:5.26.33-community` | yes |
| `docker.elastic.co/elasticsearch/elasticsearch:8.19.25` | yes |
| `redis:7.4.12-alpine` | yes |

No image fails. The Python packages in `uv.lock` all have a Linux aarch64 wheel or are pure, except
`pywin32`, which carries the marker `sys_platform == 'win32'` and never installs on Linux.

**Build (2026-12-24):** the arm64 image builds on the Mac. The first start with the build took
2 min 46 s. A repeat start took 31 s.

**JVM flag.** Reports of Elasticsearch and Neo4j containers on M4 chips show a JVM crash with SIGILL.
`docker-compose.eval.mac.yml` passes `-XX:UseSVE=0`, the workaround in those reports, to both JVMs.
Elasticsearch takes it in `ES_JAVA_OPTS` together with `-XX:+IgnoreUnrecognizedVMOptions`. Neo4j takes
it alone in `NEO4J_server_jvm_additional`. Neo4j writes each line of that value as its own setting,
so a second flag on a new line stops it with `No declared setting with name: -XX`. Both start on
the Mac with these values. If a container exits at start with a JVM crash log, the flag is not
enough.

## Run of 2026-12-24

* Memory after 10 minutes, five containers (control gateway and the four stores): 1.6 GiB. Gateway
  443 MiB, Neo4j 476 MiB, Elasticsearch 704 MiB, Postgres 44 MiB, Redis 11 MiB.
* The isolation check passed: 13 of 13 production probes were blocked.
* Still open: the treatment gateway, a real turn through the gateway's own client (AC-2), the
  parity check with real keys (AC-3) and AC-5.

## Things that differ from the VPS stack

* `AGENT_TEMPO_URL` still names `http://tempo:3200`. No Tempo runs on the Mac, so `measure_model_latency`
  fails there.
* The gateway's own stale-image message (`gateway_freshness.py`) prints the VPS rebuild command. On the
  Mac, run `make eval-mac-up` instead.
* AC-5 (an eval result that matches its last VPS run) depends on the keys above. An eval that reads
  the knowledge graph needs real embedding keys, and a model server that serves Glimmer for the extraction (FRE-2030).
