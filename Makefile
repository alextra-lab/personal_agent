# All targets assume the current working directory is the project root.
# Run from project root (e.g. `cd /path/to/personal_agent`) so uv finds pyproject.toml and .venv.

# ─────────────────────────────────────────────────────────────────────────────
# Environment selector
#   ENV=local  (default) → docker-compose.yml
#   ENV=cloud            → docker-compose.cloud.yml
#
# Service selector (optional — all targets that wrap docker compose accept it)
#   SERVICE=<name>  target a single service; omit to operate on all
#   Run `make services` to list available service names.
#
# Examples:
#   make up                              # start all local services
#   make up SERVICE=neo4j                # start one service
#   make logs SERVICE=seshat-gateway     # tail one service
#   make restart SERVICE=redis           # restart one service
#   make shell SERVICE=neo4j             # exec into neo4j container
#   make rebuild SERVICE=seshat-gateway  # local build + restart
#   ENV=cloud make services              # list cloud services
#   ENV=cloud make ps                    # check cloud container status
# ─────────────────────────────────────────────────────────────────────────────

ENV     ?= local
SERVICE ?=

ifeq ($(ENV),cloud)
    COMPOSE      := docker compose -f docker-compose.cloud.yml
    SERVICE_PORT ?= 9001
else
    COMPOSE      := docker compose
    SERVICE_PORT ?= 9000
endif

# ─── VPS execution context ────────────────────────────────────────────────────
# Detects whether make is running ON the VPS (deploy path exists locally) or
# on a dev machine that needs to SSH in. All credentials stay in env vars —
# nothing is hardcoded here.
#   VPS_DEPLOY_PATH  path to repo on VPS (default: /opt/seshat)
#   VPS_SSH_HOST     SSH alias/host for the VPS (required on dev machines)
VPS_DEPLOY_PATH ?= /opt/seshat
SSH_HOST        := $(VPS_SSH_HOST)

_ON_VPS := $(shell test -d $(VPS_DEPLOY_PATH) && echo 1 || echo 0)

ifeq ($(_ON_VPS),1)
    CLOUD_EXEC = docker compose -f $(VPS_DEPLOY_PATH)/docker-compose.cloud.yml
    HARNESS_EXEC = bash $(VPS_DEPLOY_PATH)/infrastructure/scripts/harness.sh
else
    CLOUD_EXEC = ssh $(SSH_HOST) "cd $(VPS_DEPLOY_PATH) && docker compose -f docker-compose.cloud.yml"
    HARNESS_EXEC = ssh $(SSH_HOST) "cd $(VPS_DEPLOY_PATH) && bash infrastructure/scripts/harness.sh"
endif

.PHONY: help services up down stop restart ps logs rebuild rebuild-pwa rebuild-filebeat-hermes check-filebeat-hermes harness harness-status shell health tool-failure-coverage \
        infra-up infra-down dev \
        deploy build build-full vps-bootstrap \
        tunnel-up tunnel-down tunnel-status _tunnel-guard \
        sandbox-build dev-agent-build dev-agent-toolkit dev-agent-verify dev-broker-verify prompt-show \
        test test-integration test-all test-file test-verbose test-k test-cov eval \
        test-pwa test-pwa-e2e probe-turn probe-read probe-browser \
        verify-envelope verify-lib verify-share verify-share-boundary verify-artifact-e2e \
        mypy ruff-check ruff-format \
        eval-recovery-survey eval-recovery \
        test-infra-up test-infra-down test-infra-reset test-infra-ps \
        eval-infra-up eval-infra-down \
        eval-mac-up eval-mac-down eval-mac-status eval-mac-remove eval-mac-parity eval-mac-isolation eval-parity-manifest eval-parity-settings \
        study-infra-up study-infra-down study-infra-reset study-infra-ps

help:
	@echo "Run from project root so uv uses .venv (e.g. cd /path/to/personal_agent)."
	@echo ""
	@echo "Usage:"
	@echo "  make services             List all services in current ENV compose file"
	@echo "  make up [SERVICE=x]       Start all services or one service"
	@echo "  make down [SERVICE=x]     Remove containers (use 'stop' to preserve them)"
	@echo "  make stop [SERVICE=x]     Stop containers (preserve data volumes)"
	@echo "  make restart [SERVICE=x]  Restart all or one service"
	@echo "  make ps [SERVICE=x]       Show container status"
	@echo "  make logs [SERVICE=x]     Tail service logs"
	@echo "  make rebuild SERVICE=x    Local: build + restart one service"
	@echo "  make rebuild-pwa          VPS: build + restart the production PWA only"
	@echo "  make rebuild-filebeat-hermes  VPS: build + recreate the Hermes log shipper (config hash label)"
	@echo "  make check-filebeat-hermes    VPS: the running shipper image matches git (exit 1 if not)"
	@echo "  make harness HARNESS=hermes|seshat|both   VPS: hermes or seshat: stop the other, start this one; both: start the one that is down, stop none (FRE-1852, FRE-1868)"
	@echo "  make harness-status       VPS: the active harness and the running services"
	@echo "  make shell SERVICE=x      Exec shell into a service (bash, sh fallback)"
	@echo "  make health               Ping /health (port 9000 local, 9001 cloud)"
	@echo ""
	@echo "  make dev                  Start agent service with hot-reload (local only)"
	@echo ""
	@echo "  VPS / cloud (run from the Mac — these SSH to the VPS, they do not run on it):"
	@echo "  make deploy               SSH → pull + restart (no rebuild)"
	@echo "  make build                SSH → pull + rebuild seshat-gateway + restart"
	@echo "  make build-full           SSH → pull + rebuild all images + restart"
	@echo "  make vps-bootstrap        First-time full deploy on VPS"
	@echo ""
	@echo "  Cloudflare tunnel (from the Mac these SSH to the VPS; on the VPS they run docker compose directly):"
	@echo "  make tunnel-up            Start cloudflared tunnel service"
	@echo "  make tunnel-down          Stop cloudflared tunnel service"
	@echo "  make tunnel-status        Show cloudflared tunnel container status"
	@echo ""
	@echo "  Set ENV=cloud to target docker-compose.cloud.yml"
	@echo "  e.g. ENV=cloud make ps  or  ENV=cloud make logs SERVICE=seshat-gateway"
	@echo ""
	@echo "  make test                 Run fast unit/mock tests only — SAFE, no LLM needed"
	@echo "  make test-integration     Run integration tests (PERSONAL_AGENT_INTEGRATION=1 required)"
	@echo "  make test-all             Run full test suite (unit tests only)"
	@echo "  make test-file FILE=...   Run tests for a specific file"
	@echo "  make test-verbose         Run unit tests with verbose output"
	@echo "  make test-k K=pattern     Run tests matching a name pattern"
	@echo "  make test-cov             Run unit tests with coverage report"
	@echo ""
	@echo "  make mypy                 Type-check with mypy"
	@echo "  make ruff-check           Lint with ruff check"
	@echo "  make ruff-format          Format with ruff format"
	@echo ""
	@echo "  ⚠  AI AGENTS: Use 'make test' only. Do NOT run test-integration or eval without"
	@echo "     explicit user instruction — they fire live LLM calls and will overload the GPU."

