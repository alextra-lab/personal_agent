# Development agent: network, proxy and images

ADR-0159 (D3.3, D4.1, D4.2, D4.5, D2.1, D7.1, D7.3, D8.8). Ticket FRE-1682. The Rust images, hosts and
size watcher are Amendment 2, stage 2 (FRE-1964). The Go images, hosts and check are stage 5 (FRE-1967).

The gateway starts one agent container for each job. It also starts a check container and a handoff
container. This directory holds the images and the egress proxy. The container boundary is data in
`config/dev_agent/container_profiles.yaml`.

## Images

| Image | Built from | Holds | Network |
|-------|-----------|-------|---------|
| `seshat-dev-agent:0.1` | `Dockerfile.browser`, target `agent` | OpenCode (pinned), uv (pinned), git, Chromium, Playwright, CSP test server, probe | `dev-agent` |
| `seshat-dev-fetch:0.1` | `Dockerfile.browser`, target `fetch` | uv (pinned), the image's Python, probe, `fetch-env.py`. No OpenCode, no browser code. The Python check runs it (FRE-1827). | `dev-fetch` |
| `seshat-dev-check:0.1` | `Dockerfile.browser`, target `check` | Chromium, Playwright, CSP test server, probe, `py-check.py` | none |
| `seshat-dev-handoff:0.1` | `Dockerfile.handoff` | git, `handoff-bundle.sh` | none |
| `seshat-dev-rust-check:0.1` | `Dockerfile.toolchains`, target `rust-check` | Debian slim, Python 3, gcc, libc6-dev, Rust 1.100.1 (rustc, cargo, clippy, rustfmt), probe. No Node, no browser, no rustup, no git. The fetch step and the check steps of a Rust job run it (stage 3). | none, or `dev-fetch` for the fetch step |
| `seshat-dev-rust-agent:0.1` | `Dockerfile.toolchains`, target `rust-agent` | `rust-check` + git + the OpenCode binary and `opencode.json` of `seshat-dev-agent:0.1` | `dev-agent` |
| `seshat-dev-go-check:0.1` | `Dockerfile.toolchains`, target `go-check` | Debian slim, Python 3, Go 1.27.5 (`/usr/local/go`, copied from the official `golang` image by digest), probe. No gcc, no cgo, no Node, no browser, no git. The fetch step and the check steps of a Go job run it (stage 5). | none, or `dev-fetch` for the fetch step |
| `seshat-dev-go-agent:0.1` | `Dockerfile.toolchains`, target `go-agent` | `go-check` + git + the OpenCode binary and `opencode.json` of `seshat-dev-agent:0.1` | `dev-agent` |
| `seshat-dev-proxy:0.1` | `Dockerfile.proxy` | Squid, `squid.conf` | `dev-agent` and `dev-agent-egress` |
| `seshat-dev-fetch-proxy:0.1` | `Dockerfile.proxy` with `--build-arg SQUID_CONF=squid-fetch.conf` | Squid, `squid-fetch.conf` | `dev-fetch` and `dev-fetch-egress` |

Build all ten: `make dev-agent-build`. The two proxies also build with `docker compose up` because they are compose services.
The Rust and Go agents copy the OpenCode binary from `seshat-dev-agent:0.1` through a named build context
(`--build-context agent=docker-image://seshat-dev-agent:0.1`), so that image must exist first. The Makefile builds it
first. The OpenCode pin stays one value.

### The Rust images (ADR-0159 Amendment 2, B2, B7; FRE-1964)

`Dockerfile.toolchains` builds both on `debian:trixie-slim` (the digest of `Dockerfile.handoff`). A download stage
fetches the five archives of Rust 1.100.1 from `static.rust-lang.org`, checks each SHA-256, and installs them into a
staging folder. Only that folder reaches the images, so they hold no `curl` and no `xz`. To move the version, change
`RUST_VERSION`, `RUST_DIST_DATE` and the five `RUST_SHA256_*` values together (the inventory entry `rust-toolchain` holds
the version).

| Image | Unpacked (layer sum) | Limit (AC-18) |
|-------|----------------------|---------------|
| `seshat-dev-rust-check` | 1,009 MB | 1,200 MB |
| `seshat-dev-rust-agent` | 1,395 MB | 1,600 MB |

Measure the unpacked size with the sum of the layer sizes (`docker history --human=false --format '{{.Size}}'`),
which `make dev-agent-verify` does. Do not use `docker image inspect --format '{{.Size}}'` on a host with the containerd
image store: it adds the compressed blobs and reads about 35 percent high (1.36 GB and 1.92 GB for these two).

The images use `python3`, not `python3-minimal`: the probe needs `ssl`, `http.client` and `urllib`, which `python3-minimal`
lacks (18 MB more). `/build/tmp` exists in the image, so a fresh `/build` volume starts with the right owner and `TMPDIR` works.

The profiles are `rust_agent`, `rust_check` and `rust_fetch` in `config/dev_agent/container_profiles.yaml`. The check
image runs the fetch step too (profile `rust_fetch`, on `dev-fetch`). A Rust job starts since stage 4 (FRE-1966): see
"The Rust job" below.

### The Rust publish check (ADR-0159 Amendment 2, B5; FRE-1965)

Two scripts in the check image (so also in the agent image) run the check. The gateway side is
`personal_agent.dev_agent.toolchain_check`, `DockerLauncher.*_toolchain_*` and `GitHubRepoPipeline._check_rust`.

| Step | Container | Script | Time limit | Passes when |
|---|---|---|---|---|
| `fetch` | profile `rust_fetch`, on `dev-fetch`, `/input` (only `Cargo.lock`) and `/env` | `/opt/fetch/fetch-rust.py` | 200 s | every crate of the lock was downloaded from `static.crates.io`, its SHA-256 matches the lock, and it is vendored in `/env/vendor` |
| `build` | profile `rust_check`, no network | `/opt/check/rust-check.py build` | 840 s | `cargo build --all-targets --message-format short --locked --offline` exits 0 |
| `run` | same | `rust-check.py run` | 60 s | each `bin` target answers `--help` with exit 0 in 10 s (no `bin`: passes with "no binary") |
| `test` | same | `rust-check.py test` | 280 s | `cargo test --locked --offline` exits 0, at least one test passed, none failed |
| `clippy` | same | `rust-check.py clippy` | 560 s | `cargo clippy --all-targets --message-format short -- -D warnings` exits 0 |

The fetch script refuses a lock of another version than 3 or 4, any source but the crates.io registry, a name, version or
checksum that does not match a fixed pattern, and an archive with a link, an absolute path, `..`, a path outside
`<name>-<version>/`, a duplicate path or a file over 32 MiB. It builds the URL itself and never takes one from the lock.
It stops at 170 s, at 1,500 crates, and at 1 GiB or 100,000 files. A failed fetch runs no other step, and a failed `build`
runs no step after it. The check steps share one `/build` volume. The script stops a step that fills `/build` past 3 GiB.

Cargo reads `.cargo/config.toml` from its working folder and the folders above it, not from the folder of `--manifest-path`.
So `rust-check.py` starts cargo in `/opt/check` (read-only root of the image) and names the repo with `--manifest-path`: no
config file of the repo is read, and no step can leave one where a later step reads it. Every call also passes two
`--config` arguments that replace crates.io with `/env/vendor`. Every step prints a last line `resources: ...` with its time,
the peak memory of its cgroup (this includes the page cache), the resident size of its largest process, and the size of
`/build`. The fetch step prints the peak memory of its cgroup. The check runs only on the repo of a job: a `rust` job cannot
start yet.

The live test `tests/personal_agent/dev_agent/test_fre1965_rust_check_live.py` runs the seeded repos of AC-20 and a good
program with `clap` and `serde` in real containers on its own network. With `SESHAT_LIVE_RUST_REQWEST=1` it also runs the
`reqwest` program and prints its time, memory and disk use.

### The Go images (ADR-0159 Amendment 2, B2, B7; FRE-1967)

`Dockerfile.toolchains` builds both on the same Debian digest. A stage `go-dist` is the official `golang:1.27.5-trixie`
image, pinned by tag and digest. Only `/usr/local/go` is copied from it, so the images hold no `apt` Go and no C compiler. The
build runs `go version` and requires `go version go1.27.5 linux/amd64`. To move the version, change the `FROM golang:` line (tag
and digest together) and `ARG GO_VERSION` (inventory entries `go-toolchain-image` and `go-version`).

| Image | Unpacked (layer sum) | Limit (AC-18) |
|-------|----------------------|---------------|
| `seshat-dev-go-check` | 435 MB | 500 MB |
| `seshat-dev-go-agent` | 821 MB | 950 MB |

The four toolchain images share the layers of their base and of the Python 3 install. Counted once, the four images are about
1.78 GB (an estimate from the layer sums, not a measurement of the shared layers). AC-18 allows 2.4 GB. `make dev-agent-verify` checks each image against its own limit and does not add the four
together.

The `golang` image (1.3 GB) is only a build source. `make dev-agent-build` pulls it by digest, so it is stored with no tag. After
the build, remove it with `docker image ls golang` (read the id) and `docker rmi <id>`. BuildKit can keep the layers in its
build cache.

The profiles are `go_agent`, `go_check` and `go_fetch`. The environment of each is the list of B3.4. All three set
`GOTOOLCHAIN=local`, so Go never downloads a toolchain, and a `go` or `toolchain` line that asks for a newer one fails at once
(`go.mod requires go >= 1.99 (running go 1.27.5; GOTOOLCHAIN=local)`). The agent leaves `GOFLAGS` unset so that `go get` can
write `go.mod` (B3.2 says `-p=2`, B3.4 says unset: this follows B3.4). A Go job starts since stage 6 (FRE-1968): see "The Go job" below.

### The Go publish check (ADR-0159 Amendment 2, B6; FRE-1967)

The same gateway code runs the check of a Rust job and of a Go job (`ToolchainSpec` in `toolchain_check.py`). Go differs in the
files, the steps and the scripts.

