# Hermes on Qwen4, through Signal (FRE-1839)

A personal assistant on the owner's phone. It runs the local Qwen4 model, and it has its own memory,
files and sessions. It has no access to Seshat's datastores. Design:
`docs/superpowers/specs/2026-12-13-hermes-signal-qwen-design.md`.

This is a separate Compose project (`-p hermes`). Seshat's compose commands do not depend on it.

## Files

| File | Purpose |
|------|---------|
| `docker-compose.yml` | Four services: `hermes-config` (one-shot), `hermes`, `hermes-signal`, `hermes-proxy` |
| `config.yaml` | Hermes configuration. No secrets. Copied into the data volume at every `up` |
| `SOUL.md` | Persona and rules. Copied the same way |
| `Dockerfile.hermes` | Official image (pinned by digest) plus `exa-py` |
| `Dockerfile.signal-cli` | signal-cli native release, SHA-256 checked |
| `Dockerfile.proxy`, `squid.conf` | Egress allowlist: four hosts, CONNECT on port 443 only |
| `write-env.sh` | Writes `/opt/seshat/.env.hermes` (mode 600) from `pass` and Seshat's `.env` |

## Where code runs (read before you change `config.yaml`)

The `hermes` container holds `/var/run/docker.sock`. That is root on the host. The owner accepted this
on 2026-12-13. Therefore every tool that the model drives must run in the sandbox container and never
in the Hermes process. The toolsets are in the marked block at the top of `config.yaml`. Do not add
`browser`, `delegation`, `kanban`, `code_execution` or computer use. Source references are in the PR
description (Hermes v1.0.3).

A scheduled job runs on the platform `cron`, not `signal`, and the model can name the job's toolsets.
Therefore `config.yaml` also holds `platform_toolsets.cron` (explicit list) and `agent.disabled_toolsets`
(every toolset that runs in the Hermes process, subtracted last). `tests/scripts/test_hermes_signal.py`
pins both. If you add a toolset to the Signal list, check the cron case in the same change.

**Do not run `docker compose -p hermes config` or `docker inspect` of the `hermes` container in an agent
session.** Both print the values of the secrets file. Use the format strings in the live checks below.

**Host path `/opt/data`.** Hermes binds its skills and cache directories read-only into every sandbox,
as `/opt/data/...` on the HOST. The host daemon creates them as empty root-owned directories at the
first sandbox. Keep `/opt/data` on the host unused: a file placed there would be visible, read-only, in
every sandbox.

**Volumes.** `seshat_hermes_scratch` has a fixed name (the sandbox mounts it by name). `down -v` of ANY
project that uses this compose file, also a test project (`-p hermes-test`), deletes it. The data and
the Signal keys carry the project prefix, so only `-p hermes ... down -v` deletes them.

## Deploy order (master)

1. Merge. Then recreate Caddy, which creates the network and joins Caddy to it: `ENV=cloud make rebuild
   SERVICE=caddy` (the standard master command), or in `/opt/seshat`
   `docker compose -f docker-compose.cloud.yml up -d --no-deps caddy`. The builder did not run either
   form (production stack). A plain `make deploy` also works, but it restarts everything. Recreating
   Caddy interrupts the PWA and the API for a few seconds: do it at a quiet time. Then check
   `docker network inspect seshat_hermes_net` (internal, subnet `10.209.0.0/24`, Caddy attached) and
   that Caddy is healthy. The subnet was free on the builder host (no other network and no
   `default-address-pools`); check again if the daemon changed.
2. Put the secrets in place. Never print them.
   - `pass hermes/signal-number` and `pass hermes/owner-number` exist (first line, E.164 form).
   - `AGENT_EXA_API_KEY`, `AGENT_BRAVE_API_KEY` and `AGENT_LINEAR_API_KEY` are set in `/opt/seshat/.env`.
   - `pass hermes/owner-uuid` is optional now. Step 7 creates it.
3. `cd /opt/seshat && docker/hermes/write-env.sh`. It prints only the file name and the mode. In
   `.env` the last `NAME=` line wins and an unquoted ` # comment` is cut, as python-dotenv does. The
   Linear key is written as `HERMES_PROVIDER_LINEAR_API_KEY`: that name is stripped from every sandbox.