# ─── Infrastructure targets ──────────────────────────────────────────────────

services:
	@$(COMPOSE) config --services

# Cloud: `harness.sh up` adds --no-deps while Hermes is active. A plain `up -d caddy` would start the
# gateway and the PWA again through depends_on (FRE-1852).
up:
	@[ "$(ENV)" != "cloud" ] || bash infrastructure/scripts/harness.sh guard $(SERVICE)
	@if [ "$(ENV)" = "cloud" ]; then bash infrastructure/scripts/harness.sh up $(SERVICE); else $(COMPOSE) up -d $(SERVICE); fi
	@[ -n "$(SERVICE)" ] || [ "$(ENV)" != "local" ] || bash scripts/init-services.sh
	@# Always (re)apply ES templates after a full-stack up. Idempotent; the
	@# script has its own readiness wait. Cloud env uses 127.0.0.1:9200 too —
	@# ES is bound to the loopback per docker-compose.cloud.yml.
	@[ -n "$(SERVICE)" ] || ES_URL="http://localhost:9200" bash scripts/setup-elasticsearch.sh

down:
	@$(COMPOSE) down $(SERVICE)

stop:
	@$(COMPOSE) stop $(SERVICE)

restart:
	@[ "$(ENV)" != "cloud" ] || bash infrastructure/scripts/harness.sh guard $(SERVICE)
	@$(COMPOSE) restart $(SERVICE)

ps:
	@$(COMPOSE) ps $(SERVICE)

logs:
	@$(COMPOSE) logs -f $(SERVICE)

rebuild:
	@[ -n "$(SERVICE)" ] || { echo "Usage: make rebuild SERVICE=<name>  (run 'make services' to list)"; exit 1; }
	@[ "$(ENV)" != "cloud" ] || bash infrastructure/scripts/harness.sh guard $(SERVICE)
	@BUILD_FINGERPRINT=$$(uv run python -m scripts.eval.gateway_freshness --print-fingerprint) $(COMPOSE) build $(SERVICE)
	@BUILD_FINGERPRINT=$$(uv run python -m scripts.eval.gateway_freshness --print-fingerprint) $(COMPOSE) up -d --no-deps $(SERVICE)
	@bash scripts/docker-rollback-prune.sh || echo "rollback-image prune failed; the deploy is done (FRE-1987)"

# The trust ladder approves a PWA rebuild, so this target runs without a permission prompt (FRE-1798).
# Keep the compose file and the service fixed. A variable here would open the other services too.
rebuild-pwa:
	@bash infrastructure/scripts/harness.sh guard seshat-pwa
	@docker compose -f docker-compose.cloud.yml build seshat-pwa
	@docker compose -f docker-compose.cloud.yml up -d --no-deps seshat-pwa
	@bash scripts/docker-rollback-prune.sh || echo "rollback-image prune failed; the deploy is done (FRE-1987)"

# The Hermes log shipper (FRE-1854). The service sits behind a Compose profile and bakes its config into
# the image, so no other deploy path rebuilds or recreates it. `rebuild-filebeat-hermes` builds with the
# hash of the baked files as a label (the two config files and Dockerfile.filebeat: a new base image digest
# changes the image too), then recreates only this container. `check-filebeat-hermes` compares
# that label of the running container with the files in git, and exits 1 on a difference.
# Needs the Hermes data volume (the compose project `hermes` has run once). Never set COMPOSE_PROFILES.
FILEBEAT_HERMES_FILES := config/filebeat/filebeat-hermes.yml config/filebeat/hermes-redact.js Dockerfile.filebeat

rebuild-filebeat-hermes:
	@sha=$$(cat $(FILEBEAT_HERMES_FILES) | sha256sum | cut -d' ' -f1); \
	HERMES_FILEBEAT_CONFIG_SHA=$$sha docker compose -f docker-compose.cloud.yml build filebeat-hermes \
	  && HERMES_FILEBEAT_CONFIG_SHA=$$sha docker compose -f docker-compose.cloud.yml up -d --no-deps --build filebeat-hermes