| Step | Container | Script | Time limit | Passes when |
|---|---|---|---|---|
| `fetch` | profile `go_fetch`, on `dev-fetch`, `/input` (only `go.mod` and `go.sum`) and `/env` | `/opt/fetch/fetch-go.py` | 200 s | `go mod download` exits 0 with `GOSUMDB=off` and a read-only `/input`: every module has a line in `go.sum`, and the hash matches |
| `build` | profile `go_check`, no network | `/opt/check/go-check.py build` | 280 s | `go build -buildvcs=false -o /build/bin/ ./...` exits 0, then the same with `GOOS=darwin GOARCH=arm64 -o /build/bin-darwin-arm64/` exits 0 and makes a Mac file for each program (FRE-1968). The two builds share the limit |
| `vet` | same | `go-check.py vet` | 120 s | `go vet ./...` exits 0 |
| `run` | same | `go-check.py run` | 30 s | each `main` package answers `--help` with exit 0 in 10 s (no `main`: passes with "no binary") |
| `test` | same | `go-check.py test` | 280 s | `go test -count=1 -json ./...` exits 0, at least one test passed, none failed, no result cached |

The fetch container gets two files, so no code of the repo runs there. The check steps run with `GOPROXY=off`,
`GOFLAGS=-mod=readonly`, `GOTOOLCHAIN=local`, `GOWORK=off` and `CGO_ENABLED=0` (the scripts set these again). A failed fetch runs
no other step. A failed build runs no `vet`, `run` or `test` step.

- The module cache is `/env/gomod`, mounted read-only in the check steps. A `vendor/` folder is ignored (`-mod=readonly`), so a
  changed copy of a module in `vendor/` does not change the result.
- Go uses `go.sum` as the checksum record, so the fetch step does not ask `sum.golang.org`. The host is allowed on the agent
  network for `go get` and `go mod tidy`.
- A `replace` to a folder of the repo fails in the fetch step, because only `go.mod` and `go.sum` are there. A `replace` to
  another module path is fetched through `proxy.golang.org` like any module. A path that the proxy does not know fails.
- cgo is off. A `.go` file that imports `"C"` is left out of the build. The build fails only when `main.go` imports `"C"` (no main
  package) or when other code needs a symbol from the file (`undefined: ...`). A cgo file that nothing needs does not fail the
  build.
- `go test -json` counts each `pass` event of a test. A package that does not compile gives a failed package with its compiler
  output. A result with `(cached)` fails the step.

The live test `tests/personal_agent/dev_agent/test_fre1967_go_check_live.py` runs the seeded repos of AC-21 and a program with
`chi` in real containers on its own network. It prints the time and memory of the program (`GOCHI-REPORT`).

### The size watcher (ADR-0159 B2.4, AC-22)

A named volume has no size cap. For a profile with `volume_caps_mb` (the Rust agent: `/build` 5 GiB), the supervisor starts
a watcher with the job (`personal_agent.dev_agent.volume_watch`). Every 15 seconds it runs one `docker exec` in the agent
container: `du -sk -x /build /workspace` and `cat /sys/fs/cgroup/memory.peak`. When `/build` is over its cap, the watcher
tells the lease keeper to stop the job with the reason `volume_too_large`. The supervisor then stops the container, runs the
save step, and ends the job as `failed` with that reason, as for any stop. At the end of the job the watcher logs the event
`dev_job_resource_peak` (peak memory, peak size of each path, number of reads). The peaks are samples. `/workspace` has no
cap, because the ADR names no number. A fast writer can pass the cap by some GB before the next read. A failed read is
logged (`dev_job_volume_read_failed`) and tried again, so one busy moment of Docker does not end the job. Three failed
reads in a row (a job that makes `du` slow, a `du` that the script kills after 40 s, or Docker that fails) stop the job
with the reason `volume_unreadable`: a job must not escape its cap by making the read fail.

## The network

- `dev-agent` is `internal: true`. It has no route to the internet, the data stores, Caddy or the gateway.
- Only `dev-agent-proxy` joins it from compose. The gateway starts the job containers on it.
- `dev-agent-egress` is the proxy's way out. Only the proxy joins it.
- The proxy tunnels HTTPS (`CONNECT`) to `registry.npmjs.org`, `pypi.org`, `files.pythonhosted.org`, `index.crates.io` and `static.crates.io` on port 443 (PyPI: ADR-0159 A4.1; crates: Amendment 2, B4.1; Go: `proxy.golang.org` and `sum.golang.org`, B4.1). It matches the host name only, never a subdomain. It refuses `crates.io`, `github.com`, `static.rust-lang.org` and the other hosts of B4.2. It also tunnels `proxy.golang.org` and `sum.golang.org` (Amendment 2, B4.1; stage 5). It refuses plain HTTP, other ports, other hosts and any IP address.
- The agent uses it through `HTTPS_PROXY=http://dev-agent-proxy:3128`.

### The fetch network (ADR-0159 A4.2, FRE-1825)

| Part | What it is |
|------|------------|
| `dev-fetch` | Internal network, like `dev-agent`, and apart from it. No container is on both. |
| `dev-fetch-egress` | The fetch proxy's way out. Only the fetch proxy joins it. |
| `dev-fetch-proxy` | A second Squid instance (`squid-fetch.conf`). The same rules as `squid.conf`, but the list holds only `pypi.org`, `files.pythonhosted.org` and `static.crates.io`. The npm registry and the crate index (`index.crates.io`) are refused. |
| fetch container | Profile `fetch` in `config/dev_agent/container_profiles.yaml`. It uses `HTTPS_PROXY=http://dev-fetch-proxy:3128`. The Python check starts it (FRE-1827). |

The fetch container cannot reach the agent's proxy, the broker or an agent container, because it has no
network in common with them. The launcher starts it on `dev-fetch` and never on `dev-agent`. The two proxy
config files differ by the npm host and the crate index only. A test pins both.

### uv (ADR-0159 A4.3)

The agent image and the fetch image hold one `uv`. It is the same pin as `Dockerfile.gateway` and
`config/third_party_inventory.yaml` (`uv-image`): version `0.13.12`, by tag and digest. Both images are built
from the same Playwright base image, so they have the same Python (`/usr/bin/python3`).

| Variable | Agent | Fetch | Why |
|----------|-------|-------|-----|
| `UV_PYTHON_DOWNLOADS` | `never` | `never` | No download of a Python build. The host that serves them stays blocked. |
| `UV_PYTHON_PREFERENCE` | `only-system` | `only-system` | `uv` uses only the image's Python. |
| `UV_CACHE_DIR` | `/workspace/.uv-cache` | `/tmp/uv-cache` | The agent's cache is in the workspace. The handoff exclude list of A2 must name it. |
| `UV_PROJECT_ENVIRONMENT` | not set | `/env/venv` | The fetch container builds the environment here. The check containers read it at the same path. |

Each value is in `ENV` of the Dockerfile stage and in `env_fixed` of the profile. The AC-3 probe compares
the container environment with `env_fixed`, so a variable that is in one place only fails the check. A
test compares the two. The `check` and `handoff` images set no `UV_` variable.

**Risk.** The agent can install any package from PyPI, as it can from npm. A package or a request can send
data to PyPI. The container boundary of D3 stays the control. The container holds only the two job credentials.

## Check the setup

```bash
make dev-agent-build
make dev-agent-verify ARGS="--compose-project <throwaway> --up --down --output report.json"
```

Use a throwaway project name. The script refuses `--up` and `--down` for the project `seshat`, because
`down` would stop production and `up` is a deploy. After a deploy, run it with no flag. It then uses the
running proxy of project `seshat`.

The script starts canary listeners on a separate network, on the production ports. It does not connect to
production containers unless you pass `--include-production-ips`. It runs the probe in a container built
from the spec, compares `docker inspect` with the spec, and runs the same probe on the canary network as a
control. A probe that never reaches anything proves nothing, so the control must see every canary.

The same script covers ADR-0159 AC-14. `--up` starts both proxies. These parts are new:

- `network` also requires `pypi.org` and `files.pythonhosted.org` through the agent's proxy (a verified TLS
  handshake and an HTTP answer). It requires the PyPI address as a literal, and PyPI on port 80, to be refused.
- `uv` runs `uv --version`, `uv python find` and `uv python list --only-installed` in the agent and the fetch
  container. The version must be the pin, `uv` must see only `/usr/bin` or `/usr/local/bin` Pythons, and the
  two containers must have the same interpreter (path, SHA-256 and `python3 -VV`). A seeded negative runs
  `uv python find` with `UV_PYTHON_PREFERENCE=only-managed`. It must fail, or the variable has no effect.
- `fetch` runs the probe set `--set fetch` in a fetch container on `dev-fetch`. Only the two PyPI hosts
  may answer. The npm registry (through the fetch proxy and directly), PyPI directly, PyPI on port 80,
  the code host, the metadata address, IP literals, the agent's proxy, a canary for the broker (port 8700)
  and a canary for an agent container (port 4096) must be refused. The last three are addresses on
  `dev-agent`, and each must fail at the network, not at name lookup. It also compares `docker inspect`
  of the fetch container with the `fetch` profile. That is the inspect report of the fetch container.
- `fetch_control` runs the same three isolation targets from an agent container on `dev-agent`. Each must
  answer there. Without it, a refusal from `dev-fetch` could mean only that the canary was down.

- `rust_images` (AC-18) measures the unpacked size of the two Rust images against the limits, and runs `rustc`, `cargo` and
  `cargo clippy` in both (rustc and cargo print the `RUST_VERSION` of `Dockerfile.toolchains`). It runs `opencode --version`
  in the agent image (the pin), and requires that neither image holds `node`, `npm`, `rustup`, `curl`, `wget`, `g++`, `cmake` or
  `pkg-config`, that the check image holds no `git` and no `opencode`, that the agent, check, fetch and handoff images of
  today hold no `rustc`, `cargo` or `go`, and that `fetch-rust.py` and `rust-check.py` are in both Rust images and parse.
- `rust_agent_network` (AC-19) runs the agent probe in a `rust_agent` container. `index.crates.io` and `static.crates.io`
  must answer, and `crates.io`, `static.rust-lang.org`, `go.dev`, `dl.google.com`, `storage.googleapis.com`, `golang.org`,
  both crate hosts on port 80 and the address of each allowed host as a literal must be refused.
- `rust_fetch` (AC-19) runs the fetch probe in a `rust_fetch` container (the check image). `static.crates.io`, `pypi.org` and
  `files.pythonhosted.org` must answer, and `index.crates.io`, `sum.golang.org`, the npm registry and the targets of AC-14 must be refused.