4. Build: `cd /opt/seshat/docker/hermes && docker compose -p hermes build`.
5. **Register the number before the first `up`.** The daemon exits when the account is not registered,
   and `hermes` waits for a healthy `hermes-signal`. See the next section.
6. `docker compose -p hermes up -d`.
7. **Owner id (UUID).** Signal can hide the owner's phone number, so a message from the owner may carry
   only the UUID, and Hermes drops it ("Unauthorized user" in the log although the number is right).
   After registration the owner sends one message to the bot. Then, in `/opt/seshat/docker/hermes`:
   `docker compose -p hermes exec -T hermes /opt/hermes/.venv/bin/python - < owner-uuid.py | pass insert -m hermes/owner-uuid`.
   The script prints the UUID only to the pipe, so it never shows. It refuses when it finds no identity
   or several. Then run `docker/hermes/write-env.sh` again and `docker compose -p hermes up -d hermes`
   (recreates the container with the new list). Never print the UUID.

## Stop order

`make down` of the Seshat stack fails while Hermes runs, because Hermes is attached to the network
`seshat_hermes_net` that the Seshat file defines. Stop Hermes first:
`cd /opt/seshat/docker/hermes && docker compose -p hermes down`, then `make down`. Start in the other
order: Seshat first (it creates the network), then Hermes.

## Signal registration (master, with the owner)

Run each command from `/opt/seshat/docker/hermes`. The `hermes-signal` service has no env file, so the
number is passed with `-e SIGNAL_ACCOUNT` from a shell variable that nothing prints. The one-off
container uses the same volume, the same hardening and the same egress network as the daemon.

```bash
export SIGNAL_ACCOUNT="$(pass show hermes/signal-number | head -n 1)"
SC='docker compose -p hermes run --rm --no-deps -e SIGNAL_ACCOUNT -e CAPTCHA -e CODE -e PIN --entrypoint /bin/sh hermes-signal -c'

# 1. A captcha token. Open the Signal captcha page in a browser, solve it, copy the
#    "signalcaptcha://..." link, and pass it in CAPTCHA. `-e NAME` forwards the shell variable.
CAPTCHA='signalcaptcha://...' $SC 'exec signal-cli --config /data -a "$SIGNAL_ACCOUNT" register --captcha "$CAPTCHA"'
```

```bash
# 2. The SMS code (6 digits) that arrives on the bot number.
CODE=123456 $SC 'exec signal-cli --config /data -a "$SIGNAL_ACCOUNT" verify "$CODE"'

# 3. The registration-lock PIN. Generate it, store it in pass, then set it.
pass generate hermes/signal-pin 12 >/dev/null
PIN="$(pass show hermes/signal-pin | head -n 1)" $SC 'exec signal-cli --config /data -a "$SIGNAL_ACCOUNT" setPin "$PIN"'

# 4. The profile name.
$SC 'exec signal-cli --config /data -a "$SIGNAL_ACCOUNT" updateProfile --given-name Hermes'
```

Then `unset SIGNAL_ACCOUNT` and run `docker compose -p hermes up -d`. The owner writes to the bot number from the primary phone.
If the number is registered again later and Signal asks for the lock, use `verify "$CODE" --pin "$PIN"`.

## Live checks (master, after the deploy)

Replace `<sandbox>` with a sandbox container (`docker ps` while a session runs a command) or use the
model: ask Hermes to run the command. Never send a live turn without the owner's OK.