check-filebeat-hermes:
	@want=$$(cat $(FILEBEAT_HERMES_FILES) | sha256sum | cut -d' ' -f1); \
	have=$$(docker inspect --format '{{ index .Config.Labels "seshat.config-sha256" }}' cloud-sim-filebeat-hermes 2> /dev/null); \
	state=$$(docker inspect --format '{{.State.Status}}' cloud-sim-filebeat-hermes 2> /dev/null); \
	if [ "$$have" = "$$want" ] && [ "$$state" = "running" ]; then \
	  echo "filebeat-hermes: running, and the baked config matches git ($$want)"; \
	else \
	  echo "filebeat-hermes: state '$${state:-missing}', label '$${have:-none}', git '$$want'. Run: make rebuild-filebeat-hermes" >&2; exit 1; \
	fi

# Harness switch (FRE-1852, FRE-1868): Hermes or Seshat runs, or both (HARNESS=both). Stops with `stop`, never `down`. Run it
# on the VPS. The ask rule in .claude/settings.json covers it, and the worker hooks block it.
# Give the options as make variables, after the target (a variable before `make` misses the ask rule):
#   make harness HARNESS=hermes HARNESS_DRY_RUN=1   prints the Docker commands and runs none
#   make harness HARNESS=hermes HARNESS_FORCE=1     skips the busy check
#   make harness HARNESS=both                       starts the harness that is down, stops none
harness:
	@bash infrastructure/scripts/harness.sh switch "$(HARNESS)"

harness-status:
	@bash infrastructure/scripts/harness.sh status

shell:
	@[ -n "$(SERVICE)" ] || { echo "Usage: make shell SERVICE=<name>  (run 'make services' to list)"; exit 1; }
	@$(COMPOSE) exec $(SERVICE) bash 2>/dev/null || $(COMPOSE) exec $(SERVICE) sh

health:
	@curl -sf http://localhost:$(SERVICE_PORT)/health | python3 -m json.tool

verify-envelope:
	@[ -n "$(URL)" ] || { echo "Usage: make verify-envelope URL=https://artifacts.example.com/<id>"; exit 1; }
	@uv run python scripts/verify_artifact_envelope.py $(URL)

# Curated /lib/ toolkit assertion (FRE-527 / ADR-0089 Addendum A · A7): reachable +
# correct executable-MIME + nosniff under the artifact CSP. Standalone today; fold
# into the verify-envelope deploy gate once the Worker hosts /lib/ (master, post-hosting).
verify-lib:
	@uv run python scripts/verify_artifact_envelope.py --lib $(if $(MANIFEST),--manifest $(MANIFEST),) $(if $(ORIGIN),--origin $(ORIGIN),)

# Share hostname envelope (FRE-1783 / ADR-0153 Amendment 1 L7, V-L4): one share response
# carries the four share headers, no Set-Cookie, and the exact CSP of its KIND
# (html = snapshot or error page, svg, media = PNG/JPEG/GIF/WebP/PDF). STATUS defaults
# to 200, or to 405 with METHOD=POST (the 405 page). Sends no Access token. Post-deploy,
# with the owner's OK.
verify-share:
	@[ -n "$(URL)" ] && [ -n "$(KIND)" ] || { echo "Usage: make verify-share URL=https://share.example.com/s/<token> KIND=html|svg|media [STATUS=404] [METHOD=POST]"; exit 1; }
	@uv run python scripts/verify_share_envelope.py '$(URL)' --kind $(KIND) $(if $(STATUS),--status $(STATUS),) $(if $(METHOD),--method $(METHOD),)

# Share hostname boundary (V-L5, share part): /lib/katex@0.18.2/katex.min.js is 200 with
# the pinned bytes; /, /{X}, /internal/artifacts/{X} and an unknown /lib/ path are 404.
verify-share-boundary:
	@[ -n "$(ORIGIN)" ] && [ -n "$(ARTIFACT_ID)" ] || { echo "Usage: make verify-share-boundary ORIGIN=https://share.example.com ARTIFACT_ID=<X>"; exit 1; }
	@uv run python scripts/verify_share_envelope.py --boundary '$(ORIGIN)' --artifact-id '$(ARTIFACT_ID)'

# Hermetic E2E render harness (FRE-531 / ADR-0089 Addendum A · A7): builds real
# SRI-pinned /lib/ fixtures (KaTeX + Chart.js, fetched from the substitution-map
# CDN twins) then asserts they render under the EXACT artifact CSP directive set
# on Chromium + WebKit, that the inline export renders offline, and that paged.js
# runs eval-free under the eval-free CSP. The local serving origin rebinds the CSP
# host token to localhost — the live `make verify-envelope URL=...` (master,
# post-merge) closes that one-token gap on the real artifacts origin.
# One-time browser install: cd e2e/artifact-lib && npx playwright install --with-deps webkit chromium
verify-artifact-e2e:
	@uv run python scripts/build_e2e_artifact_fixtures.py --out e2e/artifact-lib/.fixtures
	@cd e2e/artifact-lib && npm ci --prefer-offline && npx playwright test

# ─── Backward-compat aliases ─────────────────────────────────────────────────

infra-up:
	@$(MAKE) up

infra-down:
	@$(MAKE) down

# ─── Local dev ───────────────────────────────────────────────────────────────

dev:
	@uv run uvicorn personal_agent.service.app:app --reload --port 9000

# ─── VPS deploy (run from Mac — SSH to VPS) ──────────────────────────────────

deploy:
	@bash infrastructure/scripts/deploy.sh

build:
	@bash infrastructure/scripts/deploy.sh --build

build-full:
	@bash infrastructure/scripts/deploy.sh --full