- `rust_limits` (AC-22, AC-18) starts a container of each Rust profile and reads `memory.max`, `cpu.max`, `cpu.weight`,
  `pids.max` and `oom_score_adj`, then compares `docker inspect` (flags, mounts, environment names) with the profile.

- `go_images` (AC-18) measures the unpacked size of the two Go images against 500 MB and 950 MB, and runs `go version` in both
  (it must print the `GO_VERSION` of `Dockerfile.toolchains`). It requires that neither image holds `node`, `npm`, `rustc`,
  `cargo`, `gcc`, `cc`, `curl` or `wget`, that the check image holds no `git` and no `opencode`, that the Rust images hold no
  `go`, and that `fetch-go.py` and `go-check.py` are in both Go images and parse.
- `go_agent_network` (AC-19) runs the agent probe in a `go_agent` container. `proxy.golang.org` and `sum.golang.org` must
  answer, and both on port 80 and the address of each as a literal must be refused. `go.dev`, `dl.google.com`,
  `storage.googleapis.com` and `golang.org` stay refused.
- `go_fetch` (AC-19) runs the fetch probe in a `go_fetch` container (the check image). `proxy.golang.org` must answer, and
  `sum.golang.org` and the targets of AC-14 must be refused.
- `go_limits` (AC-22, AC-18) starts a container of each Go profile and reads the same cgroup values as `rust_limits`.

AC-14 also names refusals of grants for the broker's database role. This script does not check them. See
`make dev-broker-verify`.

## Notes for the next tickets

- **OpenCode pin.** `config/dev_agent/container_profiles.yaml` (`opencode_version`) and `ARG OPENCODE_VERSION` in
  `Dockerfile.browser` hold the same value. A test fails if they differ. OpenCode 2.x is the npm package
  `@opencode/cli`. The command prints `opencode v<version>`.
- **Permission file.** `/etc/opencode/opencode.json` is `opencode.json` of this directory (FRE-1684). See "The job supervisor" below.
  `external_directory` is denied, except `/srv/artifact-lib/*` (FRE-1805): the page template sends the agent there for the toolkit, and OpenCode checks `external_directory` for `read` and for the paths of a `shell` command. `tests/personal_agent/dev_agent/test_opencode_permissions_live.py` asks a real server (no model) and checks that every other directory stays denied.
- **Toolkit mount.** The read-only toolkit volume mounts at `/srv/artifact-lib`. Do not mount at `/lib`: on the base image `/lib` is a symlink to `usr/lib`, and a volume there replaces the system libraries. The CSP server serves one root. To serve the toolkit under `/lib/`, link it into the root: `ln -s /srv/artifact-lib <root>/lib`.
- **Console message `webrtc`.** The production CSP has a `webrtc` directive. Chromium does not know it. It logs
  `Unrecognized Content-Security-Policy directive 'webrtc'` as a console error on every page. The publish check
  (D7.4, "zero console errors") must ignore that one message.
- **CSP manifest.** `csp-manifest.json` holds the placeholder origins. A test pins it to `expected_csp_directives()`.
  On a production host the real `frame-ancestors` origin differs. The check does not frame the page, so this does not change its result.
- **Chromium.** Playwright starts Chromium with `--no-sandbox` by default. The container is the boundary. `/dev/shm` is 64 MB, so tests pass `--disable-dev-shm-usage`.
- **Handoff.** `handoff-bundle.sh` sets every git setting that can run a program on the command line. The container has no network and no secret. Both layers apply.
- **Residual risk.** The proxy decides by the host name of the `CONNECT` target. It cannot read the encrypted tunnel.
  The agent can send data to `registry.npmjs.org`, `pypi.org`, `files.pythonhosted.org`, `index.crates.io`, `static.crates.io`, `proxy.golang.org` and `sum.golang.org`. It cannot send it anywhere else.
- **Observed on 2026-11-06.** On `dev-agent`, external names do not resolve (no DNS path out). A connection to the network's `.1` address on port 22 times out.

## The broker (FRE-1683)

`seshat-dev-broker` (in `docker-compose.cloud.yml`) runs `python -m personal_agent.dev_broker` from the gateway
image. It has two listeners, each on the broker's own address on one network:

| Network | Port | Listener | Authenticated by |
|---|---|---|---|
| `dev-agent` | 8700 | `POST /v1/chat/completions`, OpenAI-compatible, `stream` supported | the job token (`Authorization: Bearer`) |
| `cloud-sim` | 8701 | `/{method} /relay/{job_id}/{path}` to the job's OpenCode server, and `/healthz` | `X-Dev-Broker-Secret` |

Limits and models are in `config/dev_agent/broker.yaml`. The ledger is migration `0038_dev_broker.sql`.

### Models and providers (FRE-1808)

The routes are Qwen4 on the owner's Mac (FRE-1864), the owner's three paid build models and DeepSeek. The job's
model is the one that the owner picks on the card, and `default_model` when the card names none: the `dev_job` tool
has no model argument.

| Catalog key | Provider | Prompt cache | Cached price in the settled cost |
|---|---|---|---|
| `qwen4-35b-a3b` (default) | `slm_local`: the owner's Mac, through the Caddy model listener | The server's own prefix cache (`cache_prompt`). | None: a call costs 0. |
| `glm-5.3-scaleway` | Scaleway | None that the broker controls. The catalog records no cache for it. | None. Cached input bills at the full price, so a cached call is over-counted. |
| `claude_sonnet` | Anthropic | The client marks the system prompt, the last tool, and the last message of each call (four breakpoints at most). The tail marker is `cache_tail`, which only the broker asks for. | Read at 0.1x, write at 1.25x of the input price, from litellm's price map. |
| `gpt-6.1-sol` | OpenAI | Automatic for a stable prefix of 1,024 tokens or more. No marker. | Cached input at 0.05x, from litellm's price map. The tier above 272,000 tokens is in the map too. |
| `deepseek-v4.1-flash-scaleway` | Scaleway | Not used. | None. |

The broker holds one key for each provider that a model names: `AGENT_SCALEWAY_SECRET_KEY`,
`AGENT_ANTHROPIC_API_KEY` and `AGENT_OPENAI_API_KEY` (the names inside the container). Since FRE-1811 the keys are
the broker's own. Compose maps them from `DEV_BROKER_SCALEWAY_SECRET_KEY`, `DEV_BROKER_ANTHROPIC_API_KEY` and
`DEV_BROKER_OPENAI_API_KEY` in `.env`, and never from the gateway's `AGENT_*` keys. The broker refuses to start
if one is empty (it prints the container name and the `.env` name).
Its egress guard allows the three provider hosts and the host of the model server, and nothing else. The agent
container never holds a key.

