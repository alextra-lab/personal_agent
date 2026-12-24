# The eval stack on the Mac (FRE-1925)

For: the session that runs the eval stack on the owner's MacBook (cc-local-pa). The repo part is
built on the VPS and was never run on a Mac. Every step below that touches Docker Desktop is
untested. Report what you see, and fix this file when it is wrong.

The stack: two gateways (control and treatment), Postgres, Neo4j, Elasticsearch and Redis, all with
the `-eval` names. It calls the local model server (Splash) at `http://host.docker.internal:8000/v1`.
Model name: `unsloth/qwen4-35b-a3b` (the catalog entry of the primary). Port 8502 is the engine. Never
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
  the SLM health probe, its generation check, the thinking canary, the prefix warm-up and the reranker. The reranker
  posts to `/v1/rerank` outside the clamp. No eval gateway holds a Voyage key (FRE-1372), so it fell
  to passthrough on the VPS stack too.
* No run during a model window or a speed test. Stop when production turns get slow. The test
  conversations share the prompt store of Splash with production and can push saved prompts out.

## Steps, in order

1. **Update the clone.** `git fetch origin` and check out `main` (or the branch that master names).
   The clone was behind `main` on 2026-12-21.
2. **Docker Desktop.** Give the VM at least 8 GiB of memory. The limits of the six containers add up
   to 4.6 GiB (see Memory). `uv` must be on the PATH: the targets run the plan guard through it.
3. **Build the env file** outside the repository, mode 600, from the secret store. List of names and
   rules: `config/eval-mac.env.example`. Never print a line of it, never source it. Leave a secret
   empty or give it a dummy where the file says `DUMMY: yes`.
4. **Parity (AC-3).** On the VPS, export the manifest of production's env file. It holds non-secret
   values and salted digests of secrets, and no secret:
   `ssh <vps alias> 'cd /opt/seshat && make eval-parity-manifest' > <manifest file>`.
   On the Mac:
   `make eval-mac-parity EVAL_ENV_FILE=<mac env> PROD_MANIFEST=<manifest file> PARITY_ARGS='--allow-dummy AGENT_OPENAI_API_KEY'`
   (one `--allow-dummy NAME` for each secret that you made a dummy on purpose). The output is one
   line per name: `MATCH`, `DIFF`, `MISSING` or `DUMMY`. Exit code 0 is a pass. Delete the manifest
   afterwards. Keep it out of git and out of tickets: a digest of a low-entropy value can be guessed.
5. **Start (AC-1).** `make eval-mac-up EVAL_ENV_FILE=<mac env> GATEWAY=control`. It checks the host
   and the arguments, plans with `--dry-run`, passes the plan to the plan guard, starts the substrate
   with `--wait`, loads the Elasticsearch templates, and builds and starts the gateway with the build
   fingerprint of the tree. Cold starts of Neo4j and Elasticsearch take up to two minutes.
6. **Status.** `make eval-mac-status EVAL_ENV_FILE=<mac env> GATEWAY=control`: container state, memory
   against the limits, and the gateway's build fingerprint against the tree. `http://localhost:9002`
   is control, `http://localhost:9003` is treatment.
7. **The model (AC-2).** After the first turn, read the gateway log:
   `docker logs cloud-sim-seshat-gateway-control 2>&1 | grep model_call_started`. The `endpoint` field
   must read `http://host.docker.internal:8000/v1`, and the model must be `unsloth/qwen4-35b-a3b`. If
   the container cannot reach Splash, test from inside it:
   `docker exec cloud-sim-seshat-gateway-control python -c "import urllib.request as u; print(u.urlopen('http://host.docker.internal:8000/v1/models', timeout=5).status)"`.
8. **Isolation (AC-4).** Put `EVAL_ISOLATION_PROBE_TARGETS` (comma-separated `label=host:port`, the
   production Postgres, Neo4j and Elasticsearch as the Mac would reach them) in the env file or in the
   shell. The values come from the production environment, never from the repository. Then
   `make eval-mac-isolation EVAL_ENV_FILE=<mac env> GATEWAY=control`. It opens TCP connections from
   inside the gateway. The four eval services must connect (the controls). Every production address
   must fail. Exit code 0 is a pass, 1 means a production address answered (stop and report), 2 means
   inconclusive (a control failed). It prints labels and never addresses. It also probes the
   production compose service names and `host.docker.internal` on the three store ports: an SSH
   forward on the Mac would show up there.
9. **Switch gateway.** `make eval-mac-up ... GATEWAY=treatment`. It stops control first.
10. **Run the eval scripts** against `localhost:9002` or `localhost:9003`. Pace them: one request in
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
| Reranker | Off on the Mac (see Rules). It was passthrough on the VPS. No key is involved. |
| `AGENT_OPENAI_API_KEY` | The `compressor` role (gpt-5.4-mini today) fails and the context falls back to the static `[Earlier messages truncated]` marker. A compaction study (FRE-1986) is not valid. `entity_extraction` is bound to the same model: nothing is written to the knowledge graph, so a memory evaluation is not valid either. |
| `AGENT_ANTHROPIC_API_KEY` | Roles bound to an Anthropic deployment fail. An evaluation of the local model alone calls none. |
| Web search | The Exa and Brave keys are not passed to the eval gateways. Each provider fails with `no API key configured` and the tool returns no result. |

A real key is a paid call. The owner decides before one goes into the Mac env file.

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

**Not tested:** the build itself. The apt packages (chromium, nodejs, npm and others) and the global
npm install of `@mermaid-js/mermaid-cli` in `Dockerfile.gateway` were not built for arm64, because a
QEMU build on the production host would load it. The first `make eval-mac-up` is that test. If the
build fails, report the failing layer.

**JVM flag.** Reports of Elasticsearch and Neo4j containers on M4 chips show a JVM crash with SIGILL.
`docker-compose.eval.mac.yml` passes `-XX:+IgnoreUnrecognizedVMOptions -XX:UseSVE=0` to both JVMs
(`ES_JAVA_OPTS` and `NEO4J_server_jvm_additional`), the workaround in those reports. It is untested
here. If a container exits at start with a JVM crash log, the flag is not enough. If Neo4j refuses
the option, remove its `NEO4J_server_jvm_additional` line.

## Things that differ from the VPS stack

* `AGENT_TEMPO_URL` still names `http://tempo:3200`. No Tempo runs on the Mac, so `measure_model_latency`
  fails there.
* The gateway's own stale-image message (`gateway_freshness.py`) prints the VPS rebuild command. On the
  Mac, run `make eval-mac-up` instead.
* AC-5 (an eval result that matches its last VPS run) depends on the keys above. An eval that reads
  the knowledge graph needs real OpenAI and embedding keys.