vps-bootstrap:
	@$(MAKE) build-full

# ─── Cloudflare tunnel (VPS cloudflared container) ───────────────────────────
# Works from the VPS (runs docker compose directly) or from a dev machine
# (SSHes in). Set VPS_SSH_HOST in your environment for the latter.

_tunnel-guard:
	@[ "$(_ON_VPS)" = "1" ] || [ -n "$(SSH_HOST)" ] || \
	  { echo "ERROR: VPS_SSH_HOST is not set — required to reach the VPS from this machine"; exit 1; }

# `docker compose start cloudflared` starts its stopped dependencies (caddy, then the gateway and the PWA;
# measured on a scratch project, FRE-1852). So the start goes through harness.sh, which adds --no-deps
# while Hermes is active.
tunnel-up: _tunnel-guard
	@$(HARNESS_EXEC) up cloudflared

tunnel-down: _tunnel-guard
	@$(CLOUD_EXEC) stop cloudflared

tunnel-status: _tunnel-guard
	@$(CLOUD_EXEC) ps cloudflared

# ─── Tests ───────────────────────────────────────────────────────────────────
# SAFE for agents and CI:
test:
	@uv run python -m pytest -m "not integration" -q

# REQUIRES PERSONAL_AGENT_INTEGRATION=1 — fires real LLM calls (3-10 min, GPU-intensive).
# Do NOT run from an AI agent session without explicit user instruction.
test-integration:
	@if [ "$$PERSONAL_AGENT_INTEGRATION" != "1" ]; then \
		echo "ERROR: Set PERSONAL_AGENT_INTEGRATION=1 to run integration tests."; \
		echo "       These tests fire real LLM calls and require a live inference server."; \
		echo "       Example: PERSONAL_AGENT_INTEGRATION=1 make test-integration"; \
		exit 1; \
	fi
	@uv run python -m pytest -m "integration" -q

# PWA unit tests via Vitest (FRE-400 WS2 — added in PR2).
# Requires Node.js and seshat-pwa/package-lock.json to be present.
test-pwa:
	@cd seshat-pwa && npm ci --prefer-offline && npx vitest run

# PWA browser e2e tests via Playwright (FRE-400 WS3 — added in PR3).
# Runs headless Chromium; builds + serves the PWA automatically.
# One-time browser install: cd seshat-pwa && npx playwright install --with-deps chromium
test-pwa-e2e:
	@cd seshat-pwa && npm ci --prefer-offline && npx playwright test

# Runs the unit tests only (same as 'test') — eval harness excluded.
test-all:
	@uv run python -m pytest -m "not integration" -q

# Eval harness script tests — pure unit tests of analysis/reporting scripts.
# No live infrastructure required. Always green, run on demand.
test-eval:
	@uv run python -m pytest tests/evaluation/ -m "not integration" -q

# REQUIRES PERSONAL_AGENT_EVAL=1 — fires 100+ LLM calls (~60-90 min, GPU-intensive).
# Do NOT run from an AI agent session without explicit user instruction.
eval:
	@PERSONAL_AGENT_EVAL=1 uv run python -m tests.evaluation.harness.run $(EVAL_ARGS)

# ─── Agent self-diagnosis recovery ───────────────────────────────────────────
# Wave 1.1 — survey ES + Neo4j; reuses ConsolidationQualityMonitor.
eval-recovery-survey:  ## Run the recovery survey (no /chat traffic). DAYS=7 default.
	@uv run python scripts/eval/recovery_survey.py --days $(or $(DAYS),7)

# Wave 1.2 — drive prompts through /chat and capture per-trace artifacts.
# Args: RUN=<id> required. PROFILE=baseline|recovery (metadata only). PROMPT=<id> for single-prompt.
eval-recovery:  ## Run the recovery harness. RUN=<id> required.
	@if [ -z "$(RUN)" ]; then echo "RUN=<id> is required"; exit 2; fi
	@uv run python scripts/eval/recovery_harness.py \
		--run-id $(RUN) \
		--profile $(or $(PROFILE),baseline) \
		$(if $(PROMPT),--prompt $(PROMPT))

# ─── Probe turns (FRE-1888) ─────────────────────────────────────────────────────
# Send one test turn as the probe user, and read it back with read-only credentials.
# docs/guides/PROBE_TURNS.md. The credentials of the probe client are in a 0600 file on the host
# (PROBE_CREDENTIALS, default ~/.config/seshat-probe/credentials). No secret is in argv: the
# message goes through the environment of the recipe shell, the passwords through stdin.
probe-turn:  ## Send one probe turn. MSG="..." required; SESSION=<uuid> MODEL=<key> TIMEOUT=<s, default 240> TZ_NAME=<iana> POSITION=lat,lon,acc optional. Exit 1 when MODEL is not adopted.
	@if [ -z "$$MSG" ]; then echo 'MSG="..." is required'; exit 2; fi
	@uv run python -m scripts.probe.live_turn --message="$$MSG" \
		$(if $(SESSION),--session "$(SESSION)") \
		$(if $(MODEL),--model "$(MODEL)") \
		$(if $(TIMEOUT),--timeout "$(TIMEOUT)") \
		$(if $(TZ_NAME),--timezone "$(TZ_NAME)") \
		$(if $(POSITION),--position "$(POSITION)") \
		$(if $(PROBE_CREDENTIALS),--credentials "$(PROBE_CREDENTIALS)")