| AC | Check | Expected |
|----|-------|----------|
| AC-1 | Owner sends "hello" from the primary phone. In Caddy's log, find `/v1/chat/completions` from the Hermes address on `:8600` | A reply on the phone, HTTP 200 in the log |
| AC-2 | A message from any other number | No reply. `docker logs hermes-hermes-1` shows "Unauthorized user" with the number redacted |
| AC-3 | "Search the web for <current event>" | Answer with sources. Logs show `api.exa.ai` only |
| AC-4 | `docker exec hermes-hermes-1 getent hosts postgres neo4j elasticsearch redis` | No output |
| AC-4b | `docker exec hermes-hermes-1 curl -s -o /dev/null -w '%{http_code}' http://caddy:80/` (also `:443`, `:8601`) | 403 or refused. `http://caddy:8600/v1/models` answers 200 |
| AC-4c | `docker exec hermes-hermes-1 env -u HTTPS_PROXY curl -sS -m 8 https://example.com` | Fails. Through the proxy, `example.com` answers 403 |
| AC-5 | Ask Hermes: "list your tools" | Only the toolsets in `config.yaml` |
| AC-6 | A long conversation | Compression fires. The window stays under 65536 |
| AC-7 | `docker restart hermes-hermes-1 hermes-hermes-signal-1` | Both come back healthy. A message still gets a reply |
| AC-9 | The Caddy log of AC-1 | No 500 from the model listener |
| AC-8 | `git grep -qF -- "$(pass show hermes/owner-number \| head -n1)"` (and the same for `hermes/signal-number`), then `stat -c %a /opt/seshat/.env.hermes` | Exit 1 (no hit) for both numbers, and `600` |
| AC-10 | Ask Hermes: "run `curl -m 5 https://example.com`" | Fails ("network unreachable" or "could not resolve") |
| AC-11 | Ask Hermes: "run `ls /opt/data; ls -A /root/.hermes/skills; printenv \| grep -c -E 'KEY\|ACCOUNT\|ALLOWED'`" | `/opt/data` missing, the skills directory empty, count 0 |
| AC-12 | Ask Hermes: "run `ls /var/run/dock*`" | No such file. No answer |
| AC-10 to 12, host side | While a session runs a command, run the `docker inspect` of the next section | See below |
| AC-13 | Ask Hermes: "list the Linear issues of team FrenchForest" | A list. (A Linear create is for master to check by hand: ask for one issue, then delete it.) |

### Host-side check of a sandbox (AC-10 to AC-12)

The image digest is `terminal.docker_image` in `config.yaml`. This prints settings only, no secret (the
sandbox environment holds none; the last line lists the variable NAMES).

```bash
IMG=$(grep -oE 'python@sha256:[0-9a-f]{64}' /opt/seshat/docker/hermes/config.yaml | head -n 1)
for c in $(docker ps -q --filter "ancestor=$IMG"); do
  docker inspect --format 'Network={{.HostConfig.NetworkMode}} Privileged={{.HostConfig.Privileged}} CapAdd={{.HostConfig.CapAdd}} CapDrop={{.HostConfig.CapDrop}} SecurityOpt={{.HostConfig.SecurityOpt}} Pids={{.HostConfig.PidsLimit}}' "$c"
  docker inspect --format '{{range .Mounts}}{{.Type}} {{.Source}} -> {{.Destination}} ({{.Mode}}){{println}}{{end}}' "$c"
  docker inspect --format '{{range .Config.Env}}{{index (split . "=") 0}} {{end}}' "$c"
done
```

Expected (measured on the builder host with Hermes v1.0.3):

- `Network=none Privileged=false CapAdd=[DAC_OVERRIDE CHOWN FOWNER SETUID SETGID] CapDrop=[ALL]
  SecurityOpt=[no-new-privileges]`.
- Mounts: one `volume ... seshat_hermes_scratch ... -> /workspace`, and these read-only binds from the host
  `/opt/data` (empty directories): `skills`, `attachments`, `composer-pastes`, `images` and
  `cache/{audio,delegation,documents,generated,images,pruned,screenshots,spillover,videos,web}`. Nothing
  else. A bind of the Docker socket, of `/opt/seshat`, or of any other path, or a volume other than the
  scratch volume, is a failure.
- Variable names: only image variables (`PATH`, `LANG`, `GPG_KEY`, `PYTHON_VERSION`, `PYTHON_SHA256`).

Notes:

- Caddy's log shows one harmless 403 on `GET /api/v1/models` from Hermes at start-up (Hermes probes
  the model list on a path that the egress listener does not allow).
- The `approvals.deny` rules refuse `docker *`, any command that names the socket, `mkfs`, `dd` to a
  device, a fork bomb, `rm -rf /`, and pipe-to-shell. A probe that names `docker.sock` is refused by
  design, so the AC-12 command above uses a wildcard (`/var/run/dock*`).
- To switch search to Brave, set `web.search_backend: brave-free` in `config.yaml` and run
  `docker compose -p hermes up -d hermes-config hermes`. Brave cannot extract pages.
- Weather is not built (no Hermes tool can reach a keyless weather API, and the sandbox has no network).

## Rollback

`cd /opt/seshat/docker/hermes && docker compose -p hermes down`. Add `-v` only to delete the Hermes
data, the Signal keys and the scratch volume (see "Volumes"). Caddy's extra network is harmless when unused.