**Qwen4 on the Mac (FRE-1864).** The broker reaches the model server at `AGENT_SLM_BASE_URL`, the same origin as the
gateway (`http://caddy:8600`, no `/v1`). Caddy holds the Cloudflare Access credential and adds it; the broker holds
none and sends no auth header. Compose sets the variable on the broker and adds `caddy` to its guard allowlist.
The guard matches a host, not a port, so it cannot tell the model listener (`:8600`) from the artifact listener
(`:8601`, which adds the Cloudflare credential). Caddy does: the broker has a pinned cloud-sim address
(`172.25.0.200`), and every Caddy listener except `:8600` imports `broker_refuse` before any routing and answers 403 to
that address (`config/cloud-sim/Caddyfile`). `tests/scripts/test_caddy_broker_refuse.py` pins the address against
the compose file and the import against every site, and proves the refusal on a scratch Caddy.
A model on a local provider costs 0 per call: the route reserves 0 and settles `Settled(0)` (also after an error,
so that nothing ends the job with `cost_unknown`), the job and month caps never stop it, and a missing price is not an
error for it (a cloud model with no price still is). The job time limit (3,600 s, the token's expiry) still applies.
A local call has its own limits (`local_*` in `broker.yaml`), because it costs nothing and the paid ones do not fit it:

| | Paid routes | A local model |
|---|---|---|
| Output tokens of a call | 8,192 (`max_output_tokens`), and the catalog's `max_tokens` | 32,768 (`local_max_output_tokens`). The catalog's 16,384 binds the chat, not this route (FRE-1983) |
| Call deadline | 150 s (`call_timeout_seconds`) | 720 s (`local_call_timeout_seconds`): an 80,000-token prefill (about 1.2 ms a token, 96 s) and 32,768 tokens at the slow end of 57 tok/s (575 s). The route passes it to the client as `timeout_s`, because the catalog's `default_timeout` (600 s) would end the call first |
| Prompt | the worst-case bound prices the reserve | above 80,000 tokens: 400 `context_length_exceeded`, so OpenCode compacts (`local_prompt_window_tokens`; an estimate of 3 bytes a token). Dense JSON runs at 2.5 bytes a token, so 80,000 x 1.2 + 1,024 + 32,768 = 129,792 fits the 131,072-token context; 98,304 did not |
| Calls in flight | no limit | 1 for each local provider, `local_max_concurrent_calls`: the gateway's primary model shares the 3 server slots. A call that waits more than 30 s gets 429 `model_busy` (OpenCode retries it) |

`opencode.json` gives the model `limit: {context: 80000, output: 32768}` (FRE-1983; the FRE-1864 measurement on the pinned
image showed that OpenCode accepts such a limit and sends `max_completion_tokens` equal to `output`). The values are the
broker's `local_prompt_window_tokens` and `local_max_output_tokens`, and a test pins them together. The file is baked into
the agent image (`seshat-dev-agent:0.1`, `Dockerfile.browser` target `agent`), so a change needs `make dev-agent-build`. The stale sweep and the shutdown wait use the longer deadline.
Compose gives the broker 3 minutes to stop, so a restart during a long local call settles that call as `cancelled`
at the sweep (0 spent).
The request is the one that the gateway sends for the standard effort level (`default` mode: thinking on, effort
`high`, `chat_template_kwargs` and the Qwen thinking sampler). OpenCode 2.2.5 and 2.6.6 send no `temperature`, `top_p` or
`reasoning_effort` for this model; the broker would drop a `temperature` (the mode owns it). The model server (Splash) gives each
request its own 131,072-token context, so a chat turn takes no room from a job (the earlier llama.cpp server pooled
one context across its slots with `--kv-unified`). Its router has no total limit for a streaming answer, and the local
client always streams.
**OpenCode's wait for the answer (FRE-1983, measured 2026-12-24 on `seshat-dev-agent:0.1`, OpenCode 2.6.6).** The broker
answers only when the model's answer is complete, so OpenCode sees no header and no byte for the whole call. OpenCode
has `headerTimeout` (milliseconds to wait for response headers; default 300,000, and 600,000 for a model id that
starts with `gemini` or `deepseek`) and `chunkTimeout` (between streamed chunks; default 900,000). The provider option
`timeout` has no default and does not change the header wait. A fake server on `127.0.0.1` in the agent image, which
sent nothing for the whole delay:

| Provider options | Delay of the fake server | OpenCode |
|---|---|---|
| none | 330 s | aborts at 300.0 s (`Timed out waiting for response headers`), sends the call again 2 to 7 s later; three retries at 305, 610 and 917 s, each aborted at 300 s; no answer is ever used |
| none | 700 s | the same |
| `timeout: 750000` | 330 s | the same: it aborts at 300.0 s |
| `headerTimeout: 750000` | 330 s | waits, takes the answer at 334 s, ends with exit 0 |
| `headerTimeout: 750000` | 700 s | waits, takes the answer at 704 s, ends with exit 0 |

So `opencode.json` sets `headerTimeout` to 750,000 ms, above `local_call_timeout_seconds` (720 s). Without it, a call
longer than 300 s was aborted by OpenCode and sent again while the first one still ran on the Mac. A test pins the
option above the broker's deadline. A change of the OpenCode version needs the measurement again.
The broker does not forward the agent's `temperature` to `claude_sonnet` and `gpt-6.1-sol`: their dialects
refuse a sampler, and the catalog mode owns it. `claude_sonnet` runs with adaptive thinking at effort `high`
and `gpt-6.1-sol` with reasoning effort `medium` (their `default` modes). Thinking and reasoning tokens count
as output, inside `max_output_tokens`.

What the route lets through (`request_filter.py`): function tools only, rebuilt from name, description,
parameters and `strict`; `tool_choice` as `auto`, `none`, `required` or a function of the request; messages with
the known keys only. Anything else is a 400 before a reserve (no hosted tool, no remote MCP server, no
message-level cache marker, no `$ref` in a tool schema: litellm would copy the target into each place that
points at it, after the prompt bound was counted). The broker also refuses to start if the price map has a
`tiered_pricing` table for one of its models (FRE-1810). The reservation uses the highest price that a call of its size can bill
(`worst_case.py`, FRE-1810): for Sonnet the five-minute cache write (1.25x input); for Sol a cache write of $2.50
and output of $10 per million tokens when the call's prompt bound is 272,000 tokens or less, and $5 and $15 above that.
For `claude_sonnet` the broker keeps the signed thinking blocks of each tool turn in memory (`thinking.py`,
bounded, lost on restart) and sends them back on the next call. If they are missing, that call and the rest of
the loop run with thinking off. A forced tool choice becomes `auto` on this model (Anthropic refuses it while
thinking is on).

### The broker runs only while a job needs it (ADR-0159, status of 2026-12-24; FRE-1984)

The broker holds about 440 MB and a job runs a few times a month, so the gateway starts it for a job and stops
it again (`dev_agent/broker_power.py`). `AGENT_DEV_BROKER_ON_DEMAND=false` turns the stop off: the broker then
runs all the time, as before. A start still happens before a job in that mode, so a broker that someone stopped
does not fail a job.

- **What the gateway does.** `docker start` and `docker stop -t 180` on the container named by
  `AGENT_DEV_BROKER_CONTAINER` (default `seshat-seshat-dev-broker-1`), and only if the container carries the compose
  label `seshat-dev-broker`: a wrong name never stops the gateway or the database. It never runs `create`, `up` or
  `build`. The weekly Docker prune removes build cache only (`scripts/docker-build-cache-prune.sh`), so it never
  removes the stopped container.
  Compose stays the only definition.
- **Start.** After the owner's approval and the claim of the job, and before the repo work, the gateway starts the
  container if it is down. It polls `/healthz` of the control listener once a second, up to
  `AGENT_DEV_BROKER_START_TIMEOUT_SECONDS` (120 s). Evidence: the production broker's log of its start on
  2026-12-22 (limit 0.5 CPU) shows 34 s from container start to `dev_broker_started`, and a probe container with
  the same limits imported everything in 26 s on 2026-12-24. Expect 30 to 35 s on a job's first start. The real
  time from start to `/healthz` is measured at the first live job If the start fails, the job ends `failed` with `broker_not_started` and the card says
  "The model service did not start". No token exists at that point, so no spend row changes. The gateway also stops
  the container, so the restart policy does not loop a broker that cannot start.
- **Stop.** On every scan (30 s) of a supervisor that runs no job. Only when the database shows no job in
  `queued`, `running`, `awaiting_budget`, `checking` or `delivering`, no call in `dev_job_calls` with status
  `reserved`, and `AGENT_DEV_BROKER_IDLE_STOP_SECONDS` (600 s) since the newest of: the last job end, the last
  call, the container's own start. Nothing is held in memory, so a gateway restart loses nothing. A gateway that
  restarts during a job sees the active job and stops nothing.
- **The race.** A Postgres advisory lock (`pg_advisory_xact_lock`, one transaction on its own connection) covers
  the start and the stop. The stop tries the lock without waiting, reads the database again inside it, and holds
  it during `docker stop`. A start waits for it. A job that starts during a stop waits, then starts the broker
  again. This holds for an old and a new gateway that overlap during a deploy.
- **A container that does not exist** is a failed start (`broker_not_started`). Create it once with
  `make up SERVICE=seshat-dev-broker` (master). **An image newer than the container**: `docker start` runs the
  container's old image, and the log says `dev_broker_image_newer`. A rebuild changes nothing until compose
  recreates the container (`make up SERVICE=seshat-dev-broker`).
- **Restart policy `unless-stopped`.** Docker documents that a container that was stopped is not restarted after
  a Docker daemon or host restart. A probe container of the broker image (2026-12-24) showed that a stopped
  container of this policy stays `exited`, keeps its networks in `docker inspect`, and starts again with
  `docker start`. The restart itself was not tried. A probe of a crashing container showed that the policy keeps
  `State.Running` true between two crashes, so the start reads `RestartCount` too and fails at the first restart.
  `docker compose up -d`, `make up`, `deploy.sh`, `harness.sh up` and `harness.sh switch seshat` start a stopped broker. That is fine: the next scan of the gateway stops it when the
  idle time is over (10 minutes from its start). A running broker at a host restart comes back and is stopped the
  same way. `harness.sh switch hermes` stops it with the other Seshat services. `harness.sh` lists it as
  `ON_DEMAND`: `status` prints it apart and never counts it as down, and `switch both` does not start the group
  because of it. The compose file did not change: the `stop_grace_period` of 3 minutes is the container's
  `StopTimeout`, and the explicit `-t 180` matches it.
- **Not stopped for ever, not left on for ever.** If the supervisor is off (`AGENT_DEV_AGENT_SUPERVISOR_ENABLED`
  not `true`) or the gateway is down, no one stops a broker that something started. Nothing starts it either. With
  the supervisor on, every scan looks at the real container, so a start by any route is ended.
- **While the broker is off.** The ledger and the cost gate hold their state in Postgres rows (the job and month
  spend, the gate's counters keyed by the window start), so a month or day boundary needs no running process.
  The gateway's own gate reaper expires every `budget_reservations` row after its TTL, the broker's included. The
  broker's sweep of stale `reserved` calls runs only while it runs, and the stop never happens while a call is
  `reserved`. A crash or a kill after the grace time can leave one: the broker's start now settles stale calls
  once **before** its listeners bind (`sweep_before_serving`), at the worst case, the same sum that the reserve
  holds. The thinking store of Sonnet is in memory and is lost at each stop: the next tool loop of that model
  runs once with thinking off (safe, documented above).
- **"Off" is normal here:** `make dev-broker-verify` (a stopped broker passes on the inspect and the database
  role, and says that the scans were skipped; start a job for the full check), `harness.sh status`, and the PWA
  card text. The gateway `/health` has no broker field and no Grafana rule reads the broker, so nothing else
  changes.

### First deploy (master)

1. Add the role `dev_agent` to the real `config/governance/budget.yaml`, as in `budget.yaml.example` (the role
   block and the `uncapped_roles` entry). Without it, the gateway refuses to start after its rebuild
   (`validate_role_totality`).
2. Apply `docker/postgres/migrations/0038_dev_broker.sql` with `AGENT_DATABASE_ADMIN_URL`. It creates the role
   `seshat_dev_broker` with no password, so nothing can log in as it before step 3.
3. Generate two values (`openssl rand -hex 32`). Put them in `/opt/seshat/.env` as `DEV_BROKER_DB_PASSWORD` and
   `AGENT_DEV_BROKER_CONTROL_SECRET`, and in `pass`. Then run
   `ALTER ROLE seshat_dev_broker PASSWORD '<DEV_BROKER_DB_PASSWORD>'`. The compose file defaults both to empty,
   so other services deploy without them, and the broker refuses to start (or to log in) until they are set.
   Since FRE-1811 the broker also needs three provider keys of its own in `.env` before its rebuild:
   `DEV_BROKER_ANTHROPIC_API_KEY`, `DEV_BROKER_OPENAI_API_KEY` and `DEV_BROKER_SCALEWAY_SECRET_KEY`. Each key
   comes from a workspace (Anthropic), a project (OpenAI) or an API key (Scaleway) that the owner made for the
   coding agent, with a spending limit at the provider. Do not copy the gateway's keys: the broker does not fall
   back to them, and it refuses to start if one is empty. Print names only, never the values.
4. Rebuild `seshat-gateway` (new `ModelRole`, the settings field, the `respond()` settle fix).
5. `docker compose -f docker-compose.cloud.yml up -d --build seshat-dev-broker`.
6. `make dev-broker-verify`. Every section of the report must be empty and `result` must be `PASS`.

### Notes for FRE-1684

- **Tokens.** `personal_agent.dev_broker.tokens.issue_job_token` (before the agent container starts) and
  `revoke_job_token` (first step of every end state) run on the gateway's pool. The broker's role cannot insert a
  token. The supervisor reads `dev_job_tokens.status` and `stop_reason` on each lease renewal.
- **Container name.** Name the agent container `agent_container_name(job_id)`
  (`personal_agent.dev_agent.container_spec`). The relay resolves that name and nothing else.
- **OpenCode provider.** Point OpenCode's OpenAI-compatible provider at `http://dev-broker:8700/v1`, with
  `SESHAT_JOB_TOKEN` as the API key and the job's catalog key (for example `glm-5.3-scaleway`) as the
  model id. Any other model id is refused.
- **Relay.** Send the OpenCode server password as `Authorization` through the relay. The relay forwards it and
  strips the control secret.
- **Spend.** `dev_job_spend` holds a job's committed and reserved spend. `dev_job_calls` is the per-call ledger.
  A call that stays `reserved` past the call limit plus 60 s (a failed settle, or a broker that died mid-call)
  is settled as `cancelled` by the broker's sweep, at start and every 60 s. Its worst case stays spent.
- **Errors.** A failure before the send (config, egress guard, a 10 s slot wait, the cost-gate database) or a
  4xx other than 408 from the provider settles at zero. A 5xx, a 408 or other timeout, or a connection lost after
  the send keeps the worst case (`provider_error`), because the provider may have billed. A settle that fails is
  logged, the answer still goes out, and the sweep settles the row at the worst case. Any other error after the answer keeps the
  worst case and stops the token with `cost_unknown`.
- **Refusals (A1, FRE-1826).** The caps live in the database: `dev_job_tokens.job_cap_usd` (it starts at
  `broker.yaml` `job_cap_usd`, USD 5) and `dev_month_caps` (a row only for a month with an approved step;
  `month_cap_eur` of `broker.yaml` is the base). A call that does not fit the room of either cap is refused with
  **403 `budget_step`**, and the token goes from `active` to `paused` in the same transaction. The status is 403
  because OpenCode 2.2.5 and 2.6.6 end the run on a 403 or 402, and **retries** a 429, a 5xx and a network error without
  ending the run (spike of FRE-1826). The supervisor then asks the owner (see "Budget steps" below). 429
  `cap_busy` refuses for now: only the worst cases of calls in flight cause it, and a retry can pass once they
  settle. It never pauses a token. A paused token refuses every model call with `budget_step`. A cost-gate
  refusal stops the token with `cost_gate_denied`, because OpenCode retries the 503 that it would get. The
  broker's role cannot change a cap: it can set the pause columns of a token and read `dev_month_caps`.
- **Window boundary.** No call starts within 180 s of 00:00 UTC (the 150 s call, its reserve and its settle).
- **Input.** Message content must be text (a string or `text` parts). Any other part is refused, because the
  worst case bounds text only.
- **Stop.** One signal handler stops both listeners. In-flight model calls get up to 160 s to finish and
  settle (`stop_grace_period: 3m`). An open relayed stream re-checks its job every 5 s and ends after
  revocation.
- **Stored cap overrides.** The broker's role has no grant on `settings_overrides` (ADR-0159 D4.4). Its cost gate
  enforces the file caps, not a cap that the owner stores in the PWA. Its own job and month caps still apply.

### Budget steps (ADR-0159 Amendment 1, A1; FRE-1826)

A job starts with a cap of USD 5. When the broker pauses its token, the run ends. The supervisor writes a row
to `dev_job_pauses`, moves the job to `awaiting_budget` and leaves the container as it is. The job card shows
the question with **Extend** and **Stop**. The owner's answer is one row of `dev_job_extensions`, unique for each
job and step.

- **Extend** adds the smallest multiple of USD 5 that fits the refused call (`broker.yaml` `budget_step_usd`).
  One gateway transaction writes the `extend` row, raises the job cap, upserts the month ceiling if the month
  lacked room, moves the token's expiry forward by the paused time, adds that time to
  `dev_jobs.paused_seconds` and sets the token to `active`. The supervisor then sends a second prompt in the
  same OpenCode session. Paused time does not count against the 3600 s limit.
- **Stop**, no answer in 15 minutes, a token stop (`cost_unknown`, `cost_gate_denied`) and recovery write a
  `stop` row. A late Extend then fails. The job saves its work and ends `cap_reached` (a token stop keeps its
  own reason).
- **The owner's Stop of a running job** (FRE-1948) is the Stop button of the job card, not a tool. The
  WebSocket message `DEV_JOB_STOP` carries the job id only. The gateway sets the token to `stopped` with the
  stop reason `owner_stop`. The broker refuses the next model call at once. The supervisor reads the stop at its
  next renewal (up to 30 s), saves the work, and ends the job `stopped_by_owner`. The answer on the card is
  `accepted`, `already_stopped`, `already_ended`, `not_started` (no token yet: try again), `finishing` (the
  agent has stopped already) or `not_found` (another owner's job). Migration 0051 comes first at a deploy.
- **The phone push** goes only if the question has no answer 60 s after the pause (A5).
- **The WebSocket message** `DEV_JOB_BUDGET_DECISION` carries the job, the step and the decision, and no amount.
  The server checks the owner and the session of the connection.
- **Audit.** For every job, `start_cap_usd` plus the sum of the job amounts of its `extend` rows equals
  `job_cap_usd`, and spend is at most that cap. Every pause row has one answer row, or its job still waits.
- **Deploy order.** (1) Apply `0046_dev_job_budget_steps.sql` as the admin role, after `0045`, with no job
  running. (2) Rebuild `seshat-dev-broker`: its code and `config/dev_agent/broker.yaml` are baked into the image
  (`COPY config/`), so a restart is not enough. (3) Rebuild `seshat-gateway`. (4) Build the PWA. If only one side
  is new: the new broker on a database without 0046 fails every call (it reads `job_cap_usd`), so never run it
  before the migration. An old broker on the new schema keeps the old EUR cap and its `call_too_large` and
  `cap_reached` refusals, and ignores the new columns. An old gateway with the new broker issues tokens with the
  column default (USD 5), but it does not know `paused`: the run ends and the job fails with `agent: failed`.

## The job supervisor (FRE-1684)

The gateway runs the supervisor (`personal_agent.dev_agent.supervisor`) when
`AGENT_DEV_AGENT_SUPERVISOR_ENABLED=true`. It is off by default. The job record is migration
`0039_dev_jobs.sql`.

- **Lease.** 2 minutes, renewed every 30 s. All work stops after 60 s with no renewal. Postgres time
  (`clock_timestamp()`) is the authority for the lease and the 30-minute limit.
- **Fence.** Every external action runs in a transaction that holds the job row's lock until the
  action returns, and is logged in `dev_job_actions`. Recovery takes jobs with `SKIP LOCKED`, so the
  lease cannot change hands during an action.
- **End state.** Revoke the token, remove the job's containers and volume, verify, then write the end
  state, in one fenced action. A failed cleanup leaves the job active until recovery cleans it.
- **Labels.** `seshat.dev_job=<job id>` and `seshat.dev_job.scope=<AGENT_DEV_AGENT_LABEL_SCOPE>` on
  the container and the workspace volume `seshat-dev-ws-<job id>`. Every listing filters on the scope.
- **OpenCode.** `opencode.json` is the config and the D2.4 permission file. The provider `seshat` is
  the broker route. The rules start with `* * deny` and contain no `ask`, because OpenCode 2.2.5 and 2.6.6 put
  the file's rules after its built-in rules (some of which ask) and the last match wins. Checked
  against `GET /api/agent` of a running server on 2026-11-07 and again on 2.6.6 on 2026-12-22. The file
  also sets `"automations": false` and `"warming": false` (FRE-1934): deny-all does not stop a prompt
  automation, and each run of one is a model call that nobody asked for. A test starts the image and
  checks both (`tests/personal_agent/dev_agent/test_opencode_live.py`).

### Deploy (master)

1. `make dev-agent-build`. The agent image now holds `opencode.json`.
2. Apply `docker/postgres/migrations/0039_dev_jobs.sql` with `AGENT_DATABASE_ADMIN_URL`.
3. Rebuild `seshat-gateway` and `seshat-dev-broker`. Leave the supervisor off.
4. Check: `docker inspect --format '{{.State.Health.Status}}' seshat-seshat-dev-broker-1` prints
   `healthy` (the health check no longer imports the cost gate). Since FRE-1984 a stopped broker is normal:
   the gateway stops it after 10 idle minutes.

Before the supervisor can run a job, the toolkit volume (`AGENT_DEV_AGENT_TOOLKIT_VOLUME`) must exist
with the pinned toolkit. Run `make dev-agent-toolkit` (FRE-1751) after `make dev-agent-build`:

1. The command reads each asset of `config/artifact_lib_manifest.json` from R2 (key `lib/<path>`).
2. It checks every file against its SHA-384 pin in `config/artifact_lib_substitution_map.json`. One bad
   file stops the command before it creates anything, and an older volume stays as it was.
3. It replaces the volume, writes `toolkit-manifest.json` with the toolkit digest, reads the volume
   back, and checks it again. A failure removes the new volume.
4. It prints the digest. The T5 publish check records that digest (ADR-0159 D7.5, FRE-1686).

Run it again after any change of a pin, or when the launcher reports a wrong toolkit volume. The
command needs `AGENT_R2_*` in the environment and refuses a volume that a container uses.

The launcher copies the files out of the volume before every job and checks them against the pins in
the committed config. A missing, changed or extra file stops the job (`DevAgentToolkitError`). The
check reads bytes, not a label, so a half-copied volume never reaches an agent.

### Notes for FRE-1686

- `GitHubRepoPipeline` (`personal_agent.dev_agent.repo_pipeline`) holds `prepare`, `handoff` and
  `advance_main` (FRE-1685). Add `check` and `deliver` to it. Do every external action through
  `fence.run(action, operation)`, and bound it: `SupervisorPolicy.action_timeout_seconds` cancels it.
  One step that must run longer passes `timeout=` to `fence.run` (ADR-0159 Amendment 2, B3.2). The row stays
  locked and the keeper does not renew meanwhile, so recovery skips the job (`SKIP LOCKED`).
- `deliver` must be idempotent (D9.8). Recovery calls it again for a job that crashed in `delivering`,
  and `advance_main` runs after it on both paths.
- Read `dist/` and `tests/` at the result commit from a clean mirror (`GitMirror.open()`, then
  `fetch` of `job/<job id>` with `host.remote(repo)`). Never read the workspace.
- Start the check container with the job label and the scope label, so `remove` and the orphan
  sweep find it.
- The page template (`config/dev_agent/page_template/`) pins `@playwright/test` 1.60.0 and serves
  `dist/` through `playwright/serve.mjs`. The check container has no network, so its image must hold
  `@playwright/test`. Change the template if the check needs another setup.

## Repos and the handoff (FRE-1685)

ADR-0159 D8. The gateway holds the GitHub App key and is the only party that writes to GitHub.

- **Repo.** `prepare` creates a private repo `<slug>-<8 hex of the job id>` in the organization
  (`page-…` for a build) and pushes the template commit to `main`. A fix of a page that the agent
  did not build adds the page as `dist/index.html`. A fix of an agent-built page continues that
  page's repo from the source job's result commit. The fix source is looked up by artifact id **and**
  by the job's user. A refused source ends the job `failed`/`source_not_found` and creates no repo.
- **Workspace.** The gateway clones the base in a temp dir and copies the tar into the new agent
  container with `docker cp -a` before it starts. The clone is on `job/<job id>` and has no remote.
- **Handoff.** `handoff-bundle.sh` never opens the workspace as a git repo. It reads the branch head
  as text, then bundles it from a new repo in `/tmp` that uses only the workspace's object store.
  The gateway fetches the bundle into a clean mirror (fsck on), requires that the head descends from
  the base, and refuses a symlink or submodule anywhere in the tree. Then it pushes
  `job/<job id>`, never by force. A missing or oversized `dist/index.html` does not stop the push
  (see "The save step" below). It ends the job as a result that is no page.
- **main.** After the publish, `advance_main` moves `main` only by fast-forward. `dev_jobs.main_moved`
  is `true`, `false` (main was not an ancestor, so it stayed), or `NULL` (unknown).
- **Token scope.** Repo creation uses `administration: write`. Git uses `contents: write` on one
  named repo. The token reaches git only as an environment header, never on a command line.

### The save step (ADR-0159 Amendment 1, A2; FRE-1822)

At every end state after the agent ran, the handoff keeps the agent's work on `job/<job id>`. This
holds for `failed`, `cap_reached`, `cost_unknown`, `timed_out`, `failed_check`, `stopped_by_owner` and a recovered job.
Only a job that passes its check moves `main`.

- **Two container runs.** `handoff-bundle.sh <branch>` bundles the agent's last commit. The gateway
  copies that bundle out and removes the run. Then `handoff-bundle.sh --save <branch>` runs in a new
  container with the same `handoff` profile. A save that fails, passes a limit or reaches the
  wall-clock limit never costs the commits. The job records `dev_jobs.save_problem`
  (`save_too_large` or `save_failed`), and the card says so.
- **What the save does.** It lists regular files with `find` (no `git add`, `status` or
  `ls-files` on the workspace, so no `.gitignore`, `.gitattributes` or filter applies). It leaves
  out links, any `.git` entry and every folder of a nested repo, files over 50 MB, and the folders
  of the exclude lists in `personal_agent.dev_agent.save_policy` (`node_modules`, `.venv`,
  `__pycache__`, the caches at any depth; `build`, `out`, `coverage` and similar at the top only).
  It sums the sizes before it hashes anything. It stops over 64 MB in total or over 20000 files.
  It hashes with `--no-filters`, lays the files over the last commit's tree with
  `update-index --index-info`, and writes one commit with a fixed author and fixed dates. Objects and
  the index go to `/out`. Nothing of the workspace is copied. The same work gives the same commit
  id. A path list line is `./<path>`, so git never reads a name that starts with a double quote as
  a quoted path. A name with a newline or a trailing carriage return is left out, and git skips a
  name that it refuses (`.GIT/x`, `git~1/x`).
- **A refused push.** When GitHub refuses the push of the save commit (a workflow file without the
  permission, push protection), the gateway pushes the first bundle's head and the job records
  `save_failed`.
- **Exit status.** 0 saved, 10 nothing to save, 12 too large, 3 other failure.
- **The gateway checks the save commit again.** It must have the first bundle's head as its only
  parent. Its changes must hold no link, no excluded path and no file over 50 MB.
- **A committed link** still refuses the whole head (`tree_has_link`). The save keeps a link that
  the last commit holds, so the gateway sees it.
- **Recovery.** A recovered job (`supervisor_restart`) saves its work before its cleanup, when its
  workspace volume still exists and the job has a repo and a base.

### Delete the repo of an old job (ADR-0159 D8.3; FRE-1976)

Only the owner's tap deletes a repo: the Delete button of the job card, or the `/projects` page. No tool and
no timer does. The page lists `GET /api/v1/dev-jobs` (the caller's jobs that have a repo).
`DELETE /api/v1/dev-jobs/{job_id}/repo` takes no body. The server reads the repo from the job row, and the row
must be the caller's.

- **Refusals.** `404` no such job of yours, or it has no repo. `409` the repo is deleted already, or a job that
  has not ended names it. `502` GitHub refused (for example the organization blocks the deletion, HTTP 403) or
  failed: nothing changed, and the text names the status. `503` the coding agent is not running.
- **GitHub.** `delete_repo` mints a token with `administration: write` and no repo list, reads the repo, refuses
  unless it is private in the organization, then deletes it. A 404 (read or delete) means that GitHub has no such
  repo. The job rows are marked and the answer is `already_gone`. This is also the retry after a delete that GitHub
  did and the database did not record.
- **After the delete.** `dev_jobs.repo_deleted_at` is set on every row of the owner that names the repo. The row,
  its cost and its history stay. A published page stays. A fix of that page refuses with `source_repo_deleted`.
- **A program download goes first (FRE-1975).** Between the GitHub call and the mark, the delete removes the
  object of each program of the owner's rows that name the repo, and the program rows go in the same statement
  that sets `repo_deleted_at`. If an object cannot be deleted, the answer is `502` and nothing is marked. The next
  tap finds no repo at GitHub (`already_gone`) and deletes the object again. A repo whose jobs hold a program
  needs the object store, or the delete refuses.
- **Restore.** GitHub can restore a deleted repo for 90 days. Only an owner of the organization can, in the
  organization settings. Seshat cannot.
- **Deploy.** Apply `0053_dev_jobs_repo_deleted_at.sql` (nullable column, no lock of note) BEFORE the gateway
  image: the job card query reads the column. Then rebuild `seshat-gateway` and `seshat-pwa`.
- **Live check (owner's word first).** The server deletes only a repo that a job row of the owner names. So the
  check needs a new empty private repo named `page-<two words>-<8 hex>`, and one `dev_jobs` row (state `failed`)
  that names it. Delete it from `/projects`. Then check on GitHub that it is gone, and that the row has
  `repo_deleted_at`. The PR of FRE-1976 holds the exact steps.

### Deploy (master)

1. Rebuild the handoff image: `make dev-agent-build` (the new `handoff-bundle.sh`).
2. Apply `docker/postgres/migrations/0040_dev_jobs_main_moved.sql` with `AGENT_DATABASE_ADMIN_URL`.
   FRE-1822 adds `0044_dev_jobs_save_problem.sql`. Apply it BEFORE the gateway image of FRE-1822 runs.
3. Put the four GitHub values in the gateway's `.env`: `AGENT_DEV_AGENT_GITHUB_APP_ID`,
   `AGENT_DEV_AGENT_GITHUB_INSTALLATION_ID`, `AGENT_DEV_AGENT_GITHUB_ORG` (the values are on the
   ticket, FRE-1685), and `AGENT_DEV_AGENT_GITHUB_APP_PRIVATE_KEY_B64`, the output of
   `pass show seshat/DEV_AGENT_GITHUB_APP_PRIVATE_KEY | base64 -w0`. Without all four the supervisor
   does not start (it is off by default anyway).
4. Rebuild `seshat-gateway` (adds `git` to the image). Leave the supervisor off.
5. Check: `docker exec cloud-sim-seshat-gateway git --version` prints a version, and
   `uv run python scripts/verify_dev_agent_github.py` (with the same four variables) prints
   `"ok": true`. It creates one private `probe-…` repo, which stays.


## The publish check and delivery (FRE-1686)

ADR-0159 D7.3–D7.7 and D9.8–D9.10. `GitHubRepoPipeline.check` and `deliver`.

### The check

- The gateway reads `dist/index.html` and `tests/` at the result commit from a clean mirror, with
  `cat-file` (never `git archive`, because `.gitattributes` can change archive bytes). Only
  `dist/index.html` is served, because production publishes only that file.
- Two input volumes (`seshat-dev-check-dist-<job>`, `seshat-dev-check-tests-<job>`) are filled
  through a helper container that never starts. The check containers mount them read-only.
- The check container runs twice, from the image **id**, with the `check` profile:
  1. `page` (90 s): `publish-check.mjs page`. **Load**: zero console errors, page errors and CSP
     violations. **Generic interaction**: every visible, enabled button, input, select, textarea
     and `[role=button]`, operated with fixed values. An action that fails on such a control is a
     fail. No model-written Node code runs in this container.
  2. `tests` (200 s): the repo's Playwright tests under Seshat's `repo-tests.config.mjs`, with
     `PAGE_URL` set. No test is a fail. The repo's own Playwright config is not used.
  The repo tests are model code. In one container they could forge the result line of the first
  run, so they get a container of their own.
- The result (each step, the messages, the image id, the toolkit digest, the CSP manifest digest)
  is stored in `dev_jobs.check_result`. A fail ends the job `failed_check` and publishes nothing.
  A Docker or toolkit failure ends it `failed`/`check_unavailable`.
- The known benign console error `Unrecognized Content-Security-Policy directive 'webrtc'` is
  ignored.

### Delivery

- A fenced action preallocates `dev_jobs.result_artifact_id`, or reads the one that an earlier
  attempt stored.
- A fenced action publishes the page bytes of the result commit with `artifact_write_executor`,
  with `_artifact_id` set, the job's user and session, and the repo name as the slug. The R2 key
  derives from the id. The insert is `ON CONFLICT (id) DO NOTHING`. So a resumed delivery after a
  crash leaves one R2 object and one `artifacts` row.
- The session gets a `dev_job_artifact` state event (job id, artifact id, public URL, title). The
  job card of FRE-1688 renders it.

### Deploy (master)

1. `make dev-agent-build`. The check image gets `publish-check.mjs`, `repo-tests.config.mjs` and
   `@playwright/test` 1.60.0.
2. Rebuild `seshat-gateway`. Leave the supervisor off. No migration: `check_result` and
   `result_artifact_id` exist since `0039_dev_jobs.sql`.
3. Check: `docker run --rm --network none seshat-dev-check:0.1 ls /opt/check` lists
   `node_modules`, `publish-check.mjs` and `repo-tests.config.mjs`.

### Kinds of job (ADR-0159 Amendment 2, B1; FRE-1963)

`dev_jobs.kind` takes `page`, `python`, `rust` and `go` (migration `0052`). Every kind but `page` is a
toolchain kind (`is_toolchain_kind`): its own template, its own check, no artifact, mode `build` only. The
code lists the kinds that can start in `LIVE_KINDS` (`jobs.py`): `page`, `python` and, since FRE-1966 and
FRE-1968, `rust` and `go`: every kind of the schema. `prepare` and `check` still refuse a job of a kind that is
not on the list, with the reason `kind_not_live`, for a kind that a later change adds. A container profile can set
`cpu_shares` and `oom_score_adj`; the toolchain profiles set them. The save step leaves out `target/` at the workspace root, and `opencode.json` sets `"lsp": false`.
The owner's Stop answers `finishing` once the agent has ended, and the card says that the check ends by
itself and cannot be stopped (B3.2).

### The Rust job (ADR-0159 Amendment 2, B8; FRE-1966)

`start_dev_job` takes `kind: 'rust'` (mode `build` only; `fix` is refused before the card). The job differs from a
Python job in four places:

- **Template.** `config/dev_agent/rust_template/` (a Cargo project `program` with a library, a binary, three unit
  tests and an `AGENTS.md` that states the rules of the check). It passes its own check
  (`test_fre1965_rust_check_live.py::TestGoodRepos::test_the_rust_template_of_the_job_passes_its_own_check`).
  `Cargo.lock` is committed and `target/`, `.cargo/` and `vendor/` are ignored.
- **Agent container.** `DockerLauncher.start(kind="rust")` runs the `rust_agent` profile (image
  `seshat-dev-rust-agent:0.1`, 6 GiB, 3 CPUs, low CPU weight, first OOM victim). It mounts the workspace and a second
  volume `seshat-dev-build-<job id>` at `/build` (`CARGO_HOME`, `CARGO_TARGET_DIR`, `TMPDIR`). It does not mount the
  toolkit volume, so the launcher does not read it for a Rust job. Both volumes carry the job label, so the cleanup
  removes them. The size watcher caps `/build` at 5 GiB and stops the job above it (stage 2).
- **Check.** The Rust check of stage 3 (fetch, then build, run, test, clippy).
- **Task text.** `_REQUIREMENTS['rust']` is added to the task text of the job.

The approval card says "This job builds a Rust program." (`seshat-pwa/src/lib/devJobKinds.ts`), and the job card
shows "Rust program" next to its state. `cargo test` (and `cargo t`) counts as a test run in the shell telemetry.

The agent's OpenCode config denies reads outside the workspace (`external_directory`), so the agent cannot read
`/build/cargo/registry` with its read tool. It can still read the sources of a crate with `cat` in the shell.

### The Go job (ADR-0159 Amendment 2, B8; FRE-1968)

`start_dev_job` takes `kind: 'go'` (mode `build` only; `fix` is refused before the card). It is the Rust job with
the Go sandbox of stage 5:

- **Template.** `config/dev_agent/go_template/`: a module `program` with `main.go`, `program.go`, three tests and an
  `AGENTS.md` that states the rules of the check, including the build for the Mac. It has no dependency, so it has no
  `go.sum`. It passes its own check (`test_fre1968_go_job_live.py`). `.gitignore` lists `vendor/` and a binary named
  `program` in the repo root.
- **Agent container.** `DockerLauncher.start(kind="go")` runs the `go_agent` profile (image `seshat-dev-go-agent:0.1`,
  3 GiB, 2 CPUs, low CPU weight, first OOM victim) with the workspace and a build volume `seshat-dev-build-<job id>` at
  `/build` (`GOPATH`, `GOCACHE`, `GOTMPDIR`). No toolkit volume. The size watcher caps `/build` at 2 GiB (the cap of the
  `go_agent` profile). The gateway passes the profile to the launcher (`go_agent_profile=` in `gateway.py`).
- **Check.** The Go check of stage 5. Its build step also builds for the Mac (see below).
- **Task text.** `_REQUIREMENTS['go']` is added to the task text of the job.
- **Labels.** The approval card says "This job builds a Go program.", and `go test` counts as a test run in the shell
  telemetry.

The tool text holds `go` in the enum, in the kind text and in one sentence ("Rust and Go are built only with this tool: no
other tool has cargo or go"). The start prompt is 62,385 characters, 29 under the size before stage 4 (62,414) and 7 under
`LIMIT_CHARS`, which does not change.

### The programs of a Go job (ADR-0159 Amendment 2, B9; FRE-1968)

A Go job that succeeded offers two downloads: `linux-x86_64` and `darwin-arm64` (macOS on Apple silicon). The owner has a
MacBook with Apple silicon and no Rust or Go there.

- **Which program.** The program is the binary that has the name of the module: the last element of the module path in
  `go.mod`, without a major-version element (`example.com/team/tool/v2` gives `tool`). It is the same rule as for Rust (the name
  of the root package). A repo with more than one `main` package offers the one that has that name, from the module root or
  from `cmd/<name>`. A library, or a module whose last element is not a plain name (letters, digits, `-`, `_`), offers none, and
  the card says so (`no_program`).
- **How the check builds both.** The `build` step runs `go build -buildvcs=false -o /build/bin/ ./...` and then the same with
  `GOOS=darwin GOARCH=arm64 -o /build/bin-darwin-arm64/ ./...`, in the check container (no network, `CGO_ENABLED=0`, the same
  memory and the same 1 GiB `/build` cap). The two builds share the time limit of the step (250 s in the script, 280 s at the
  gateway): the Mac build gets what the first one left. Both must succeed, and the Mac folder must hold a file for each file of the
  first folder, so a package that only builds on Linux (a build constraint) fails the step with a message, because the
  owner could not use the program. Nothing runs the Mac file: it is only built. The `run` step runs the Linux file only.
  A repo with no `main` package (a library) is built with no `-o`, because Go 1.27 refuses `-o <folder>/` for it ("no main
  packages to build"); the build still compiles every package for both systems and writes no file. The step runs `go list` first
  to find out. Measured with the template (the real check image, no network): the Linux file is 2,347,762 bytes and the Mac file
  2,413,474 bytes; the check takes 26 s in all, and the build step 14 s with a peak of 366 MB of memory and 73 MB in `/build`.
  The Mac file has the ad hoc signature that the Go linker writes (585 page hashes, all matching the file).
- **How the gateway takes them.** As for Rust (see below): `docker cp` of `/build/bin/<name>` and of
  `/build/bin-darwin-arm64/<name>` from a helper that never starts, after every step passed, each in its own fenced action. The
  tar rules are the same. The Linux file passes the ELF header check. The Mac file passes `macho_arm64_check`: 64-bit
  little-endian Mach-O magic, CPU type arm64 and subtype 0 or 1, file type "executable" (a library, an object file, a universal
  file and arm64e are refused), a bounded and well-formed table of load commands, and a code-signature command whose data lies
  inside the file. A system whose file is refused is left out and the others are kept. The note (`program_note`) shows the
  reason of the first system only when no program at all is stored.
- **The signature.** An Apple silicon Mac kills an arm64 program that has no signature. The Go linker signs every arm64 program
  ad hoc, by itself, also when it cross-compiles on Linux (measured on the pinned Go 1.27.5: `LC_CODE_SIGNATURE` present, the
  code directory has the ad hoc flag, SHA-256 page hashes, and every page hash matches the file; see the live test). The file
  needs no `codesign`, no Apple developer account and no Apple SDK: `CGO_ENABLED=0` links no system library by file.
- **What the Mac does at the first start.** The signature is ad hoc, so it is not from an identified developer and the program
  is not notarized. A browser adds the quarantine flag to the download. At the first start macOS blocks the program. Apple's
  page "Safely open apps on your Mac" (support.apple.com/102445) gives the way: try to open it once, then open System Settings,
  Privacy & Security, scroll down, click Open Anyway, and click Open when the prompt comes back. The card says this in two
  sentences, after `chmod +x <file>`, then `./<file>` (a download has no execute bit). The card shows no glibc line for Go
  programs: they are static.
- **Storage and delete.** The table `dev_job_programs` already allows `darwin-arm64`: the `system` pattern is
  `^[a-z0-9]+-[a-z0-9_]+$`, the file name pattern allows `-` and digits, and `(job_id, system)` is the key. No migration is
  needed. The delete of the project removes the objects of every row, so it removes both. The download route allows every system in
  `KNOWN_SYSTEMS`.

### The program of a Rust job (ADR-0159 D8.3, status update of 2026-12-24; FRE-1975)

A Rust job that succeeded gives the owner the built program as a download on its job card. A Go job gives two (FRE-1968, above); the gateway steps below are the same, run once for each system.

- **Which program.** The check builds a debug binary for the system of the check image: Linux x86-64. The
  program is the binary that has the name of the root package (`[package].name` of `Cargo.toml`). A repo with
  more than one binary offers that one. A repo that is only a workspace, a library, or a package whose binary has
  another name offers none, and the card says so (`program_note`: `no_program`).
- **How the gateway takes it.** After all five steps passed, and before the check volume is removed, the gateway
  creates a helper container from the check image id (no network, `/build` read-only) that never starts, and runs
  `docker cp helper:/build/target/debug/<name> -`. No code of the repo and no code of the image runs. The gateway
  reads the tar itself: exactly one member, a regular file, the expected name, at most 64 MiB, then the ELF header
  (64-bit, little-endian, x86-64). It computes the SHA-256 of those bytes. Nothing else of the volume leaves it.
  The file comes from the check, never from the agent's container. The test and clippy steps run repo code in the
  same volume; the file is read after them (see the risks in the PR).
- **A failure never fails the job.** A failed or stopped job gets no program: the read runs only after a passed
  check, and the card and the route also require the state `succeeded`. If the file cannot be taken (no
  binary, too large, not an ELF for this system, Docker or the object store failed), the job still succeeds, the
  card shows no download and one line says why, and the log holds the cause.
- **What it needs.** The Rust check image is `debian:trixie-slim` (glibc 2.41). A program links glibc and
  `libgcc_s.so.1` dynamically (measured with a program with no dependency: `GLIBC_2.34` is the highest version it
  names). The gateway reads the version-needs table of each file and shows the highest `GLIBC_x.y` on the card
  ("Needs glibc 2.34 or newer"). A dependency can raise it. The program runs on a normal Linux server with that
  glibc or a newer one (Debian 12 has 2.36, Ubuntu 22.04 has 2.35). It does not run on Alpine (musl) or on a
  system older than the floor.
- **Storage.** The table `dev_job_programs` (migration 0054) holds one row for each job and system: the file name,
  the size, the SHA-256 and the glibc floor. The bytes are one object in the object store under
  `dev-programs/<user id>/<job id>/<system>`. The key is built from ids, never stored, and it is outside every
  key layout of the artifact store. The program is not an `artifacts` row: no public URL, no share link, no
  library list and no search or read tool can reach it. `(job_id, system)` is the key, so one job can hold one
  program for each system. Only `linux-x86_64` is written.
- **The download.** `GET /api/v1/dev-jobs/{job_id}/programs/{system}` needs the owner's identity. It answers `404`
  for a job of another user, a job that did not succeed, a deleted repo, an old job with no program and a system
  that it does not know. It hashes the bytes again and refuses (`502`) when they do not match the stored hash. The
  response is `application/octet-stream` with `Content-Disposition: attachment`, `nosniff` and `no-store`. The
  card fetches it with the owner's request headers and saves the file. The card shows the system, the file name,
  the size, the SHA-256, what the program needs, and `chmod +x <file>, then ./<file>` (a download has no execute bit).
- **Delete.** See "Delete the repo of an old job".
- **Deploy.** Apply `0054_dev_job_programs.sql` with `AGENT_DATABASE_ADMIN_URL` BEFORE the gateway image (the job
  card query reads the table). Rebuild `seshat-gateway` and `seshat-pwa`. No check image changes. The R2 settings
  of the gateway must be set, or a passed job shows "could not be saved".
- **Not built.** A program for the Mac from a Rust job (it needs the Apple SDK). Sandbox runs of the
  program by Seshat. A download list on the `/projects` page.

### The check of a Python job (ADR-0159 Amendment 1, A3.4; FRE-1827)

A `python` job builds a program with its own tests and publishes no artifact. Its publish check has
four steps. Each step runs in its own container, and the exit status of the container decides it.

| Step | Container | Network | Input |
|------|-----------|---------|-------|
| `fetch` | `seshat-dev-fetch`, profile `fetch`, runs `fetch-env.py` | `dev-fetch` (PyPI only, through the proxy) | `pyproject.toml` and `uv.lock` of the result commit at `/input` (read-only), and the new volume `/env` |
| `import` | `seshat-dev-check`, profile `python_check`, runs `py-check.py import` | none | `/env` and `/repo`, both read-only |
| `entry_points` | the same, `py-check.py entry_points` | none | the same |
| `repo_tests` | the same, `py-check.py repo_tests` | none | the same |

- **The fetch gets two files.** The gateway reads `pyproject.toml` and `uv.lock` from a clean mirror at
  the result commit and sends only those two. No code of the repo is in the fetch container, so no
  `setup.py`, build backend or path dependency can run there.
- **The command.** `uv sync --frozen --no-install-project --no-install-workspace --no-build --no-config`.
  `--frozen` uses the lock as it is. `--no-install-project` and `--no-install-workspace` install no repo
  code. `--no-build` refuses any package that has no wheel, also a path dependency, whatever a
  `[tool.uv]` table says. `--no-config` ignores `uv.toml` and `[tool.uv]` settings of the repo. The
  Python is the image's (`UV_PYTHON_DOWNLOADS=never`). The fetch has a time limit and a size limit on
  `/env`. Both are in `fetch-env.py`.
- **The three steps install nothing.** `import` imports every package of the source folder and the
  module of every entry point. `entry_points` calls each entry point with `--help`, and the exit status
  must be 0. `repo_tests` runs the `pytest` of the environment on the repo. It reads the JUnit report that pytest
  writes, so at least one test must run and pass. The source folder is on `PYTHONPATH`. A test must not start a console script by name or read the installed package
  metadata, because the project is not installed.
- **What the check proves, and what it does not.** The repo is the job's own, and its code runs in the
  check containers. The check proves that the code, run with no network and nothing installed, imports,
  answers `--help` and passes its tests, and that no test ended the process early, because the
  verdict comes from the report and not from the exit status of pytest. It does not prove that the
  tests are honest. The repo code runs in the same process as pytest, so a `conftest.py` that writes
  its own `report.xml` and calls `os._exit(0)`, or a `/repo/pytest.py` that shadows pytest, can forge a
  pass. This is in scope of A3.4: the repo is the agent's own work, and the limit of the check is the
  container (no network, read-only mounts, no secret), not the honesty of the tests. The owner reads
  the tests on the repo link of the job card.
- **The result.** `dev_jobs.check_result` holds the four steps and the ids of the two images that ran
  (`image_digest`, `fetch_image_digest`). The check containers start from the image id, not from the tag.
- **After a pass.** `advance_main` moves `main` by fast-forward. No artifact row and no R2 object exist,
  and the job has no `result_artifact_id`. The job card shows the repo link and the check result.
- **Settings.** `AGENT_DEV_AGENT_FETCH_NETWORK` is the real name of the `dev-fetch` network. The default
  is `seshat_dev-fetch`.
- **Live test.** `tests/personal_agent/dev_agent/test_python_check_live.py` builds its own internal
  fetch network and proxy with a test scope, so it never uses the production network. The images need a
  test tag. See the module docstring.
- **The scripts run on the image's Python (3.12).** The repo targets 3.14. Do not write `except A, B:` in
  `py-check.py` or `fetch-env.py`. A test parses both files as Python 3.12.

## Job telemetry (FRE-1831)

Each model call, each shell action of the agent and each phase of a job leaves a record. No record holds
a secret, a file content or an environment value.

- **Model calls.** The broker route emits one `dev_job_model_call` event for each call: `job_id`,
  `trace_id`, `call_id`, the catalog `model`, `outcome`, `input_tokens`, `cache_read_tokens`,
  `output_tokens`, `cost_usd` and `elapsed_ms`. `cache_read_tokens` is `null` when the provider reports no
  count. A reported `0` stays `0`. The same count is in `dev_job_calls.cached_tokens`. The broker role
  already has table-grain grants, so it needs no new grant.
- **Which events reach Elasticsearch.** The broker ships only the event names in
  `dev_broker.telemetry.SHIPPED_EVENTS`: an exact list, not a prefix. A new event stays on the console
  until someone adds its name and checks its fields. No shipped event holds the text of an exception
  (a provider error can echo request content), only its class name. The broker needs
  `AGENT_ELASTICSEARCH_URL` (set in `docker-compose.cloud.yml`). The attach runs in the background and
  retries with a growing wait for about nine minutes, so an Elasticsearch that starts late does not
  delay the broker, and the broker has no compose dependency on it. After that it logs
  `dev_broker_es_attach_continuing` once and tries again every 60 seconds until it attaches.
- **Shell actions.** The gateway emits one `dev_job_shell_action` event for each ended shell action:
  `command_label`, `exit_code`, `test_run` and `test_unknown`. The label names a program only when it is
  in `dev_agent.telemetry.KNOWN_PROGRAMS`. Every other word that stands where a program would stand is
  `other`, because `shlex` is not a shell parser: a heredoc body, `f("x")`, `x; y` and `(x)` put
  arbitrary words there. Reading stops at the first heredoc. The first argument stays only when it is
  a known subcommand (`SUBCOMMANDS`). Environment assignments, flag values, paths and every other
  argument are dropped. The command is never stored. The label sees through `env`, `time`, `timeout N`,
  `bash -c "..."` and `sh -c`, and it knows `pytest`, `python -m pytest`, `python -m unittest`,
  `uv run pytest`, `npx playwright test` and the like.
  `dev_jobs.agent_test_runs`, `agent_test_failures` and `agent_test_unknown` hold the totals. A test
  program that a pipe or a list operator follows (`pytest | tail`, `pytest; x`, `pytest && x`) has no
  exit code of its own: the run is in `agent_test_runs` and in `agent_test_unknown`, and never counts as
  passed or as failed. A test run with no exit code (the tool failed) counts as failed. A job with no
  shell log (recovered) has `NULL`.
- **Phases.** `dev_jobs.phase_seconds` holds one number for each of `queued`, `prepare`, `agent_run`,
  `budget_pause`, `stop`, `save`, `fetch`, `check`, `delivery` and `cleanup`. A phase that did not happen
  is `0`. The sum equals the job's wall time (`ended_at - created_at`). `fetch` is only set for a `python`
  job. A page job has no `fetch`: its whole check is `check`. A job that a recovery took over has `NULL`,
  because another process ran its first phases. The gateway also emits the numbers as one
  `dev_job_phase_times` event, in the object field `phase_times`. It is not named `phase_seconds`:
  the index template maps every field that ends in `_seconds` to float, and an object would fail the
  whole document. A failed read of the `queued` time uses 0 and logs a warning.
- **Grafana.** The dashboard `dev-agent-jobs` reads three views (`dev_job_overview`,
  `dev_job_call_overview`, `dev_job_check_steps`) that hold no task text, no user and no repo. The
  `grafana_ro` role has `SELECT` on the views only, not on the tables.
- **Deploy order.** (1) Apply `0048_dev_job_telemetry.sql` as the admin role, when no job is active
  (`ALTER TABLE dev_jobs` waits behind the row lock of a fenced job). It adds columns and views, and
  it is safe with the old code. (2) Rebuild `seshat-dev-broker`. (3) Rebuild `seshat-gateway`. A new
  broker or gateway on a database without 0048 still settles calls and ends jobs: the telemetry writes
  have their own savepoint. They only lose their numbers. (4) Grafana picks up the dashboard file within
  30 s.