# Send one turn through the real PWA in a headless browser, as the probe user (FRE-1919).
# docs/guides/PROBE_TURNS.md. The browser library is the Playwright of seshat-pwa (its lock pins it).
# No secret is in argv or in the environment: the Python side reads the credentials file and hands
# them to the browser process on stdin. One browser at a time (a lock inside the script).
probe-browser:  ## Send one probe turn through the real PWA. MSG="..." required; SESSION=<uuid> TIMEOUT=<s, default 240> VIEWPORT=WxH optional.
	@if [ -z "$$MSG" ]; then echo 'MSG="..." is required'; exit 2; fi
	@test -d seshat-pwa/node_modules/playwright || (cd seshat-pwa && npm ci --prefer-offline --no-audit --no-fund)
	@uv run python -m scripts.probe.browser_turn --message="$$MSG" \
		$(if $(SESSION),--session "$(SESSION)") \
		$(if $(TIMEOUT),--timeout "$(TIMEOUT)") \
		$(if $(VIEWPORT),--viewport "$(VIEWPORT)") \
		$(if $(PROBE_CREDENTIALS),--credentials "$(PROBE_CREDENTIALS)")

probe-read:  ## Read a probe turn back (ES as seshat_tools_ro, Postgres as grafana_ro). TRACE=<id> required.
	@if [ -z "$$TRACE" ]; then echo "TRACE=<id> is required"; exit 2; fi
	@# Only the first line of a pass entry is the password: an entry can hold more lines.
	@{ printf '%s\n' "$$(pass show seshat/ES_TOOLS_RO_PASSWORD | head -n1)"; \
	   printf '%s\n' "$$(pass show seshat/GRAFANA_RO_PASSWORD | head -n1)"; } \
	  | uv run python -m scripts.probe.read_back --trace="$$TRACE"

# ─── Phase D — Skill Routing Eval (analysis only) ────────────────────────────
# ADR-0156 D2 (FRE-1577) deleted the routing modes the cells compared, so the run
# targets are gone. Stored runs can still be analysed:
# make eval-skill-routing-analyse CELL=cloud-keyword RUN=run1

SKILL_EVAL_DIR := telemetry/evaluation/EVAL-skill-routing-2026-05

eval-skill-routing-analyse:  ## Analyse a stored skill routing eval run. CELL=<id> RUN=<id> required.
	@if [ -z "$(CELL)" ] || [ -z "$(RUN)" ]; then echo "CELL=<id> RUN=<id> required"; exit 2; fi
	@uv run python scripts/eval/skill_routing_analysis.py \
		--run-dir $(SKILL_EVAL_DIR)/$(CELL)-$(RUN)

# Flexible test targets (run from project root so uv uses project env)
test-file:
	@uv run pytest $(or $(FILE),tests/test_tools/test_self_telemetry.py)

test-verbose:
	@uv run pytest -m "not integration" -v

test-k:
	@uv run pytest -m "not integration" -k "$(K)"

test-cov:
	@uv run pytest -m "not integration" --cov=src/personal_agent --cov-report=term-missing

# ADR-0156 AC-1 (FRE-1575): every line that builds a tool failure must be executed by a test.
# Runs the unit suite under coverage (7+ min), then the check CI runs.
tool-failure-coverage:
	@uv run --with "pytest-cov==7.1.0" python -m pytest -m "not integration" -q \
		--cov=src/personal_agent/tools \
		--cov=src/personal_agent/mcp --cov=src/personal_agent/orchestrator \
		--cov-report=json:coverage-tools.json
	@uv run python scripts/check_tool_failure_coverage.py coverage-tools.json

# ─── Sandbox image ────────────────────────────────────────────────────────────

sandbox-build:  ## Build the Python sandbox image for run_python
	docker build -t seshat-sandbox-python:0.3 docker/sandbox/ -f docker/sandbox/Dockerfile.python

# ─── Development agent images (ADR-0159, FRE-1682) ────────────────────────────

dev-agent-build:  ## Build the ten dev-agent images (check, agent, fetch, handoff, agent proxy, fetch proxy, rust check, rust agent, go check, go agent)
	docker build -t seshat-dev-check:0.1 --target check --build-context csp=e2e/artifact-lib \
		-f docker/dev-agent/Dockerfile.browser docker/dev-agent/
	docker build -t seshat-dev-agent:0.1 --target agent --build-context csp=e2e/artifact-lib \
		-f docker/dev-agent/Dockerfile.browser docker/dev-agent/
	docker build -t seshat-dev-fetch:0.1 --target fetch --build-context csp=e2e/artifact-lib \
		-f docker/dev-agent/Dockerfile.browser docker/dev-agent/
	docker build -t seshat-dev-handoff:0.1 -f docker/dev-agent/Dockerfile.handoff docker/dev-agent/
	docker build -t seshat-dev-proxy:0.1 -f docker/dev-agent/Dockerfile.proxy docker/dev-agent/
	docker build -t seshat-dev-fetch-proxy:0.1 --build-arg SQUID_CONF=squid-fetch.conf \
		-f docker/dev-agent/Dockerfile.proxy docker/dev-agent/
	# The Rust images (ADR-0159 Amendment 2; FRE-1964). The agent target copies the OpenCode binary and config
	# from the agent image above, so that build must come first.
	docker build -t seshat-dev-rust-check:0.1 --target rust-check \
		-f docker/dev-agent/Dockerfile.toolchains docker/dev-agent/
	docker build -t seshat-dev-rust-agent:0.1 --target rust-agent \
		--build-context agent=docker-image://seshat-dev-agent:0.1 \
		-f docker/dev-agent/Dockerfile.toolchains docker/dev-agent/
	# The Go images (FRE-1967). The go-check target copies /usr/local/go from the pinned golang image, which
	# the first build pulls by digest (1.3 GB; B7.2), so the image has no tag. After the build, read its id with
	# docker image ls golang and remove it with docker rmi <id>.
	docker build -t seshat-dev-go-check:0.1 --target go-check \
		-f docker/dev-agent/Dockerfile.toolchains docker/dev-agent/
	docker build -t seshat-dev-go-agent:0.1 --target go-agent \
		--build-context agent=docker-image://seshat-dev-agent:0.1 \
		-f docker/dev-agent/Dockerfile.toolchains docker/dev-agent/

dev-agent-toolkit:  ## Fill the dev-agent toolkit volume from the pinned /lib/ bytes in R2, with a SHA-384 check (FRE-1751)
	uv run python -m scripts.fill_dev_agent_toolkit

dev-agent-verify:  ## Live check of the dev-agent network, proxy and images (ARGS="--compose-project <p> --up --down")
	uv run python -m scripts.verify_dev_agent_images $(ARGS)

dev-broker-verify:  ## Live check of the dev-agent broker: inspect, port scans, relay and role refusals
	uv run python -m scripts.verify_dev_broker

# ─── One-shot maintenance ─────────────────────────────────────────────────────

backfill-participated-in:  ## one-shot backfill of (:Person)-[:PARTICIPATED_IN]->(:Turn) edges (FRE-343)
	uv run python -m scripts.backfill_participated_in

# ─── Joinability probe (ADR-0074 Phase 5 / FRE-376) ──────────────────────────

joinability-probe:  ## Run one joinability probe walk against the current substrates
	uv run python -m scripts.monitors.joinability_probe $(ARGS)

joinability-status: ## 7-day green-gate verdict from agent-monitors-joinability-* (exit 0 on green)
	uv run python -m personal_agent.observability.joinability.status_cli $(ARGS)

cache-erosion-status: ## Jaccard prefix-hash stability for monitored callsites (exit 0 = stable)
	uv run python -m scripts.monitors.cache_erosion_monitor $(ARGS)

# ─── Prompt corpus ────────────────────────────────────────────────────────────

render-prompt-corpus:
	@uv run python scripts/render_prompt_corpus.py

# FRE-1614: the capture files live on the gateway's telemetry volume, so the viewer
# runs inside the container. ARGS: --last | --trace <id> | --session <id>, plus --full.
prompt-show:  ## Show captured model-call prompts (ARGS="--last" | "--trace <id>")
	@docker exec cloud-sim-seshat-gateway /app/.venv/bin/python -m personal_agent.telemetry.prompt_debug_viewer $(or $(ARGS),--last)

# ─── Code quality ─────────────────────────────────────────────────────────────

mypy:
	@uv run mypy src/

ruff-check:
	@uv run ruff check src/

ruff-format:
	@uv run ruff format src/

# ─── Test infrastructure (FRE-375) ───────────────────────────────────────────
# Isolated substrate for the test suite (separate ports and volumes from prod).
# See docker-compose.test.yml for port mapping.

TEST_COMPOSE := docker compose -f docker-compose.test.yml

# FRE-1979: an integration test run starts the stack by itself, and a timer stops it after 30 idle minutes
# (docker/test-stack/). This target starts it by hand and keeps it up for HOLD minutes more (default 0):
# `make test-infra-up HOLD=240` to look at the data for four hours. A stop keeps the volumes.
test-infra-up:          ## Start isolated test infra (Postgres:5433, ES:9201, Neo4j:7688); HOLD=<min> keeps it up
	@python3 scripts/infra_test_stack.py ensure --hold-minutes $(or $(HOLD),0)

test-infra-down:        ## Stop and remove test infra containers
	@$(TEST_COMPOSE) down

test-infra-reset:       ## Stop, remove containers AND volumes (full reset)
	@$(TEST_COMPOSE) down -v

test-infra-ps:          ## Show test infra container status
	@$(TEST_COMPOSE) ps

# ─── Eval infrastructure (FRE-375) ───────────────────────────────────────────
# The eval stack uses docker-compose.eval.yml on top of docker-compose.cloud.yml.
# After FRE-375, eval services have their own isolated substrate.

# FRE-1372 (reopen): --env-file is a global `docker compose` flag — it must come
# BEFORE the subcommand (up/down), never after, or the CLI rejects it outright.
# Pinned to /opt/seshat/.env (never a relative path) so interpolation always reads
# the one real, current production file, regardless of which worktree's cwd
# `make eval-infra-up` runs from — a worktree's own `.env` is a stale, partial dev
# copy (verified missing several FRE-1372/FRE-1498 behaviour keys).
#
# FRE-1925: the path is a variable, so the Mac stack can read its own env file
# (`make eval-mac-up EVAL_ENV_FILE=<path>`). The default is the value that stood here before.
EVAL_ENV_FILE ?= /opt/seshat/.env
EVAL_ENV_ARG = --env-file $(EVAL_ENV_FILE)

# FRE-1542: the eval stack shares production's compose project name (`seshat`) on purpose —
# its volumes (`seshat_*_eval`) and its `cloud-sim` network, which carries the DNS name
# `caddy`, are project-scoped. Left to default, the project name follows the
# working directory (`build` in a worktree), which gives a worktree run empty eval volumes and
# an unreachable `caddy`. Pinned, so the stack is the same one from every directory.
#
# Every command below names eval services and passes `--no-deps`. Without it, `depends_on`
# pulled production's `searxng` (removed by FRE-1767) into the scope of an `up` (FRE-1344's `required: false` did not
# stop that on 2026-10-03: a worktree run recreated the live container with a bind mount that
# lacks the gitignored settings.yml). `--no-deps` also drops compose's wait for healthy
# substrate, so the substrate comes up first, with `--wait`, then the gateways.
#
# Before acting, a `--dry-run` of the same command is piped to `compose_plan_guard`, which
# refuses a plan that touches any container `docker-compose.eval.yml` does not define.
#
# FRE-1581: once the substrate is up, the production index templates go onto eval ES (:9202).
# Without them, eval ES maps event_type, level and trace_id as text, so a query written for
# production (a `term` on the field itself, as the skills teach) fails on eval.
EVAL_PROJECT ?= seshat
EVAL_COMPOSE := docker compose -p $(EVAL_PROJECT) -f docker-compose.cloud.yml -f docker-compose.eval.yml $(EVAL_ENV_ARG)
EVAL_SUBSTRATE := postgres-eval neo4j-eval elasticsearch-eval redis-eval
EVAL_GATEWAYS := seshat-gateway-control seshat-gateway-treatment

eval-infra-up:          ## Start eval infra (eval services only, --no-deps, plan guarded — FRE-1542; always rebuilds — FRE-1341: a cached image can silently serve stale code)
	@plan=$$($(EVAL_COMPOSE) up -d --no-deps --dry-run $(EVAL_SUBSTRATE) $(EVAL_GATEWAYS) 2>&1) \
	  || { printf '%s\n' "$$plan" >&2; exit 1; }; \
	printf '%s\n' "$$plan" | uv run python -m scripts.eval.compose_plan_guard || exit 1; \
	$(EVAL_COMPOSE) up -d --no-deps --wait $(EVAL_SUBSTRATE) || exit 1; \
	ES_URL=http://localhost:9202 bash scripts/setup-elasticsearch.sh || exit 1; \
	BUILD_FINGERPRINT=$$(uv run python -m scripts.eval.gateway_freshness --print-fingerprint) $(EVAL_COMPOSE) up -d --no-deps --build $(EVAL_GATEWAYS)

eval-infra-down:        ## Stop eval infra (plan guarded — FRE-1542)
	@plan=$$($(EVAL_COMPOSE) down --dry-run $(EVAL_GATEWAYS) $(EVAL_SUBSTRATE) 2>&1) \
	  || { printf '%s\n' "$$plan" >&2; exit 1; }; \
	printf '%s\n' "$$plan" | uv run python -m scripts.eval.compose_plan_guard --allow-empty-plan || exit 1; \
	$(EVAL_COMPOSE) down $(EVAL_GATEWAYS) $(EVAL_SUBSTRATE)

# ─── Eval stack on the Mac (FRE-1925) ────────────────────────────────────────
# The eval stack runs on the owner's MacBook next to the local model server. Read
# docs/reference/EVAL_STACK_MAC.md first. What these targets keep from the VPS ones:
#   * FRE-1542: a dry-run plan goes to compose_plan_guard before any real command, and every
#     command passes --no-deps. The Mac project loads docker-compose.eval.yml and
#     docker-compose.eval.mac.yml only. It never loads docker-compose.cloud.yml, so no production
#     service is in its scope at all.
#   * FRE-1341: the gateway is always built (`--build`) with the build fingerprint of the tree.
# What they add:
#   * every target refuses to run on a host that is not a Mac;
#   * EVAL_ENV_FILE must name the Mac env file (an existing file, never the production path);
#   * ONE gateway runs at a time (GATEWAY=control or GATEWAY=treatment). The model server takes one
#     request in flight, and the concurrency cap is per process. `eval-mac-up` stops the other.
# Env file: config/eval-mac.env.example lists every name. Build the real file outside the repository.
EVAL_MAC_PROJECT ?= seshat-eval-mac
# FRE-1992: the running production gateway, which `eval-parity-settings` reads (docker-compose.cloud.yml).
PARITY_PROD_GATEWAY ?= cloud-sim-seshat-gateway
GATEWAY ?= control
EVAL_MAC_COMPOSE = docker compose -p $(EVAL_MAC_PROJECT) -f docker-compose.eval.yml -f docker-compose.eval.mac.yml $(EVAL_ENV_ARG)
EVAL_MAC_GW = seshat-gateway-$(GATEWAY)
EVAL_MAC_OTHER_GW = $(if $(filter control,$(GATEWAY)),seshat-gateway-treatment,seshat-gateway-control)
EVAL_MAC_PORT = $(if $(filter control,$(GATEWAY)),9002,9003)
EVAL_MAC_CONTAINER = cloud-sim-seshat-gateway-$(GATEWAY)
EVAL_MAC_PREFLIGHT = \
	if [ "$$(uname -s)" != "Darwin" ]; then echo "REFUSED: the Mac eval targets run on a Mac only (this host is $$(uname -s))." >&2; exit 1; fi; \
	if [ "$(EVAL_ENV_FILE)" = "/opt/seshat/.env" ] || [ ! -f "$(EVAL_ENV_FILE)" ]; then echo "REFUSED: set EVAL_ENV_FILE to the Mac env file (it must exist, and it is never the production path)." >&2; exit 1; fi; \
	case "$(GATEWAY)" in control|treatment) ;; *) echo "REFUSED: GATEWAY must be control or treatment (one gateway at a time)." >&2; exit 1;; esac;

eval-mac-up:            ## Mac: start the eval substrate and ONE gateway (GATEWAY=control|treatment, EVAL_ENV_FILE=<mac env>); plan guarded, always rebuilds
	@$(EVAL_MAC_PREFLIGHT) \
	plan=$$($(EVAL_MAC_COMPOSE) up -d --no-deps --dry-run $(EVAL_SUBSTRATE) $(EVAL_MAC_GW) 2>&1) \
	  || { printf '%s\n' "$$plan" >&2; exit 1; }; \
	printf '%s\n' "$$plan" | uv run python -m scripts.eval.compose_plan_guard || exit 1; \
	$(EVAL_MAC_COMPOSE) stop $(EVAL_MAC_OTHER_GW) || exit 1; \
	$(EVAL_MAC_COMPOSE) up -d --no-deps --wait $(EVAL_SUBSTRATE) || exit 1; \
	ES_URL=http://localhost:9202 bash scripts/setup-elasticsearch.sh || exit 1; \
	BUILD_FINGERPRINT=$$(uv run python -m scripts.eval.gateway_freshness --print-fingerprint) $(EVAL_MAC_COMPOSE) up -d --no-deps --build --wait $(EVAL_MAC_GW)

eval-mac-down:          ## Mac: stop and remove the eval containers (the volumes stay); plan guarded
	@$(EVAL_MAC_PREFLIGHT) \
	plan=$$($(EVAL_MAC_COMPOSE) down --dry-run $(EVAL_GATEWAYS) $(EVAL_SUBSTRATE) 2>&1) \
	  || { printf '%s\n' "$$plan" >&2; exit 1; }; \
	printf '%s\n' "$$plan" | uv run python -m scripts.eval.compose_plan_guard --allow-empty-plan || exit 1; \
	$(EVAL_MAC_COMPOSE) down $(EVAL_GATEWAYS) $(EVAL_SUBSTRATE)

eval-mac-status:        ## Mac: container state, memory against the limits, and the build fingerprint of the gateway (GATEWAY=...)
	@$(EVAL_MAC_PREFLIGHT) \
	$(EVAL_MAC_COMPOSE) ps -a; \
	ids=$$($(EVAL_MAC_COMPOSE) ps -q); \
	if [ -n "$$ids" ]; then docker stats --no-stream --format 'table {{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}' $$ids; fi; \
	uv run python -m scripts.eval.gateway_freshness http://localhost:$(EVAL_MAC_PORT)

eval-mac-remove:        ## Mac: stop the stack AND delete its volumes (all eval data). Needs CONFIRM=yes
	@$(EVAL_MAC_PREFLIGHT) \
	if [ "$(CONFIRM)" != "yes" ]; then echo "REFUSED: this deletes the eval volumes. Run it again with CONFIRM=yes." >&2; exit 1; fi; \
	$(EVAL_MAC_COMPOSE) down -v

eval-mac-parity:        ## Mac: compare the copy with production, the 22 compose names AND all effective settings (FRE-1992). PROD_MANIFEST=<env manifest> PROD_SETTINGS_MANIFEST=<settings manifest>; PARITY_ARGS='--allow-dummy AGENT_OPENAI_API_KEY'. Prints no value
	@$(EVAL_MAC_PREFLIGHT) \
	if [ -z "$(PROD_SETTINGS_MANIFEST)" ] || [ -z "$(PROD_MANIFEST)" ]; then echo "REFUSED: set PROD_MANIFEST (make eval-parity-manifest) and PROD_SETTINGS_MANIFEST (make eval-parity-settings), both made on the VPS." >&2; exit 1; fi; \
	rc=0; \
	uv run python -m scripts.eval.eval_env_parity check --env-file $(EVAL_ENV_FILE) --against $(PROD_MANIFEST) $(PARITY_ARGS) || rc=1; \
	salt=$$(uv run python -m scripts.eval.eval_env_parity settings-salt --production $(PROD_SETTINGS_MANIFEST)) || exit 1; \
	$(EVAL_MAC_COMPOSE) run --rm --no-deps -T --entrypoint python $(EVAL_MAC_GW) -m personal_agent.config.settings_digest --salt "$$salt" 2>/dev/null \
	  | grep '^SETTINGS_DIGEST ' \
	  | uv run python -m scripts.eval.eval_env_parity settings-check --production $(PROD_SETTINGS_MANIFEST) --copy - $(PARITY_ARGS) || rc=1; \
	exit $$rc

eval-parity-manifest:   ## VPS: print the parity manifest of EVAL_ENV_FILE (non-secret values, salted digests of secrets). Keep it out of git and tickets
	@uv run --no-sync python -m scripts.eval.eval_env_parity manifest --env-file $(EVAL_ENV_FILE)

eval-parity-settings:   ## VPS: print salted digests of ALL effective settings of the running gateway (FRE-1992). No value. Keep it out of git and tickets
	@docker exec $(PARITY_PROD_GATEWAY) python -m personal_agent.config.settings_digest 2>/dev/null | grep '^SETTINGS_DIGEST '

eval-mac-isolation:     ## Mac: from inside the running gateway, production addresses must fail (AC-4). Targets: EVAL_ISOLATION_PROBE_TARGETS in the env or the env file
	@$(EVAL_MAC_PREFLIGHT) \
	uv run python -m scripts.eval.eval_mac_isolation --env-file $(EVAL_ENV_FILE) --container $(EVAL_MAC_CONTAINER)

# ─── Study infrastructure (FRE-838, ADR-0114 D1) ─────────────────────────────
# Isolated Neo4j+GDS sandbox for the decoupled associative-memory research
# study. Own network (not joined to cloud-sim/prod), own volume, own creds.
# See docker-compose.study.yml for isolation details.

STUDY_COMPOSE := docker compose -f docker-compose.study.yml

study-infra-up:          ## Start isolated study substrate (Neo4j+GDS :7691)
	@$(STUDY_COMPOSE) up -d

study-infra-down:        ## Stop study substrate
	@$(STUDY_COMPOSE) down

study-infra-reset:       ## Stop, remove containers AND volume (full reset)
	@$(STUDY_COMPOSE) down -v

study-infra-ps:          ## Show study substrate container status
	@$(STUDY_COMPOSE) ps
