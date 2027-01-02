# Hermes on Qwen4, through Signal (FRE-1839)

A personal assistant on the owner's phone. It runs the local Qwen4 model, and it has its own memory,
files and sessions. It has no access to Seshat's datastores. Design:
`docs/superpowers/specs/2026-12-13-hermes-signal-qwen-design.md`.

This is a separate Compose project (`-p hermes`). Seshat's compose commands do not depend on it.

Hermes and Seshat do not run at the same time (FRE-1852). `make harness HARNESS=hermes|seshat` stops one
and starts the other, and the platform stays on. Do not start this project by hand while Seshat is the
active harness. See `docs/guides/HARNESS_SWITCH.md`.

**Since FRE-1860, `config.yaml` reaches the data volume once, not at every `up`.** The Webapp saves settings into the
live file, and a copy at every `up` would erase each save. A change of `config.yaml` in git reaches the live file only
through the re-apply command (section "Webapp: settings and the re-apply command"). Every recipe below that says
"`up -d hermes-config` copies the new `config.yaml`" now means that command. `SOUL.md`, the consent file and the
Hindsight config are still copied at every `up`.

**Since FRE-1856, every `up` that names `hermes` has two preconditions.** `hermes` depends on `hindsight`, so
Compose loads the env file of `hindsight` (`/opt/seshat/.env.hindsight`) for that `up`, also with `--no-deps`
(measured: it stops with "env file not found"), and `hindsight` needs the network `seshat_hindsight_model`, which
the Seshat file creates ("Hindsight memory trial", deploy steps 0 and 1). Without `--no-deps` the `up` also starts
`hindsight-db` and `hindsight`, and `hermes` waits for `hindsight` to be healthy. `ps`, `stop`, `start`, `restart`,
`rm`, `down` and `logs` need neither. The recipes of the sections below that recreate `hermes` keep working once
the two preconditions hold.

## Files

| File | Purpose |
|------|---------|
| `docker-compose.yml` | Seven services: `hermes-config` and `hermes-overlay-check` (one-shots), `hermes`, `hermes-signal`, `hermes-proxy`, and, since FRE-1856, `hindsight` and `hindsight-db` |
| `config.yaml` | Hermes configuration. No secrets. The starting point: copied into the data volume only when the volume has none (FRE-1860). The live file is the truth; the re-apply command copies this one again |
| `SOUL.md` | Persona and rules. Copied the same way |
| `Dockerfile.hermes` | Official image (pinned by digest) plus `exa-py` and, since FRE-1856, the Hindsight plugin (see "Hindsight memory trial") |
| `Dockerfile.signal-cli` | signal-cli native release, SHA-256 checked |
| `Dockerfile.proxy`, `squid.conf` | Egress allowlist: six hosts for Hermes (three tool hosts and, since FRE-1845, the three model vendors; the OVH host left this list with FRE-2049), CONNECT on port 443 only. Since FRE-1856 the subnet of Hindsight has its own two hosts (OVH embeddings, Voyage rerank). The image tag is `seshat-hermes-proxy:0.4` |
| `owner-uuid.py`, `check-bump.py` | One-off helpers: resolve the owner UUID (step 7); check a new Hermes image ("Hermes version bump") |
| `write-env.sh` | Writes `/opt/seshat/.env.hermes` (mode 600) from `pass` and Seshat's `.env`: eleven variables (twelve from FRE-1845 to FRE-2049) |
| `managed-config.yaml` | The managed overlay of the Webapp (FRE-1842): pins `terminal.backend`, the toolset lists and, since FRE-1853, `memory.write_approval` and `skills.write_approval`, since FRE-1856 `memory.provider`, and, since FRE-1854, `hooks_auto_accept` and `logging.level`. Mounted read-only at `/etc/hermes/config.yaml` |
| `check-overlay.py` | Fail-closed check of the overlay (FRE-1842), run as uid 10001 by the one-shot `hermes-overlay-check` and by the healthcheck of `hermes` |
| `usage-hook.py`, `shell-hooks-allowlist.json` | The usage hook and its consent file (FRE-1854). See "Hermes telemetry" |
| `podman/` | The sandbox runtime (FRE-1841): systemd units, firewall rule, install and uninstall scripts. See "Podman sandbox runtime" |
| `sandbox/` | The sandbox image (FRE-1843): `Dockerfile.sandbox` and the hash-pinned `requirements-sandbox.txt`. See "Sandbox image" |

## Where code runs (read before you change `config.yaml`)

The `hermes` container holds the socket of the sandbox runtime: the Podman API of the unprivileged user
`hermes-sandbox` (FRE-1841; see "Podman sandbox runtime"). Before FRE-1841 it held `/var/run/docker.sock`, which is root on
the host. A takeover of the Hermes process now reaches only that user. Every tool that the model drives still must run in the
sandbox container and never in the Hermes process (the socket answers any request, and the user can run containers). The toolsets are in the marked block at the top of `config.yaml`. Do not add
`browser`, `delegation`, `kanban`, `code_execution` or computer use. Source references are in the PR
description (Hermes v1.0.3).

A scheduled job runs on the platform `cron`, not `signal`, and the model can name the job's toolsets.
Therefore `config.yaml` also holds `platform_toolsets.cron` (explicit list) and `agent.disabled_toolsets`
(every toolset that runs in the Hermes process, subtracted last). `tests/scripts/test_hermes_signal.py`
pins both. If you add a toolset to the Signal list, check the cron case in the same change.

The Webapp chat (FRE-1842) has a third list, `platform_toolsets.cli`. It equals the Signal list, and the
managed overlay pins all three lists. A Webapp user is a different case: that person has a shell in this
container (see "Webapp" at the end of this file).

**Do not run `docker compose -p hermes config` or `docker inspect` of the `hermes` container in an agent
session.** Both print the values of the secrets file. Use the format strings in the live checks below.

**Host path `/opt/data`.** Hermes binds its skills and cache directories read-only into every sandbox,
as `/opt/data/...` on the HOST. Docker created them as empty root-owned directories; Podman never creates a bind source,
so they must exist (they do: Docker made them before FRE-1841). Keep `/opt/data` on the host unused, except `/opt/data/output` (the
sandbox output folder, a mounted 128 MB file system: "Sandbox output folder (FRE-1848)"): any other file placed there would be
visible, read-only, in every sandbox. A new Hermes cache directory needs `install -d` as root (see the recovery table).

**Volumes.** `seshat_hermes_scratch` has a fixed name (the sandbox mounts it by name). It is a tmpfs
volume of 768 MB (see "Disk bound"), so it holds no file after the last sandbox stops. Since FRE-1841 the volume that the
sandboxes use is in the Podman store (created by the install script, same options). The Docker volume of the same name is
unused and stays for the rollback. `/output` is not a volume: it is the host folder `/opt/data/output`, bound into `hermes` and
`hermes-signal` too (FRE-1848). `down -v` of ANY
project that uses this compose file, also a test project (`-p hermes-test`), removes it. The data and
the Signal keys carry the project prefix, so only `-p hermes ... down -v` deletes them.

## Attachments and the signal-cli log (FRE-1839)

**Sending a file.** Hermes passes signal-cli a PATH, not bytes (`plugins/platforms/signal/adapter.py`
`_send_file`: `"attachments": [file_path]`). signal-cli runs in `hermes-signal`, so the file must exist
there at the same path. Before this change it did not, and every send failed with RPC error -32603
"Failed to send message: <path>". Hermes sends only from its media cache (Hermes v1.0.3,
`gateway/platforms/base.py`, `gateway/media_fetch.py`):

| Directory | Source of the file |
|-----------|--------------------|
| `/opt/data/cache/documents` | A file that Hermes copied out of the sandbox (`remote_<id>_<name>`), and a received document |
| `/opt/data/cache/images` | An image that Hermes downloaded from a URL, and a received image |
| `/opt/data/cache/audio` | A received voice note |
| `/opt/data/output` | A file that the sandbox wrote to `/output` (FRE-1848). It is a host folder (a loop file system), not part of the data volume. Hermes sends the translated path `/opt/data/output/<name>`. Without this mount a send fails with the same RPC error |

`hermes-signal` mounts the first three subdirectories of the data volume (`volume.subpath`, Docker Engine 26 or
newer), read-only, at the same paths, and the output folder (a host bind, read-only, the same path). Nothing else of the volume is visible there. `cache/videos`,
`screenshots` and `generated` are fed only by toolsets that `config.yaml` disables. If you enable such a
toolset, add its directory to the mounts (and to `test_hermes_signal.py`).

**Limit: legacy and profile caches.** Hermes v1.0.3 picks a cache directory with
`get_hermes_dir("cache/documents", "document_cache")`: a POPULATED legacy directory (`document_cache`,
`image_cache`, `audio_cache` in `/opt/data`) wins over the new path, and each profile
(`/opt/data/profiles/<name>/cache/...`) has its own cache, which is also a delivery root. The mounts cover
neither. On this stack neither exists: the volume is new, and the config uses the default profile only. If
one appears (an import from another install, a `hermes profile create`), Hermes caches there, the file is
not in `hermes-signal`, and the send fails with the same RPC error. The live check AC-14 lists both.
`check-bump.py` (check 6) proves the rule with a control and pins the six delivery subdirectories, so a
version bump that changes them fails there. A path outside the four
directories does not exist in `hermes-signal`. The send fails with the same RPC error. That is the
intended refusal, because Hermes' own delivery rule (non-strict) allows any file that is not on a short
deny list.

**Same uid.** Hermes writes each cached file as mode 0600 in a directory of mode 0700. signal-cli (uid
10001, no capability) can read it only as the same uid. So the `hermes` service sets `HERMES_UID=10001`.
At the first start the image's boot hook changes the `hermes` user to 10001 and re-owns the files of the
old uid 10000 once ("Changing hermes UID to 10001", "Re-owning /opt/data files", a marker file
`.hermes-uid-remap`). The group stays 10000. `hermes-config` creates the three directories (a subpath
mount needs them) and gives them to the uid in `$HERMES_UID`. Both come from ONE value, the anchor
`x-hermes-uid` at the top of `docker-compose.yml`, which must equal the uid of the user in
`Dockerfile.signal-cli` (a test checks all three).

**Rollback.** After this deploy the files of the data volume are owned by uid 10001. A revert of this
change to the old compose file starts `hermes` as uid 10000 again, which cannot write its own data
(`cache/*` and, once the boot hook has remapped, everything else). Two safe ways: (1) keep `HERMES_UID=10001`
on the `hermes` service, and revert only the mounts and the flags; (2) stop `hermes`, and from a one-off
container run `chown -R 10000:10000 /opt/data` on the volume (`docker run --rm -v hermes_hermes_data:/opt/data
--entrypoint /bin/sh seshat-hermes:1.0.3 -c 'chown -R 10000:10000 /opt/data; rm -f /opt/data/.hermes-uid-remap'`),
then start the old file. (2) also removes the marker, so the next boot with 10001 walks again.

**Receiving a file.** No mount. signal-cli returns the bytes in the `getAttachment` answer. Hermes writes
its own copy into its cache. signal-cli also keeps a copy under `/data` (the Signal volume). Nothing
deletes it.

**Log.** `hermes-signal` starts with `--scrub-log` (a top-level option of signal-cli 0.14.11: it comes before
`daemon`) and `--no-receive-stdout`. Without it, signal-cli prints every received
message to stdout, with its body ("Envelope from: ... Body: ..."), and Docker keeps that in the container
log. With it, the plain-text receive handler is empty (`DaemonCommand.java`, v0.14.11: `noReceiveStdOut ?
null : outputWriter`). The HTTP endpoint that Hermes reads (`HttpServerHandler`) adds its own handler and is
not affected. `--scrub-log` passes every log line through `Scrubber` (`logging/Scrubber.java`, v0.14.11): a
phone number becomes `+*************` and its last two digits, a UUID `********-****-****-****-**********` and its
last two characters, and an IPv4 address `...ipv4...` (measured: the start line shows `/...ipv4...:8080`).
It covers log lines only, not the answer of a one-off command such as `listIdentities`
(that prints the number to the terminal, as in the registration section). The `INFO`, `WARN` and `ERROR` lines of the daemon stay (the log level is not changed). No
tool of the builder could inject a fake envelope without a registered account, so the proof is the source
and the live check AC-15 below.

## Disk bound (sandbox)

The host disk is ext4 and the Seshat datastores share it. Hermes applies `container_disk` only on
XFS with project quota, so it cannot limit a sandbox here. Three settings bound every writable path of a
sandbox instead (measured with Hermes v1.0.3, a write loop of `dd` in a sandbox):

| Path | Setting | Result of the write loop |
|------|---------|--------------------------|
| `/` (root file system) | `terminal.docker_extra_args: ["--read-only"]` | "Read-only file system" (before: 1100 MB written to the host disk, no stop) |
| `/workspace` | `hermes_scratch` is a tmpfs volume, `size=768m` (docker-compose.yml) | stops at 768 MB, "No space left on device", no OOM event (before: 1100 MB written to the host disk, no stop) |
| `/output` | The host folder `/opt/data/output` is a 128 MB loop file system (`install-podman.sh`, FRE-1848). It is on the root disk, not in RAM | Measured on a test file system: a full folder answers "No space left on device", and writing works again after a delete. A daily timer deletes files older than 14 days |
| `/tmp`, `/var/tmp`, `/root`, `/home`, `/dev/shm` | tmpfs that Hermes creates (512 MB, 256 MB, 1 GB, 1 GB, 1 GB) | `/tmp` stops at 511 MB, `/var/tmp` at 256 MB. The sizes of the others are in `/proc/mounts` |

All of these are RAM. The pages count against the memory limit of the sandbox (`terminal.container_memory`,
1024 MB: measured `memory.max` 1073741824 in the sandbox, and `memory.current` rising with a write and
falling after the delete). The sizes above are ceilings of single paths. The cgroup caps their SUM at
1 GB. The scratch volume is 768 MB, below that limit, so a write loop into `/workspace` ends with a clean
"No space left on device" (measured: `dd` wrote 768 MB, `memory.current` 773 MB, no OOM event). With a
size of 1 GB the kernel killed the `dd` instead (exit status 137, `oom_kill`).

If the sum of several paths passes 1 GB (for example 768 MB in `/workspace` plus 512 MB in `/tmp`), the
kernel kills the writing command inside the sandbox cgroup (exit status 137). The sandbox shell and the
Hermes process stay up, Hermes gets the output, and the host's available memory does not change.

**Worst case for the whole host.** One sandbox is at most 1 GB of RAM and no host disk. How many
sandboxes can run at once:

- Signal: Hermes keeps one sandbox for each session (task id), and runs one turn at a time for each
  session. Only the owner can write and groups are off, so this is one session and one sandbox. Hermes
  has an admission cap for active chat sessions (`max_concurrent_sessions`, `gateway/run.py:3771`,
  `hermes_cli/active_sessions.py:51`). It is unset by default and this file does not set it.
- Scheduled jobs: `cron.max_parallel_jobs: 1` in `config.yaml` (default: unbounded, `cron/scheduler.py:4043-4057`).
  Without it, every due job would start its own sandbox in parallel. Now at most one job sandbox runs.
- Sum: the Signal sandbox plus one job sandbox, so at most **2 GB of RAM**, and no host disk. The host has a
  4 GB swap file (`vm.swappiness=10`; owner decision, 2026-12-13), and the Hermes process and signal-cli
  (limit 1 GB) need RAM too. The unit of the runtime caps all sandboxes together at 2.5 GB (`MemoryMax=2560M`). If that is too
  tight, lower `container_memory` further.

**Sandbox log.** The runtime logs each sandbox with the `k8s-file` driver, 1 MiB at most (`containers.conf`), inside the 4 GB
store file system (see "Podman sandbox runtime"). The sandbox's main process prints nothing, but output that goes to the
container log counts. The store is the only host-disk path left, and it is bounded by its own file system, not by Hermes.

What else is not a sandbox path: Hermes' own files are in the `hermes` container. Its data volume has no
quota, and a long session grows it (unchanged).

`container_disk: 0` also skips a probe: with a value above 0, Hermes runs
`docker create --storage-opt size=1m hello-world` on the host daemon at the first sandbox
(`terminal_backends/docker.py:859-861`, `:1263-1290`). If the image `hello-world` is not on the host, the
daemon pulls it (unpinned) from the registry. A value of 0 skips the probe (measured: the warning "will
run without disk quota" is gone).

## Podman sandbox runtime (FRE-1841)

The sandboxes do not run in Docker. `hermes` has no Docker socket (root on the host). It has the API socket of a
rootless Podman runtime, which runs as the unprivileged user `hermes-sandbox`. The docker CLI inside the image
talks to that socket (`DOCKER_HOST=unix:///run/hermes-podman/podman.sock`). `hermes`, `hermes-signal` and
`hermes-proxy` stay in Docker. Design, measurements and the review: `docs/superpowers/specs/2026-12-13-hermes-podman-sandbox-design.md`.

A takeover of the Hermes process can ask the Podman API for anything. Its power is the power of the user
`hermes-sandbox`: no Docker object, no network, no file that is not world-readable, and every limit of the unit.
The controls, and the check that proves each:

| Control | Where | Proof |
|---------|-------|-------|
| Only uid 10001 opens the socket, and only `hermes` mounts the directory | `hermes-podman.socket` (0600, `chown` of the uid), `docker-compose.yml` (`create_host_path: false`) | `stat` of the socket, AC-1 |
| No network, loopback included, also for `--network host` and `--user N` | `hermes-podman-netblock.service`, `net-block.nft` (uid and the whole subuid range, `reject`) | AC-4 network probe, timer check |
| Limits are applied, not silently dropped | `hermes-podman-start` (cgroup leaf, fail closed), the repeated flags in `config.yaml` | Canary, AC-3 |
| The unit cannot see the repository, the homes or `/tmp` | `TemporaryFileSystem=`, `InaccessiblePaths=`, `ProtectProc=invisible` | AC-4 file probe |
| World-readable host files are the main exposure | Directory gates and file modes on the host (install script), `unreadable-paths` list | Canary, timer |
| The store cannot fill the host disk | A 4 GB loop file system, `AssertPathIsMountPoint=` | `mountpoint` |
| Memory | `MemoryMax=2560M`, `MemorySwapMax=1G`, `OOMScoreAdjust=500`, the 4 GB swap file | `systemctl show`, `memory.events` |

### Files (`docker/hermes/podman/`)

| File | Installed as |
|------|--------------|
| `hermes-podman.socket`, `hermes-podman.service` | `/etc/systemd/system/` (the API starts on the first connect) |
| `hermes-podman-netblock.service`, `net-block.nft` | the unit is enabled; the rule file is `/etc/hermes-podman/net-block.nft` |
| `hermes-podman-start` | `/usr/local/libexec/` (the cgroup wrapper) |
| `hermes-podman-check`, `hermes-podman-check.{service,timer}`, `hermes-podman-canary.{service,timer}` | the check script, a minute timer and an hour timer |
| `containers.conf`, `storage.conf` | `/etc/hermes-podman/` |
| `hermes-output-prune.service`, `hermes-output-prune.timer` | `/etc/systemd/system/`: the daily prune of `/opt/data/output` (FRE-1848), as the sandbox user |
| `install-podman.sh`, `uninstall-podman.sh` | run by hand, as root |

### Install (master, as root)

The script is idempotent. `--dry-run` prints every action and changes nothing (no root needed).

```bash
cd /opt/seshat && git pull
sudo docker/hermes/podman/install-podman.sh --dry-run          # read it
sudo docker/hermes/podman/install-podman.sh                     # redirect the output to a file: it is long
```

What it does, in this order: (1) the directory gates `chmod o-rx` on the repository root and `chmod 700` on the admin
home, and the mode of the settings file of a non-root container (`docker/searxng/settings.yml`: owner uid 977, group of the admin, mode 660);
(2) the packages (`podman uidmap crun conmon`, `--no-install-recommends`) and the three `netavark` units off;
(3) the user `hermes-sandbox` (system user, uid 48500, locked, `nologin`, in `cron.deny` and `at.deny`) with exactly one subuid
range and one subgid range, 300000-365535 (the script removes any other range of the user and stops when the ranges differ from the
firewall file);
(4) the root-owned home and the 4 GB loop file system `/var/lib/hermes-sandbox-store.img` on `/var/lib/hermes-sandbox/data`
(with its `fstab` line; root writes nothing inside the store, the sandbox user owns it); (4b) the sandbox output folder: a 128 MB loop file system
`/var/lib/hermes-output.img` on `/opt/data/output` (its own `fstab` line, owner `hermes-sandbox`, mode 755). The script stops when
`/opt/data/output` is a plain directory that is not empty (a mount would hide the files); (5) configuration, wrapper, units; (6) the firewall rule, then the socket; (7) the image
(`docker tag`, `docker save`, `podman load` through the socket) and the scratch volume (created through the socket, tmpfs,
768 MB), and the removal of every sandbox when the image or a sandbox setting changed; (8) the settings of the timers.

**Before each change to a path that it did not create, the script records the old value** in
`/etc/hermes-podman/rollback.env` (mode 600, once: a second run never overwrites it). `uninstall-podman.sh` reads that file.

It never touches Docker's configuration or tables, sshd, or a container.

**Image.** `terminal.docker_image` is the exact string that Podman stores in `Config.Image`
(`localhost/seshat-hermes-sandbox:python-3.13-sci-<12 hex>`). Hermes compares the two as strings: with a short name it
removes the sandbox at every reuse. The 12 hex digits are the start of the SHA-256 of the two build inputs in `sandbox/`
(see "Sandbox image"). The script stops when the tag does not match them. When Docker lacks the image, the script builds it
(`docker build`, which needs the network for the base image and the wheels, and 2 GiB of available memory), checks that the
store has one and a half times its size free, and loads it into the Podman store (`docker save | podman load`). The build writes the hash of the two inputs into the label `org.seshat.hermes-sandbox.inputs-sha256`, and the script loads only a Docker image that carries it (an image that was tagged by hand with `--image-source`, or built from older files under the same tag, is refused: `docker rmi` it and run again). After a load it untags the other `localhost/seshat-hermes-sandbox:*` names in Docker, so that older 528 MB images do not pile up (the image just loaded keeps its name). The script also stops when it cannot read the image size or the free space. To change the
image: change the files in `sandbox/`, put the new hash in the tag in `config.yaml` (the test `test_the_config_tag_ends_with_the_hash_of_the_two_build_inputs`
prints it), run the script again (it builds and loads the new image and removes the old sandboxes and the old image), then
recreate `hermes`.

### Deploy and the live probes (master)

1. Install (above). `systemctl is-active hermes-podman.socket hermes-podman-netblock.service` prints `active`; `ls -l
   /run/hermes-podman/` shows `podman.sock` owned by 10001, mode 600.
2. Switch `hermes` (the compose file now mounts the socket directory and sets `DOCKER_HOST`; `config.yaml` names the new image).
   `hermes` reads `config.yaml` from the data volume. Since FRE-1860 only the re-apply command of the one-shot `hermes-config`
   replaces a live file, so run it first and check that the volume has the new name, then recreate `hermes`:

   ```bash
   cd /opt/seshat/docker/hermes
   docker compose -p hermes run --rm -e HERMES_CONFIG_RESEED=1 hermes-config
   docker compose -p hermes up -d --force-recreate --no-deps hermes
   docker exec hermes-hermes-1 grep -c 'docker_image: localhost/' /opt/data/config.yaml     # must print 1
   # Sandboxes that the old `hermes` started in Docker are invisible to the new one, and nothing reaps them:
   docker ps -a --filter label=hermes-agent=1 -q | xargs -r docker rm -f
   ```

   Do not run `docker compose config` or `docker inspect` of `hermes`: they print the secrets.
3. Admin commands go through the socket, as root:
   `sudo podman --remote --url unix:///run/hermes-podman/podman.sock <ps|images|volume ls|rm -f ...>`. Never run
   `podman` as the user `hermes-sandbox` by hand: it would start a Podman process outside the unit.
4. Probes (the numbers match the design, section 12):
   - **AC-1.** `docker exec hermes-hermes-1 sh -c 'ls /var/run/docker.sock /run/docker.sock; docker info --format "{{.SecurityOptions}}"'`:
     both paths missing; the options list `name=rootless`. `docker inspect --format '{{range .Mounts}}{{.Source}} {{end}}'` of
     `hermes-hermes-1` lists no `docker.sock` (this format prints no secret).
   - **AC-2.** While a session runs a command: `ps -eo user:14,pid,args | grep ^hermes-sandbox` shows `conmon`, the init
     process and the command; `cat /proc/<pid>/uid_map` reads `0 48500 1` and `1 300000 65536`.
   - **AC-3 and AC-10 to AC-12** (the table "Live checks" below), with the host-side check of the next section. Read
     `memory.max`, `pids.max` and `cpu.max` INSIDE the sandbox: `docker inspect` shows the flags even when the runtime ignored them.
   - **AC-11b** (768 MB write): run it only after `free -m` shows at least 4 GB available and nothing else heavy runs.
   - **AC-4.** `systemctl start hermes-podman-canary.service` (limits, network, the readable-file probe), and the probes of
     the design section 7.2 and 8.2 as root through the socket.
   - **AC-5.** A Signal message that runs a command, and a scheduled job. `docker ps` on the host shows no sandbox.
5. Leave the timers on: `systemctl list-timers 'hermes-podman-*'`.

### Checks that run by themselves

`hermes-podman-check.timer` (every minute) runs `hermes-podman-check fast`; `hermes-podman-canary.timer` (every hour) runs `full`.
Each failure logs at `crit` (`journalctl -t hermes-podman-check`) and the unit shows in `systemctl --failed` until the next
good run.

| Check | On failure |
|-------|-----------|
| The table `inet hermes_sandbox_block` exists and equals `/etc/hermes-podman/net-block.expected` | `crit`, loads the file again, exit 1 |
| The user has uid 48500, and `/etc/subuid` and `/etc/subgid` hold exactly one range for it, equal to the range in `net-block.nft`, with no overlap of another user | `crit` |
| The API answers on the socket | `crit`, starts the socket unit once |
| The scratch volume has `o=size=768m,mode=1777`, `type=tmpfs`, `device=tmpfs` | `crit`, creates it again when no sandbox uses it |
| `/opt/data/output` is a mount point (FRE-1848) | `crit`: without it a sandbox writes to the root disk |
| `oom_kill` in `memory.events` of the unit rose; more than 150 `conmon` processes | `warning` |
| (hourly) A probe with Hermes' limit flags reads `memory.max` 67108864, `pids.max` 32, `cpu.max` 50000 100000 and only `lo` | `crit` |
| (hourly) Neither the sandbox uid nor a subuid can read a path of `/etc/hermes-podman/unreadable-paths`, and a container with `-v /:/host:ro` cannot either; a listed path that does not exist gives a `warning`, a probe that does not run to its end gives a `crit` | `crit` |

`unreadable-paths` names real files of this host, so it lives on the host and never goes into git. The install script seeds it
with `.env` and `.env.hermes` of the repository root. Master adds the rest: `--unreadable-paths FILE` (one path per line,
appended, never removed) or an edit of the file. Add a path when a new secret file appears. Run the canary after each
change of modes.
`install-hindsight-backup.sh` (FRE-1857) appends `/var/backups/hindsight` (the Hindsight dumps) and `/etc/hindsight-backup` (the
root-only env file with the R2 key and the public key copy) once. Run the canary after that install.

### Reboot and recovery

Boot order: `hermes-podman-netblock.service` (enabled, `Before=network-pre.target`) loads the firewall rule, then
`hermes-podman.socket` (`Before=docker.service`) listens and creates `/run/hermes-podman`, then Docker starts `hermes`
(`unless-stopped`) and the bind mount finds the directory. The API process starts on the first connect. The store is mounted
by `fstab` (`nofail`); without it the API does not start (`AssertPathIsMountPoint=`) and `hermes` gets "Docker daemon is
not responding" for the terminal tool only: the Signal channel stays up. Sandboxes do not survive a reboot or a restart of
the API unit; Hermes starts a new one (`No such container` or `is not running`), and `/workspace` is empty again.

| Symptom | Check, in this order |
|---------|----------------------|
| A sandbox does not start | `systemctl status hermes-podman.service hermes-podman.socket`; `nft list table inet hermes_sandbox_block`; `mountpoint /var/lib/hermes-sandbox/data`; `test -S /run/hermes-podman/podman.sock`; `journalctl -u hermes-podman.service -n 50` |
| `hermes` does not start after a reboot | `ls -ld /run/hermes-podman` (the socket unit did not run: `systemctl start hermes-podman.socket`) |
| The socket unit is inactive | An admin `stop` of the netblock unit stops the socket and the API with it (`Requires=`). `systemctl start hermes-podman.socket` (the timer check does it within a minute) |
| Restart the runtime | `systemctl stop hermes-podman.service` first, then `systemctl restart hermes-podman.socket`. A restart of the socket unit while the API runs fails ("already active, refusing"). `systemctl restart hermes-podman.service` alone is enough for most cases; it stops every sandbox (15 s) |
| A sandbox fails with "making volume mountpoint ... read-only file system" | A new Hermes cache directory: `install -d -m 755 -o root -g root /opt/data/cache/<name>` on the host. A new subdirectory of `/opt/data` is seen without a restart (measured). If `/opt/data` itself was missing at the unit start, restart the unit |
| `/opt/data/output` is not a mount point (the check shows `crit`, or the runtime does not start: `AssertPathIsMountPoint`) | `mount /opt/data/output` (the `fstab` line is `/var/lib/hermes-output.img /opt/data/output ext4 loop,nodev,nosuid,nofail,x-systemd.before=docker.service`); if the image file is gone, run `install-podman.sh` again (it makes a new, empty one). Then `systemctl start hermes-podman.socket`, and **recreate `hermes` and `hermes-signal`** (`docker compose -p hermes up -d --force-recreate --no-deps hermes hermes-signal`): a container that started while the folder was a plain directory may still hold that directory |
| The check says `crit ... sees another file system at /opt/data/output than the host` (the Webapp answers 404 for a file in `/output`, Signal fails with -32603) | The container started before the loop mount and did not get it. Recreate it: `docker compose -p hermes up -d --force-recreate --no-deps hermes hermes-signal`. By hand: `stat -c %d /opt/data/output` on the host and `docker exec hermes-hermes-1 stat -c %d /opt/data/output` must print the same number |
| The store is full or damaged (errors about the database, "no space") | `systemctl stop hermes-podman.socket hermes-podman.service`, `umount /var/lib/hermes-sandbox/data`, `mkfs.ext4 -q -m 0 -L hsstore /var/lib/hermes-sandbox-store.img`, then run the install script again (it mounts, loads the image, creates the volume) |
| The firewall table is missing | The timer check loads it again within a minute and shows a failure. Find why it went (`journalctl -t hermes-podman-check`). Never enable `nftables.service`: `/etc/nftables.conf` starts with `flush ruleset` and would delete Docker's tables |
| After `apt upgrade` of `podman` | `systemctl restart hermes-podman.service`, then `systemctl start hermes-podman-canary.service` |

Memory. Two sandboxes at their 1 GB limit fill the 2.5 GB cap of the unit before the API and the `conmon` processes. With a
Signal turn and a job at the same time the kernel kills the largest process of the unit, and Hermes recovers by starting a new
sandbox. `memory.events` of the unit (`/sys/fs/cgroup/system.slice/hermes-podman.service/`) shows it. Every `docker exec` through the API leaves two `conmon`
processes for 4 to 8 minutes (measured: 118 after 247 s, 0 after 488 s; the cause is in the API): about 2 MB for each pair, in the unit.

Never write 768 MB in a test while available memory is low.

### Rollback

1. Restore only the two Hermes files from the commit before the build, so that `docker/hermes/podman/` stays for step 3:
   `git checkout <commit before the build> -- docker/hermes/docker-compose.yml docker/hermes/config.yaml`. That puts back the
   volume line `- /var/run/docker.sock:/var/run/docker.sock`, removes the Podman directory mount and `DOCKER_HOST`, and names
   `python@sha256:168d3a5d...` as the image again (`["--read-only"]` is enough for `docker_extra_args`).
2. Run the same steps as in the deploy: `docker compose -p hermes run --rm -e HERMES_CONFIG_RESEED=1 hermes-config`, then
   `docker compose -p hermes up -d --force-recreate --no-deps hermes`, and the `grep -c` check with `docker_image: python@`.
   The Docker volume `seshat_hermes_scratch` is still defined in the compose file, so Docker creates it again.
   Remove the sandboxes in the Podman runtime first (`sudo podman --remote --url unix:///run/hermes-podman/podman.sock rm -f -a`).
3. `sudo docker/hermes/podman/uninstall-podman.sh` (`--dry-run` first). It stops and removes the units and the timers,
   deletes the nft table, unmounts the store, removes the `fstab` line, and puts back the old modes and owners of the
   repository root, the admin home and `docker/searxng/settings.yml`, and the `netavark` units that were enabled. `--purge`
   also deletes the store file. The packages and the user remain, and so does `/etc/hermes-podman/unreadable-paths`. When the
   store is busy the script cannot unmount it: it still restores the old values, then exits 1.

## Sandbox image (FRE-1843)

The sandbox image is `python:3.13-slim-trixie` (pinned by digest) plus numpy, pandas, matplotlib and Pillow, so that Hermes
can draw a chart or work on a table. Since FRE-1876 it also holds the `node` binary of Node.js 26.15.0, the same build as the
sandbox of Seshat (FRE-1875), so that a web-page test runs the same JavaScript engine in both agents. It is local: no registry holds it, and Hermes looks it up in the store first and pulls
only when it is missing (`terminal_backends/docker.py` `_image_available_locally`; `localhost/` has no registry, and the
firewall rule blocks the Podman user anyway). `install-podman.sh` puts it in the store before `hermes` starts.

| File | Content |
|------|---------|
| `sandbox/Dockerfile.sandbox` | The base by digest, one `pip install --require-hashes --no-deps --only-binary=:all:`, `pip check`, the `node` binary (below), and the two matplotlib variables |
| `sandbox/requirements-sandbox.in` | The four packages that the ticket names |
| `sandbox/requirements-sandbox.txt` | The whole closure (12 packages) with every sha256 of every wheel. Generated by `uv pip compile` from the `.in` file; the command and the steps are in the comment at the top of `requirements-sandbox.in` |

- **No network, no compiler.** The packages install at image build only. The sandbox has no network (AC-10) and the image has
  no compiler, so a package that has no manylinux wheel cannot go in.
- **Matplotlib.** `MPLBACKEND=Agg` (files only) and `MPLCONFIGDIR=/tmp/matplotlib`. The sandbox root is read-only, and matplotlib
  refuses a configuration directory that is not writable: it warns on every start, builds a temporary cache and ignores the
  `matplotlibrc` there (measured: a cache that the build wrote to `/opt/matplotlib` was not used). So the font cache cannot be
  built into the image. With the directory on the `/tmp` tmpfs the first import in a sandbox builds it, and it stays there:
  measured 1.10 s for the first run of the chart script, 1.01 s for the second. The two variable names appear in the
  host-side check below.
- **Bytecode.** pip compiles the `.pyc` files at install, so nothing needs to write `__pycache__` at run time.
- **Node.js (FRE-1876).** The official LTS tarball of `v26.15.0`, downloaded by Python (the base has no curl), checked against
  the SHA-256 of the architecture (`NODE_SHA256_X64`, `NODE_SHA256_ARM64`; from `https://nodejs.org/dist/v26.15.0/SHASUMS256.txt`)
  before it is unpacked, and kept as the `node` binary only: no npm, no corepack, owned by root (`--no-same-owner`). The binary
  links `libatomic.so.1`, which the slim base lacks, so the build installs the one apt package `libatomic1` first. The version and
  both checksums must equal those in `docker/sandbox/Dockerfile.python` (a test compares them). `node --test` is built in, and the
  sandbox has no network, so no package can be fetched at run time. SOUL.md tells the model that the sandbox holds Python and Node.js.
- **Size.** 733 MB as a Docker image with Node.js (528 MB before FRE-1876; the plain base: 178 MB). The Podman store (4 GB file
  system) had 3.8 GB free before FRE-1843. The script refuses to load when the free space is below one and a half times the image
  size.
- **Moving the image tag without a re-apply (FRE-1876).** A change of the Dockerfile changes the tag. To switch the live Hermes
  to the new tag and keep the owner's Webapp saves, do not run the re-apply command. Run `install-podman.sh` (it builds and
  loads the image and removes the old sandboxes), then set only the one key in the live file with the Hermes command
  `hermes config set terminal.docker_image <new tag>` (inside the `hermes` container, as the Hermes user), read the key back,
  and recreate `hermes`. Update SOUL.md with a plain `docker compose -p hermes up -d hermes-config`, which copies it at every run.
  The managed overlay may refuse a write to a `terminal.*` key (FRE-1841 measured that the Webapp paths refuse): then use the
  re-apply command and make the saves again from `config.yaml.before-reseed`.
- **Moving a version.** Read the release notes of every package that changes, regenerate `requirements-sandbox.txt` (command in `requirements-sandbox.in`),
  change the tag, `config/third_party_inventory.yaml` and the `Dockerfile.sandbox` comment if needed.

- **Deploy order (master).** The install script removes every sandbox and the old image from the store when the fingerprint
  changes, while the running `hermes` still names the old tag. In that window Hermes would `pull` the old tag (and after the
  reverse order, the new one). The pull cannot succeed: `localhost/` has no registry, and `net-block.nft` rejects every packet
  that the Podman API process (uid 48500) sends, loopback included. Still, avoid it: (1) `docker compose -p hermes stop hermes`;
  (2) `sudo docker/hermes/podman/install-podman.sh` (builds if Docker lacks the image, loads it, removes the old sandboxes and the
  old image); (3) `docker compose -p hermes run --rm -e HERMES_CONFIG_RESEED=1 hermes-config`, then `up -d --force-recreate --no-deps hermes`; (4) `docker
  exec hermes-hermes-1 grep -c 'docker_image: localhost/.*-sci-' /opt/data/config.yaml` prints 1, and
  `docker logs hermes-hermes-1 2>&1 | grep -c -i 'pull'` (a count only) prints 0 after the first sandbox. Roll back by reverting the whole
  change and repeating the same order: the install script refuses a tag that does not match the files in `sandbox/`, so the
  config alone cannot go back.
- **Storage driver.** `storage.conf` sets `overlay`, so layers are shared and the unpacked image is about its Docker size.

**Charts to the phone and to the Webapp.** Measured on the v1.0.3 image (`check-bump.py` check 11 repeats it):

- *Signal.* Hermes cannot see a file in the sandbox, so it copies it out: `gateway/media_fetch.py` `fetch_remote_media` runs
  `readlink -f` and `head | base64` in the sandbox and writes `cache/documents/remote_<id>_<name>`, which `hermes-signal` mounts.
  A `MEDIA:/workspace/chart.png` line therefore reaches the phone as an image.
- *Webapp.* The Webapp chat (`tui_gateway`) has no such copy. The browser reads the file through `/api/fs/read-text`,
  `/api/fs/read-data-url` and `/api/files/stream`, which look in the `hermes` container. With a named volume at `/workspace`
  and `container_persistent: false` there is no host path for it, so these routes answer 404 for both an inline image
  (`MEDIA:`) and a widget file (`::preview{file=...}`). That is a finding of FRE-1843. A host path that both runtimes see
  fixes it, but a host path for `/workspace` would break the Signal copy-out and the disk bound of "Disk bound (sandbox)".
  FRE-1848 uses a second, separate folder for it: `/output` (next section).
- *Widget frame.* The inline widget (`::preview`) runs in `/assets/webapp-preview.html`, which Hermes serves with
  `script-src * data: blob: 'unsafe-inline' 'unsafe-eval'` and `connect-src *`: an inline script runs and an outside script
  loads (measured in Chromium with the real page and header; the same widget under the policy of the "open as static copy"
  function, `default-src 'none'`, runs nothing). So no charting library is in the image. The check-bump check 11 fails if a
  later version closes the policy.
- *The fix for the Webapp gap* is the output folder of the next section (FRE-1848). `/workspace` still cannot be read by the Webapp.

## Sandbox output folder (FRE-1848)

A file that the model writes in `/workspace` does not show in the Webapp (the finding of FRE-1843: the file routes cannot read the
named scratch volume). The first fix was a plugin that copied the file out. It rested on private Hermes names, so the owner replaced it on 2026-12-14 with
Hermes's own design: an export mount.
Hermes v1.0.3 names `/output` for it (`gateway/run.py`, `_DOCKER_MEDIA_OUTPUT_CONTAINER_PATHS`), and `gateway/platforms/base.py`
`_translate_docker_container_media_path` turns `MEDIA:/output/chart.png` into a host path through the `docker_volumes` list.

| Where | What |
|-------|------|
| Host | `/opt/data/output`: a 128 MB ext4 loop file system (`/var/lib/hermes-output.img`, fstab line). Owner `hermes-sandbox`, mode 755 |
| `config.yaml` | `terminal.docker_volumes: ["seshat_hermes_scratch:/workspace", "/opt/data/output:/output"]` |
| Sandbox | `/output`, read-write. `/workspace` stays the scratch tmpfs |
| `hermes` | The same host folder at the same path `/opt/data/output`, read-only, `create_host_path: false`, `propagation: rslave` |
| `hermes-signal` | The same, read-only (signal-cli gets the path, see below) |
| `hermes-podman.service` | `ReadWritePaths=/opt/data/output`, `RequiresMountsFor=` and `AssertPathIsMountPoint=` for it. The rest of `/opt/data` stays a read-only bind |
| `hermes-output-prune.timer` | Daily. Runs as `hermes-sandbox`: `find /opt/data/output -xdev ... -mtime +13` (14 days or more), files and links first, then every empty directory (no time test: deleting a file sets the mtime of its directory). `lost+found` is pruned (the user cannot read it). It is skipped when the folder is not a mount point |
| `hermes-podman-check` | Every minute: `crit` when `/opt/data/output` is not a mount point, and `crit` when a running `hermes` or `hermes-signal` container sees another device number at that path than the host (it started before the mount) |
| `SOUL.md` | One rule: write every file that the owner must see to `/output`, and show it with `MEDIA:/output/<name>` or `::preview{file="/output/<name>"}` |

**Why the same path on three sides.** The Podman service resolves the host side of the volume on the HOST. Hermes (in Docker) turns
`/output/chart.png` into `/opt/data/output/chart.png` and reads that path INSIDE its own container. signal-cli (in Docker) gets the same
path in the send request. A different path on one side gives a 404 (Webapp) or RPC error -32603 (Signal). The path must also stay under
`/opt/data`: the Webapp file routes lock every read to the managed root `/opt/data` (`_hosted_fs_read_guard`), except a file directly in one
of the media caches. A dedicated folder under `/opt/data` is read; a folder elsewhere answers 403. The `cache/documents` folder was not
used: Signal inbound documents and the `remote_*` copies live there.

**What was measured** (Hermes v1.0.3 image, uid 10001, the real `config.yaml`; `check-bump.py` check 12 repeats the main facts):
the translation maps `/output/chart.png` to `/opt/data/output/chart.png`; a link in the folder that leaves it is refused (the translator
resolves with `strict=True` and keeps the result inside the host root); the Webapp file routes accept a file under `/opt/data`; the
delivery check (`validate_media_delivery_path`) is the Signal-side check; `/workspace/...` stays on the old path (the copy-out of
`fetch_remote_media`, unchanged).

### The cost (the owner accepted all three on 2026-12-14)

1. **Approval prompts.** A host path in `docker_volumes` makes Hermes treat the sandbox as not isolated (`tools/terminal_tool.py`
   `_docker_has_host_access`; `approval/gate.py` `_should_skip_container_guards`). A command that looks dangerous now asks the owner for
   approval, on Signal or in the Webapp: measured for `rm -rf`, `find ... -delete` and `chmod -R 777`. An ordinary command
   (`python3 plot.py`) does not ask. A scheduled job gets such a command denied (`approvals.cron_mode: deny`, `unattended_mode:
   deny`). The named scratch volume alone did not do this. Nothing in Hermes avoids it: the translation and the guard read the same list.
   `check-bump.py` check 12 pins it. If a Hermes version stops doing this, the note here is out of date.
2. **The folder is shared by every sandbox.** All sandboxes (the Signal session, the Webapp session, one cron job) see the same
   `/output`. Measured with two throwaway sandboxes: the second read the first one's file, overwrote it and deleted it. There is one owner
   and one session at a time, so this is accepted. The model is told to keep nothing private there (`SOUL.md`). No inbound document, no
   Hermes data and no `remote_*` copy is in the folder.
3. **The sandbox can plant a file that Hermes then serves and sends.** The model could already make Hermes send any `/workspace` file
   (through `fetch_remote_media`). Now there is no copy and no 50 MB cap in between: the cap is the 128 MB file system and the limits of the
   readers (Webapp, signal-cli). Hermes' own checks apply: the deny list of the delivery check, the `.env` name rule, and the refusal
   of a link that leaves the folder. The outbound upload guard (`agent/outbound_files.py`: secret scan, type check) is not on this path, as it
   is not on the `/workspace` path. One residual risk: the sandbox could swap the final path component for a link between the check and the
   read. The managed read root still limits it to a non-sensitive file under `/opt/data` that uid 10001 can read.

Also: files are mode 644 in a folder of mode 755, because the image drops supplementary groups (`s6-setuidgid`), so uid 10001 reads as "other". A
file that the model sets to mode 600 is not readable by Hermes (403 "File is not readable"). The `noexec` flag of the host mount is not
inherited by the sandbox bind (a script in `/output` runs), so the folder is not a boundary for execution.

### Disk, lifetime and the model

- **Bound.** 128 MB, a file system of its own, so a full `/output` cannot touch the Podman store. A write that does not fit fails with
  "No space left on device"; the model can delete a file and go on. Without the mount the runtime does not start (`AssertPathIsMountPoint`), and the
  check shows `crit`.
- **Lifetime.** A file stays after the sandbox is gone (a sandbox is removed at the end of the session). Hermes' 24-hour cache cleanup does not touch
  the folder (it covers only its own cache directories, and `hermes` mounts the folder read-only). The daily timer deletes files older than 14 days,
  so a chart in an old Webapp chat then shows nothing.
  The prune runs as `hermes-sandbox`, never as root, and follows no link. A file that a sandbox process made under a subuid (a non-root container user)
  sits in a folder that `hermes-sandbox` owns, so the user can remove it. A directory that such a process made, with files in it, the user cannot
  empty: the prune skips it (the `-` in front of `ExecStart` keeps the unit from failing on it, and the second pass runs). It still counts against the 128 MB.
  The model can delete it from inside a sandbox, or the admin can, as root, by hand. The answer keeps the path `/output/...` in the history, so the model never sees a host path.
- **The model.** Hermes adds no hint for `/output` (v1.0.3: the word appears only in a start warning and a comment). `SOUL.md` carries the rule.
  Whether Qwen4 follows it needs a live turn (owner check below). When the `/output` volume exists, Hermes' start warning "no explicit
  host-visible output mount" is gone: `docker logs hermes-hermes-1 2>&1 | grep -c 'no explicit host-visible'` prints 0.

### Deploy order (master)

The host steps need root. The order matters. The folder must be mounted before `hermes` and `hermes-signal` bind it
(`create_host_path: false` stops the start otherwise), and `hermes` and `hermes-signal` must be stopped while the install script runs: it
removes the old sandboxes while the running `hermes` still holds the old `config.yaml`, so a sandbox that Hermes creates in that window has no
`/output`, and Hermes reuses it. After a reboot, `x-systemd.before=docker.service` orders the mount before Docker, and `propagation: rslave` lets a later mount
reach a running container (measured with a throwaway container: a tmpfs that is mounted after the container started shows up with `rslave`, and does not
with the default `rprivate`).

1. Merge. `cd /opt/seshat && git pull`.
2. `cd /opt/seshat/docker/hermes && docker compose -p hermes stop hermes hermes-signal` (Hermes and Signal are down from here until step 6).
3. `sudo docker/hermes/podman/install-podman.sh --dry-run`, read it, then run it (redirect the output). It makes and mounts the file system,
   installs the unit and the prune timer, restarts `hermes-podman.service` (this stops every sandbox) and removes the old sandboxes (the
   volume list is part of the fingerprint). It stops when `/opt/data/output` is a plain directory with files. Check:
   `mountpoint /opt/data/output; stat -c '%U:%a' /opt/data/output` (prints `hermes-sandbox:755`);
   `systemctl is-active hermes-podman.socket`; `sudo systemctl start hermes-podman-check.service; systemctl status hermes-podman-check.service --no-pager | head -3`
   (success); `systemctl list-timers hermes-output-prune.timer`; `sudo systemctl start hermes-output-prune.service` (exit 0).
4. `docker compose -p hermes build hermes-config` (the plugin layers go).
5. `check-bump.py` in the new image with the command of "Hermes version bump": it prints `PASSED` and the check 12 lines.
6. `docker compose -p hermes run --rm -e HERMES_CONFIG_RESEED=1 hermes-config` (only if this change edits `config.yaml`), then `docker compose -p hermes up -d --force-recreate --no-deps hermes hermes-signal`.
   The Signal gap is steps 2 to 6.
7. Check: `sudo systemctl start hermes-podman-check.service` succeeds (it compares the device numbers); `docker exec hermes-hermes-1 sh -c 'ls -ld /opt/data/output; touch /opt/data/output/x'` (the touch must fail: read-only);
   `docker exec hermes-hermes-1 grep -c 'output:/output' /opt/data/config.yaml` prints 1; the warning count above prints 0.

### Rollback

1. Revert the commit. Then repeat the deploy order with the reverted tree: stop `hermes` and `hermes-signal` (step 2), run
   `sudo docker/hermes/podman/install-podman.sh` (it installs the old unit without the mount assertion and restarts the runtime), build
   (step 4) and recreate (step 6): `hermes` and `hermes-signal` no longer bind the folder, and the old plugin returns with the old image.
   The folder can stay mounted: nothing binds it.
2. To remove the folder too (as root): `systemctl disable --now hermes-output-prune.timer; rm /etc/systemd/system/hermes-output-prune.*;
   systemctl daemon-reload; umount /opt/data/output; sed -i '\|^/var/lib/hermes-output.img |d' /etc/fstab; rm /var/lib/hermes-output.img;
   rmdir /opt/data/output`. `uninstall-podman.sh` (the whole runtime) does the same, and `--purge` also deletes the image file (not when the unmount failed: the script keeps the file and says so).

### Owner check (a live turn; needs the owner's go)

1. In a new Webapp chat, ask for a chart of three numbers drawn with matplotlib. Check that the model wrote it to `/output` and that the image shows.
   Ask for a small interactive widget (`::preview`): it shows and reacts. Reload the page: both still show.
2. Ask the same chart on Signal: the phone gets the image (this proves the `hermes-signal` bind).
3. Ask the model to delete a folder with `rm -rf`: you get an approval prompt (the accepted cost).
4. `df /opt/data/output` shows 128 MB.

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
   - `AGENT_EXA_API_KEY` and `AGENT_BRAVE_API_KEY` are set in `/opt/seshat/.env`. Hermes gets no Linear key.
   - `pass hermes/owner-uuid` is optional now. Step 7 creates it.
3. `cd /opt/seshat && docker/hermes/write-env.sh`. It prints only the file name and the mode. In
   `.env` the last `NAME=` line wins and an unquoted ` # comment` is cut, as python-dotenv does. The
   script writes eleven variables (four for Signal and search, four for the Webapp, three vendor keys: see "Vendor models"; twelve before FRE-2049) and no Linear variable. Rerun it after the Linear removal (FRE-1839): the
   old `.env.hermes` still holds `HERMES_PROVIDER_LINEAR_API_KEY` until the script overwrites it.
4. Build: `cd /opt/seshat/docker/hermes && docker compose -p hermes build`.
5. **Register the number before the first `up`.** The daemon itself does not need it: measured with
   signal-cli 0.14.11, the multi-account daemon (no `--account`) starts with an empty data volume, logs
   "Starting daemon in multi-account mode", answers `/api/v1/check` with 200 within 4 seconds, stays up,
   and `listAccounts` returns `[]`. (Only the old `--account` form exited for an unregistered number.)
   The builder did not measure two things: what Hermes does with an unregistered account, and whether a
   running daemon picks up an account that a one-off container registers later. So register first, with
   the daemon not running, as in the next section. If you register while it runs, restart it:
   `docker compose -p hermes restart hermes-signal`.
6. `docker compose -p hermes up -d`. **First deploy of FRE-1839 attachments (an update of a running
   stack):** this recreates `hermes` and `hermes-signal` (the Signal keys stay, the account stays
   registered). The `hermes` start prints "[stage2] Changing hermes UID to 10001" and takes a little longer
   (one walk of the data volume). Do not start the old `hermes` container again afterwards: it runs as 10000
   and cannot write the cache directories. Check: `docker compose -p hermes logs hermes-config hermes | grep stage2`,
   then the two live checks AC-14 and AC-15.
7. **Owner id (UUID).** Signal can hide the owner's phone number, so a message from the owner may carry
   only the UUID, and Hermes drops it ("Unauthorized user" in the log although the number is right).
   After registration, in `/opt/seshat/docker/hermes`:

   ```bash
   OWNER_UUID="$(docker compose -p hermes exec -T hermes /opt/hermes/.venv/bin/python - < owner-uuid.py)" \
     && [ -n "$OWNER_UUID" ] && printf '%s\n' "$OWNER_UUID" | pass insert -m -f hermes/owner-uuid
   unset OWNER_UUID
   ```

   The script asks the daemon to resolve the owner NUMBER (from `SIGNAL_ALLOWED_USERS`) to its UUID
   (`getUserStatus`, signal-cli 0.14.11). It exits with status 1 and prints nothing when the number does
   not resolve to exactly one registered account. It never takes "the only identity" it can find. The
   value goes into a shell variable first and `pass insert` runs only on success, so a failed run never
   overwrites a good entry with an empty one. Nothing is shown. Then run `docker/hermes/write-env.sh`
   again and `docker compose -p hermes up -d hermes` (recreates the container with the new list). Never
   print the UUID.

   If the script exits 1 and prints "the owner number did not resolve to exactly one id", Signal gave no
   UUID for the number. A likely reason: the owner set "Who can find me by number" to "Nobody" (in the Signal app, under
   Privacy, Phone Number). The next step: the owner sets it to "Everybody" for this one run (or
   keeps it visible to contacts, if the bot number is in the owner's contacts), you run this step again,
   and the owner sets it back. If the daemon did not answer at all, check that `hermes-signal` is healthy
   and that the account is registered.

## Hermes telemetry: logs and usage into Elasticsearch (FRE-1854)

Design: `docs/superpowers/specs/2026-12-14-hermes-telemetry-design.md`. Hermes logs and one usage row for each
model call go to the index family `hermes-telemetry-<yyyy-mm>`, through a separate Filebeat (`filebeat-hermes`
in `docker-compose.cloud.yml`). Seshat does not read them for its own work. Phase 1 has no cost field.

| Part | Where | What it does |
|------|-------|--------------|
| Log files | `/opt/data/logs/agent.log` (and `agent.log.1` to `.3`) | Hermes writes them. INFO and above are shipped (`logging.level: INFO` is pinned in the overlay) |
| Usage hook | `usage-hook.py`, mounted read-only at `/opt/usage-hook.py` | Hermes runs it on `post_api_request` and `post_auxiliary_call`. It appends one JSON line to `/opt/data/logs/usage/usage.jsonl` |
| Consent file | `shell-hooks-allowlist.json`, copied by `hermes-config` to `/opt/data/shell-hooks-allowlist.json` (mode 600) at every `up` | Hermes runs a hook only if its exact `(event, command)` pair is here |
| Config | `config.yaml`, keys `hooks`, `hooks_auto_accept: false`, `logging.level` | The command is `/opt/hermes/.venv/bin/python -I -S /opt/usage-hook.py`, timeout 2 s. The same string is in the three places (`config.yaml`, the allowlist, the mount): `tests/scripts/test_hermes_usage_hook.py` checks that |
| Shipper | `filebeat-hermes` (profile `hermes-telemetry`) | Reads only the `logs` subpath of the data volume, read-only. Removes secrets and contact identifiers, keeps ids and free text (`config/filebeat/filebeat-hermes.yml`, `hermes-redact.js`) |

**What the hook copies.** A fixed list: `ts_ms`, `session`, `turn`, `platform`, `model`, `provider`,
`api_duration`, `finish_reason`, the five token counters, `api_call_count` and, for an auxiliary call, `aux_task`.
It never reads `response`, `assistant_message`, `base_url`, `tool_input` or `cwd`. A field that a later Hermes
version adds is not copied. It prints nothing and exits 0 on every error, because Hermes writes the first 400
characters of a hook's stderr into `agent.log`.

**The control against another hook.** The consent file is not the control: the Webapp route `/api/ops/hooks` can
store an approval. The control is the Webapp sign-in and the FRE-1841 boundary. `hooks_auto_accept: false` is
pinned in the overlay. Do not use `HERMES_ACCEPT_HOOKS` or `--accept-hooks` anywhere. `hooks.*` is **not** pinned: the re-apply
command of `hermes-config` overwrites `config.yaml` before the overlay check runs, so a pinned `hooks.*` would stop Hermes after a rollback.

**Rollback is one revert** of all Hermes-side files together: `docker-compose.yml`, `config.yaml`,
`managed-config.yaml`, `shell-hooks-allowlist.json`, `usage-hook.py`, `check-overlay.py` and `check-bump.py`.
Then redeploy Hermes. Stop the shipper with `docker compose -f docker-compose.cloud.yml stop filebeat-hermes`.
The index and the Elasticsearch user can stay.

**Runbook (master).**

| Symptom | Check |
|---------|-------|
| Log rows, but no usage rows, after a Signal turn | The hook does not run. Look in `agent.log` for `shell hook ... not allowlisted`, `shell hook failed` or `timed out`. Then `ls -l /opt/data/shell-hooks-allowlist.json` in the data volume (owner 10001, mode 600) and run `check-bump.py` check 13 |
| `shell hook timed out after 2` | The disk is slow. The hook delays a model call by at most 2 s. Look at the disk first |
| Neither log rows nor usage rows | `make check-filebeat-hermes`, then `docker logs cloud-sim-filebeat-hermes` (names and counts only): a 401 means the password of `filebeat_hermes` and the stored one differ; a `mapper_parsing_exception` means the template was not applied first |
| The volume is missing (`docker compose up` of the shipper names it) | Hermes has not run yet. Start Hermes once (`make harness HARNESS=hermes`), then `make rebuild-filebeat-hermes` |
| Filebeat warns `cannot create a file descriptor for an ingest target` and no log row arrives | The shipper cannot read `agent.log`. Hermes writes the three log files mode 0660, owner 10001, group 10000; the shipper is root with no capability, so it reads them only through `group_add: ["10000"]` in `docker-compose.cloud.yml`. Check `ls -ln` of the logs folder in the data volume (group 10000) and `docker inspect --format '{{.HostConfig.GroupAdd}}' cloud-sim-filebeat-hermes`. After a Hermes bump, `check-bump.py` check 14 pins the gid: if it fails, change `group_add` and `SHIPPER_LOG_GID` in `check-bump.py` together, then `make rebuild-filebeat-hermes` and recreate the service |
| A change of the filter | `make rebuild-filebeat-hermes` (no other deploy path rebuilds the shipper), then `make check-filebeat-hermes`. The hash covers `filebeat-hermes.yml`, `hermes-redact.js` and `Dockerfile.filebeat` |
| `make harness HARNESS=hermes` | It builds the shipper with the hash (it runs `make rebuild-filebeat-hermes`) and starts it. **Do not run it between steps 1 and 4 of the deploy order** (design, "Deploy order"): the shipper writes to Elasticsearch at once, and the template gate must pass first |

The volume name `hermes_hermes_data` is the Compose project name plus the volume key. A change of either breaks the
shipper. `HERMES_DATA_VOLUME` overrides the name, and a test compares the default with this compose file.

## Learning loops (FRE-1853)

Hermes learns in three background loops. FRE-1839 turned them off to save model calls. FRE-1853 turns them on
("Hermes runs as designed", owner, 2026-12-13/14), and every change that they make to the two memory files and to
the skills comes to the owner as a proposal. All keys are in `config.yaml`, with the v1.0.3 source file and line
beside each key.

### What each loop does, and when it calls the model

| Loop | What it does | Model call |
|------|--------------|------------|
| Background review | After a turn, a forked agent reads the conversation and proposes writes to `MEMORY.md` and `USER.md` and new or changed skills | One request series per review. It fires after the 10th user turn (`memory.nudge_interval`, default 10) and after 10 tool iterations (`skills.creation_nudge_interval`, default 10, `agent/agent_init.py:1195`). Since FRE-1845 it is pinned to `qwen4`: a fork on `provider: auto` takes the parent runtime, which is a paid model after a switch. The pinned fork goes to the Caddy listener on `:8600` with `providers.qwen4.extra_body` (thinking on) and a cold prompt cache (owner, 2026-12-15). The block takes no `extra_body`, because the code reads none (`agent/background_review.py:329-367`; "Vendor models") |
| Session titles | The first message gives an instant title with no model call. Then one model call makes a better title | One call per new session, from the first message, on `qwen4` with the `worker` body (thinking off). A session whose title stays a placeholder or fails gets up to two more tries, on its 2nd and 3rd message. `model_upgrade_enabled` stays at its default (true). Set it to false to keep only the instant title and make no call |
| Curator | About once a week, after two idle hours, it marks agent-made skills stale after 14 unused days and moves them to `skills/.archive/` after 30. It never deletes, and it never touches skills that came with Hermes | None. `curator.consolidate` is false, so only the deterministic prune runs. The model-based merge pass runs only when someone types `hermes curator run --consolidate` in the container. That run reads `auxiliary.curator`, which is pinned to `qwen4` with the `worker` body |

The review loop is the only one that can write. Its writes wait for the owner. The curator moves a skill into
`.archive/` without asking (a rename; `hermes curator list-archived` shows it and `hermes curator restore <skill>` brings it back).

### Approve or reject a proposal

Both approvals are on: `memory.write_approval` and `skills.write_approval`. A write is staged under
`pending/memory` or `pending/skills` in the Hermes data volume, and nothing is saved until the owner approves. The commands
are the same on Signal and in the Webapp chat (send them as a message):

| Command | Effect |
|---------|--------|
| `/memory pending` | List the staged memory writes. A review proposal carries the tag `[auto]` |
| `/memory approve <id>` | Save that write to `MEMORY.md` or `USER.md` |
| `/memory reject <id>` | Drop it |
| `/skills pending` | List the staged skill writes |
| `/skills diff <id>` | Show the change in full. On Signal the text is cut at 3000 characters |
| `/skills approve <id>` | Apply it |
| `/skills reject <id>` | Drop it |

The Webapp lets `/skills` run only the subcommands `pending`, `approve`, `reject`, `diff` and `approval`
(`desktop_subcommands`, `hermes_cli/commands.py:256-257`; `tui_gateway/methods_tools.py`). `/memory` takes `pending`,
`approve`, `reject` and `approval` (`hermes_cli/commands.py:258`). Memory writes that the model makes in a turn are
staged as well, because the gateway registers no inline prompt (`approval/write_approval.py:204-220`).

`/memory approval off` and `/skills approval off` write the key into the data volume. In the Webapp container they have no effect,
because the managed overlay pins both keys and wins at read time (`managed-config.yaml`, `check-overlay.py`). The
Signal container has no overlay: there, the owner's command turns the gate off until the next `up`, which copies
`config.yaml` over it again. Only the allowlisted owner can type it.

### Checks after the deploy (master)

Needs the owner's go for a live turn. Never send a turn without it.

1. **Does the review run?** It does not fire "after a few turns". Count 10 user turns in one session. Then look for a second
   `POST /v1/chat/completions` from the Hermes address on `caddy:8600` after the 10th turn, with no 4xx or 5xx, and no line
   from the egress proxy. A staged write appears as a file under `pending/memory` or `pending/skills` in the data volume
   (list the names only), and as an entry in `/memory pending` or `/skills pending`. The command `/refine` forks a review
   too, but it ignores `enabled`: it proves nothing about the setting.
2. **Silent skips.** The review does nothing, and logs nothing, in four cases. (a) A hosted scope:
   `host_feature_enabled("background_review")` is false (`run_agent.py:802-804`). Only `tui_gateway/hosted_room_service.py`
   binds a hosted scope, and the gateways of this stack do not use it, but this is not proven live. (b) A safe-worker
   or one-shot run: `safe_worker_enabled()` or `finite_turn_required()` (`agent/background_review.py:313`). (c) The idle
   queue (`defer: auto`) holds a review only when the runtime is a llama-server that Hermes itself manages, and
   there is none here (`agent/review_idle_queue.py:45`). (d) A delegated child agent. If the 10th turn brings no second
   request and no staged file, read the Hermes log around it before you call it a fault.
3. **Titles.** The title request has `response_format` with a JSON schema and `max_tokens` 16384. It also carries
   `reasoning_effort: "none"`, a key that no other Hermes request to `qwen4` carries. The Qwen4 template may answer 500
   for it (see the comment in `config.yaml`). In the Caddy log, find the first request of a new session that has the schema.
   A 200 and a session title in the Webapp list mean that it works. A 500, with "Title generation failed" in the
   Hermes log, means: set `auxiliary.title_generation.model_upgrade_enabled: false` and redeploy.
4. **Refusals.** The proxy log shows no refused call from a loop.

## Vendor models (FRE-1845)

The owner wants Hermes to have the models of Seshat's catalog (`config/models.yaml`), selectable in the Webapp picker
and with `/model` (owner, 2026-12-13 and 2026-12-15). Qwen4 stays the main model, and every helper call stays on it.
The owner chose the simple route while Hermes is on trial: a spending cap at each vendor and no shared cost gate with
Seshat. The gate is a later job, and only if Hermes stays.

### What is selectable

| Provider key (`config.yaml`) | Host | Models (ids of the catalog) | Key variable | Cap at the vendor |
|------------------------------|------|-----------------------------|--------------|-------------------|
| `vendor-anthropic` | `api.anthropic.com` | `claude-sonnet-5`, `claude-sonnet-5-6`, `claude-opus-5-6`, `claude-haiku-5-5` (the default) | `HERMES_ANTHROPIC_KEY` | A workspace of its own, with a spend limit |
| `vendor-openai` | `api.openai.com` | `gpt-6.2-sol`, `gpt-6.1-sol`, `gpt-6-luna`, `gpt-5.4-mini` | `HERMES_OPENAI_KEY` | A project with an enforced hard limit |
| `vendor-scaleway` | `api.scaleway.ai` | `glm-5.3`, `deepseek-v4.1-flash-1214` | `HERMES_SCALEWAY_KEY` | None (accepted). The key belongs to an IAM application with `GenerativeApisModelAccess` only |

`Qwen3.8-Flash-Next` waits until the owner's Mac serves it again. The context windows are those of the catalog
(200,000 and 1,000,000 for Anthropic, 1,050,000 and 128,000 for OpenAI, 262,144 for Scaleway).
FRE-2049 (owner, 2027-01-02) removed `vendor-ovh` (`Qwen3.8-27B`), `claude-sonnet-5-5` and `claude-haiku-4-5-20251001`, and made
`claude-haiku-5-5` the default model of `vendor-anthropic`. The OVH key variable `HERMES_OVH_KEY` is gone from Hermes: Hindsight reads its own
variable (`HINDSIGHT_API_EMBEDDINGS_OPENAI_API_KEY`, `.env.hindsight`) and keeps the OVH host on its own squid list. `pass hermes/OVH-API-KEY` stays as the source of that value.

### Each choice

1. **Custom providers, not the built-in ones.** Hermes has built-in `anthropic` and `openai-api` providers. Their key
   names are scanned: `OPENAI_API_KEY` alone turns on voice transcription with OpenAI Whisper (`stt.enabled` detects a
   provider by itself, `hermes_cli/config_defaults.py:1138-1145`, `speech/transcription/cloud.py:516-529`), the credential
   pool reads them (`agent/credential_pool.py:2662-2700`), and the picker shows the whole vendor catalog under them
   (`model_switch_providers.py:845-864`). A custom provider reads the name that its own `key_env` gives. `ANTHROPIC_API_KEY`
   and `OPENAI_API_KEY` are never set anywhere in Hermes. A test fails if `config.yaml`, `docker-compose.yml`,
   `write-env.sh`, `managed-config.yaml` or the written env file names a key variable that Hermes scans.
2. **The picker shows exactly the listed models.** Each provider has `discover_models: false`, a list of models and a
   `context_length`. Source (v1.0.3): `_discover_flag` (`model_switch_providers.py:583`) gives `discovery_allowed` False;
   then `discover_endpoint` (:803-819) sets `probe_live` False, and `_discover_endpoint_models` (:608-649) reads no cache
   and returns `(None, False)`. So `_absorb_entry_models` (:527-538) is the only source: the `default_model` and the keys of
   `models:`. The context-length lookup returns the configured value before any network step
   (`agent/model_metadata.py:2162-2171`), so it sends no GET to `/models`. Measured in the Hermes image with
   `--network none`, fake keys and a counter on every socket connect and name lookup: the Webapp payload
   (`build_models_payload(load_picker_context())`) holds `qwen4` and the three providers with exactly the models above,
   and the only lookup is `models.dev` (the old `config.yaml` makes the same lookup; the proxy refuses it). With
   `discover_models` set to true in the same run, the picker looks up each of the three vendor hosts. The probe is `picker-probe.py` in this folder: it prints the rows, checks them against `config.yaml`, checks the context windows and fails if a vendor host is looked up or connected to. The command is in its docstring; run it again after each Hermes version bump.
3. **Windows and output caps.** Every model has its own `context_length`. The provider value is the smallest window of
   its group. Hermes v1.0.3 reads `extra_body` per provider and not per model. Scaleway has two (16384 and 32768): it takes 16384, because glm-5.3 refuses more
   (`config/models.yaml`, FRE-1692). Anthropic: Hermes sets `max_tokens` itself, from a table that equals the catalog for the
   four models (`agent/anthropic_adapter.py:126-144`; `claude-sonnet-5-6` matches `claude-sonnet-5`, and `claude-opus-5-6` takes the default 128,000). OpenAI: no cap is set, because the catalog caps differ
   (8,192, 8,192, 128,000 and 128,000) and there is no place for one per model. The project hard limit at the vendor bounds the cost.
4. **Reasoning efforts.** Hermes sends `medium` for a custom provider when no effort is set (`default_reasoning_config`,
   `plugins/model-providers/custom/__init__.py:51-58`). The two Scaleway models declare the effort set of their
   catalog domain (`reasoning_efforts`). The entry clamp of the chat transport (`agent/transports/chat_completions.py:167`,
   `clamp_chat_reasoning`, `agent/reasoning_effort.py:490-494`) maps a level that is not declared to the nearest WEAKER declared level
   (`clamp_effort`, :171-201), or to the weakest if none is weaker. Measured in the image (`check-bump.py` check 16):
   - `deepseek-v4.1-flash-1214` declares `[low, high]`, so an unset effort (`medium`) goes out as `low` (Scaleway answers 400 for `medium`: "must be low, high, xhigh, max, or an integer within [1, 100]"; measured on 1214).
   - `glm-5.3` declares `[low, high, max]` (FRE-2044: Scaleway turns a request for `medium` into `max`, so `medium` is not a level; before, the set was
     `[low, medium, high]`). An unset effort (`medium`) therefore clamps to `low`. FRE-1699 saw reasoning use the whole output cap
     and return no answer, and the catalog default mode is `low`. The config also sets the default per model:
     `agent.reasoning_overrides` (`glm-5.3: low`, `deepseek-v4.1-flash-1214: low`; `hermes_constants.py:1475-1546`, read before
     `agent.reasoning_effort` on every surface). The wire level is `low` for both. A person can raise it per session with `/reasoning`.
   - The cap is 16,384 for both models in v1.0.3 (`extra_body` is per provider). The catalog runs DeepSeek at `high` with 32,768;
     at `low` and 16,384 reasoning is short, so `low` is the safer setting. `high` with 16,384 is the case to watch.
   - The OpenAI models keep `medium`. `claude-haiku-5-5` (the default Anthropic model since FRE-2049; Haiku 4.5 sent no thinking field at all) gets
     adaptive thinking: `_thinking_kwargs` sends `thinking: {type: adaptive}` and `output_config.effort` (an unset effort is `medium`, the catalog
     default mode), and Hermes sends no temperature, top_p or top_k for it (`_forbids_sampling_params`). Its output cap is 128,000 and its window
     1,000,000, with a higher price above 100,000 input tokens: the compression ceiling keeps a session near 65,536. `/reasoning none` sends
     `thinking: disabled`, which Haiku 5.5 accepts at effort `high` or below (FRE-1621 research note; not measured live).
     Measured in the image and pinned by `check-bump.py` check 16, with a Haiku before 5.5 as the control (it sends neither field).
   - `claude-sonnet-5-6` and `claude-opus-5-6` (FRE-2044) take the adaptive form with `output_config.effort` (an unset effort is `medium`,
     which is also the provider default), and Hermes sends no temperature, top_p or top_k for them (`_forbids_sampling_params`, read in the image).
     Both models refuse thinking switched off in any form. `_accepts_thinking_disable` returns true for them, so `/reasoning none` sends
     `thinking: disabled` and Anthropic answers 400. Hermes v1.0.3 lists only `claude-opus-5-5` and `claude-sonnet-5-5` as exceptions. Do not
     turn reasoning off on these two models. Opus 5.6 also needs 30 days of data retention at Anthropic.
   Not measured live: the paid check shows the wire values.
5. **Transport.** Anthropic uses `anthropic_messages`. OpenAI sets none: Hermes takes the Responses API for the host
   `api.openai.com` by itself (`hermes_cli/runtime_provider.py:143-160`).

### Pins that keep paid models out of background work

| Key | Value | Why |
|-----|-------|-----|
| `stt.enabled` | `false` | Speech-to-text detects a provider by itself. Closed for good, whatever key names exist |
| `cron.model`, `cron.model_provider` | `unsloth/qwen4-35b-a3b`, `qwen4` | The order is: the pin of the job, then these two, then `model.default` (`cron/scheduler.py:1538-1567`). A job without a model no longer follows `model.default`, which `/model --global` can set to a paid model. Measured in the image: a job with no model gets qwen4. The scheduler lets a per-job pin win over `cron.model_provider` (`cron/scheduler.py:1685`), so a job that a user pins (dashboard, `hermes cron create --model`, a hand-edited job) still follows the pin. The model cannot pin a job: the `cronjob` tool forwards no `model`, `provider` or `base_url` (`_HANDLER_FORWARDED_ARGS`, `tools/cronjob_tools.py:1283-1290`, left out on purpose: "the agent must not point unattended spend at a different model") |
| `auxiliary.background_review` | provider `qwen4`, model `unsloth/qwen4-35b-a3b` | With `auto` the fork takes the parent runtime (`agent/background_review.py:352`). Pinned, it is `routed` (:353-363). Measured in the image: from a parent on `vendor-anthropic` the review gets the Qwen4 model, the Caddy URL and `providers.qwen4.extra_body`. **The block takes no `extra_body`**: the routed branch reads provider, model, base_url and api_key of the block, and the request body of the provider. The one other key that it reads, `reasoning_effort` (`_routed_reasoning_config`, :1005-1020), only adds a top-level `reasoning_effort: "none"` (`plugins/model-providers/custom/__init__.py:76-80`), and the provider block still sends `enable_thinking: true`. So the thinking-off `worker` form that `curator` uses cannot be applied to the review (traced in the source, not probed on the wire); it runs with thinking on and a cold cache (owner accepted, 2026-12-15) |
| Every other auxiliary task | provider `qwen4`, model `unsloth/qwen4-35b-a3b` | The 19 tasks of `hermes_cli/config_defaults.py:745-800` plus `kanban_estimator` (20 blocks) are all pinned (a test lists them and fails on a new block). These can run in this deployment through a slash command or an MCP server: `goal_judge` (`/goal`), `review` (`/review`), `moa_reference` and `moa_aggregator` (`/moa`), and `mcp` (a sampling request of the Context7 server; `sampling.enabled` defaults to true, `tools/mcp/connection.py:620-623`). The others belong to features that are not enabled (voice, text-to-speech, kanban, profiles, group rooms, the mail monitor, the memory query rewrite: the Hindsight plugin does not call it) |

**The pins are not locked.** The Webapp Models page writes `auxiliary.<task>` and can reset every slot to `auto`
(`hermes_cli/web_server_config.py:886-898`, route `/api/model/set`); the managed overlay does not block
it (it pins none of `auxiliary`, `cron` and `stt`), and since FRE-1860 nothing else does either: `hermes-config` no longer writes
the file at every `up`, so a saved slot stays until master runs the re-apply command. Pinning
these keys in `managed-config.yaml` is a design change (the overlay wins at read time) and is left to the owner.

A pin does not stop every hop. A capacity error of a qwen4 helper call (402, 429, connection, timeout, 5xx) hops to the live main
model (`agent/auxiliary_error_policy.py:26-31`, `auxiliary_client.py:4034-4076`). In a paid session that is the paid model.
Compression on qwen4 has a window of 65,536 (`auxiliary.compression.context_length`, FRE-1861; the Qwen4 window itself is
98,304), and Hermes lowers the compression threshold to it
(`agent/conversation_compression.py:2057-2060`), so a paid session stays near 65K of context. The prompt-cache keep-alive
(`agent/prompt_cache_lifecycle`) has no config key: it re-sends the last request of a paid session with `max_tokens` 1, at
most three times per user message and only when it costs less than the rewrite that it prevents.

### Egress and keys

- `squid.conf`: `hermes_hosts` holds the three old hosts and the three vendor hosts (FRE-2049 took the OVH host out). The proxy image has the new tag
  `seshat-hermes-proxy:0.4`; `seshat-hermes-proxy:0.3` (with the OVH host for Hermes), `0.2` and `0.1` stay on the host for the rollback. The rules for the Hindsight
  subnet are unchanged, so Hindsight keeps its two hosts, the OVH host among them. The OVH host is on the Hindsight list only.
  `hindsight/egress-check.py hermes` expects 200 for the six Hermes hosts and 403 for the rest; `hindsight` expects 200 for its two hosts only.
- `write-env.sh` reads `pass hermes/ANTHROPIC-API-KEY`, `hermes/OPENAI-API-KEY` and `hermes/SCALEWAY_SECRET_KEY` (the
  spelling of each entry is its own) and writes the three variables (FRE-2049: `hermes/OVH-API-KEY` is no longer read here). A missing or empty entry gives a warning that names the
  entry, writes no line and does not stop the script. Never print a value.
- Deploy order of FRE-2049: run `write-env.sh` (it drops the `HERMES_OVH_KEY` line) BEFORE the recreate of `hermes`. `config.yaml` no longer names
  `HERMES_OVH_KEY` in a `key_env`, so Hermes no longer refuses that name for skill passthrough, and a stale line in `.env.hermes` would be accepted.
  The recreate of `hermes-proxy` (new tag 0.4) cuts the embedding and rerank egress of Hindsight for a few seconds.
- The sandbox gets no key: `docker_forward_env` and `env_passthrough` are empty, and Hermes refuses the three names for skill
  passthrough because `key_env` names them (`terminal_backends/local_env_policy.py:268-299`). `check-bump.py` check 3 tests it. A seeded
  negative (the same config with the `key_env` lines removed) fails that check.

### Accepted risks (owner, 2026-12-15)

- A Webapp sign-in can read the three keys. It already counts as a shell in the container.
- A shell in the container can use a key at its vendor host for any request, for example an upload to another account at that
  vendor. The sandboxed model cannot: it has no network and no key. The squid list works on host names only.
- Scaleway has no cap. A leaked key spends at the vendor rate limit. (Until FRE-2049 the OVH key was in the Hermes environment too, and a leak reached the Hindsight embedding key with it. It no longer is.)
- A failing qwen4 helper hops to the paid main model during a paid session.
- A paid session stays near 65K of context (the ceiling is `auxiliary.compression.context_length`, FRE-1861).

### Deploy (master, in order; only step 4 needs the owner's go)

1. The owner has set the caps at Anthropic and OpenAI. The owner dropped the cap proof on 2026-12-16 ("Move on"): no call runs until a vendor refuses.
2. `cd /opt/seshat && docker/hermes/write-env.sh`. It prints a warning for each missing entry and "12 variables" when all four exist.
3. `cd /opt/seshat/docker/hermes && docker compose -p hermes build hermes-proxy`, then `docker compose -p hermes up -d`. This recreates
   `hermes-config` (it copies `SOUL.md` and the other seeds), `hermes-proxy` (new tag) and `hermes` (it reads `.env.hermes` at start: do it at a quiet time).
   Since FRE-1860 it does not copy `config.yaml`: run the re-apply command before the `up` (it replaces the live file with the repo file).
4. The paid check, with the owner's go: one 1-token call per vendor through Hermes and its usage row in Grafana.
   (The cap proof is dropped, see step 1.)
5. No-cost checks:
   - The egress check of the Hindsight section, step 6, now expects the six hosts for `hermes`.
   - `/opt/data/config.yaml` in the volume holds `stt.enabled: false`, `cron.model`, `cron.model_provider` and the `background_review` pin.
   - The Webapp model list shows `qwen4` and the three providers with the models above, and nothing else.
   - The three names reach the `hermes` process and not the sandbox (AC-11, "Host-side check of a sandbox").
     Check by name and by a hash of the value, never by printing it.
   - No Hermes log file holds a key value. The loop below runs inside the container, reads each value from the process
     environment of the shell (it never goes to a command line or to the screen) and prints one count of matching lines per
     variable and file. A fixed string is matched (`grep -F`), so a key with a `.` or a `+` is no pattern. Each variable
     also gets a control line: the same count over a stream that holds the value once must print 1, or the instrument is broken.
     Expected: every `count` is 0 and every `control` is 1.

     ```bash
     docker exec hermes-hermes-1 bash -c 'for v in HERMES_ANTHROPIC_KEY HERMES_OPENAI_KEY HERMES_SCALEWAY_KEY; do
       [ -n "${!v}" ] || { echo "$v: not set"; continue; }
       echo "control $v $(printf "x %s y\n" "${!v}" | grep -cF -f <(printf "%s\n" "${!v}"))"
       for f in /opt/data/logs/*.log*; do
         if [ -f "$f" ]; then echo "count $v $(basename "$f") $(grep -cF -f <(printf "%s\n" "${!v}") "$f")"; fi
       done
     done'
     ```

     (Measured offline with fake values, a seeded log and `--network none`: the seeded value counted 2 lines, the other
     variables 0, the control 1, and no value appeared in the output.)
   - `check-bump.py` in the image: `PASSED`, with `passthrough refuses every secret name`.

### Rollback

Put the old files back (`git revert` of the merge), remove the four lines from `.env.hermes` (or run the old `write-env.sh`), set the
proxy tag to `seshat-hermes-proxy:0.2`, then `docker compose -p hermes up -d`. The vendor keys stay in `pass`; the owner can revoke them at
the vendors.

## Linear removal (FRE-1839, owner, 2026-12-13: "Don't give Hermes linear for now")

Hermes has no Linear access: no MCP server, no key, no proxy rule, no `SOUL.md` line. Context7 and Exa stay.
Seshat's own Linear tool and `AGENT_LINEAR_API_KEY` in `/opt/seshat/.env` are not touched. To deploy this to a
running stack (master, after the merge; never print a value):

1. `cd /opt/seshat && docker/hermes/write-env.sh`. It overwrites `.env.hermes` with eleven variables.
2. `cd /opt/seshat/docker/hermes && docker compose -p hermes build hermes-proxy` (the proxy image holds
   `squid.conf`).
3. `docker compose -p hermes up -d`. It reruns `hermes-config` (copies the new `SOUL.md` into the volume;
   `config.yaml` only through the re-apply command, FRE-1860) and recreates `hermes-proxy` (new image).
4. `docker compose -p hermes up -d --force-recreate --no-deps hermes`. The container reads `.env.hermes` and
   `config.yaml` only at start, so it must be recreated. Do not run `docker compose config` or
   `docker inspect` here: they print the values.
5. Confirm, counts only (each must print `0`; `grep -c` exits 1 on a zero count, which is fine):
   - `docker exec hermes-hermes-1 sh -c 'printenv | grep -c LINEAR'` (the old variable is gone)
   - `docker exec hermes-hermes-1 sh -c 'grep -c -i linear /opt/data/config.yaml /opt/data/SOUL.md'`
   - `docker exec hermes-hermes-proxy-1 sh -c 'grep -c -i "mcp.linear.app" /etc/squid/squid.conf'`
   - `grep -c LINEAR /opt/seshat/.env.hermes`

   Then the live check AC-13 and a Context7 question (Context7 must still answer).

## Hindsight memory trial (FRE-1856)

Phase 2 of the Hermes trial. Hermes keeps its built-in memory (`MEMORY.md`, `USER.md`, owner approval) and gets
a second memory, the Hindsight provider. Hindsight retains each turn, and it recalls facts into later turns.
The model is the Qwen4 of Hermes. The embedder is the OVH endpoint of Seshat (Qwen3-Embedding-8B, width 1024).
The reranker is Voyage rerank-3. Nothing of this touches Seshat's own data.

| File | Purpose |
|------|---------|
| `docker-compose.yml` | Two new services: `hindsight` (the server, `ghcr.io/vectorize-io/hindsight-api:1.3.0-slim`, pinned by digest) and `hindsight-db` (`pgvector/pgvector:0.8.2-pg17`, the pin of Seshat's own Postgres). Each setting of the server has a comment with the file and line of the pinned source |
| `Dockerfile.hermes`, `requirements-hindsight.txt` | The plugin is baked into the image at build time: seven files of the catalog commit `0aca9f80…`, one SHA-256 each, under `/opt/hermes/plugins/memory/hindsight`, and two hash-pinned packages (`hindsight-client`, `aiohttp-retry`). New tag `seshat-hermes:1.0.3-hs1` |
| `hindsight/config.json` | Seed of `$HERMES_HOME/hindsight/config.json`: mode `local_external`, `api_url` `http://hindsight:8888`, `trusted_project_dirs` empty. `hermes-config` copies it at every `up` |
| `hindsight/env.example` | The two key names of the env file `/opt/seshat/.env.hindsight`. Only `hindsight` reads that file |
| `hindsight/run.sh`, `hindsight/log-rotate.py` | The entrypoint of `hindsight` (PID 1, FIFO, SIGTERM to the server, waits for the rotator) and the copy of its stdout to a rotating file (the shipper reads files) |
| `hindsight/egress-check.py` | The proxy check of step 6 |
| `hindsight/memory-cleanup.py` | The cleanup of wrong memory units (FRE-1877, section "What Hindsight may keep"). Dry run by default |
| `hindsight/network-check.py` | The network check of step 7: what Caddy and the Hermes Webapp answer on the two Hindsight networks |
| `../../docker-compose.cloud.yml`, `../../config/cloud-sim/Caddyfile` | The new network `seshat_hindsight_model` (Caddy joins it; subnet `10.214.0.0/24`) and the guard `hermes_refuse`, which now refuses that subnet on every listener but `:8600`. A Caddy recreate is a deploy step (step 0) |

### What the trial rests on (all measured with the pinned versions)

- **No install at start.** `memory.provider: hindsight` is in `config.yaml` and in the managed overlay
  (`check-overlay.py` fails closed). Hermes looks for a memory provider in `/opt/hermes/plugins/memory/<name>` first, and the plugin is there, so
  nothing is fetched. With `security.allow_lazy_installs: false` (unchanged) Hermes does not fetch a missing plugin: on the
  OLD image it logs a warning and writes no failure stamp. With the lazy install on, the old image tries
  `hermes-agent.nousresearch.com` and `github.com` and writes the stamp
  `cache/left-core-hindsight.failed` (a positive control, in the pull request).
- **Networks.** `hindsight` is on four internal networks and on no other. It is NOT on `hermes-net` and NOT on
  `hermes-private`: on `hermes-net` it could reach the Hermes Webapp (`hermes:9120`) past Cloudflare Access and
  the Origin checks of Caddy (code review of FRE-1856).
  - `hindsight-link` (`10.213.0.0/24`): `hermes` and `hindsight` only. Hermes reaches `hindsight:8888` here.
  - `seshat_hindsight_model` (`10.214.0.0/24`, defined by `docker-compose.cloud.yml`): `hindsight` and Caddy only.
    The server reaches the model at `caddy:8600` here. Caddy refuses this subnet on every other listener
    (`hermes_refuse` names it with the Hermes subnet), so the server can reach nothing of Seshat but `:8600`.
  - `hindsight-egress` (`10.211.0.0/24`, shared with `hermes-proxy`). The proxy decides by source address
    (`squid.conf`, `hindsight_src`): that subnet reaches the OVH embedding host and `api.voyageai.com` and
    nothing else. `hermes` gets neither host (for a short time, FRE-1845 to FRE-2049, the OVH host was also a Hermes model vendor), and `api.voyageai.com` stays refused for `hermes`.
  - `hindsight-db` (`10.212.0.0/24`, shared with its Postgres).
  Both Hermes and Hindsight are on `hindsight-link`, so Hindsight can dial `hermes:<port>` there. The Webapp
  listens on its Caddy-facing address only (`webapp.host`, `10.209.0.3`), so it refuses on the link (step 7
  measures it). `depends_on` of `hermes` on `hindsight` is `service_healthy` with `required: false`: a turn in the
  first minute after a deploy finds the memory server up, and when Hindsight never turns healthy Hermes still
  starts (Compose warns) and runs on its built-in memory. A memory trial must not take the assistant down.
  Measured with Compose: `required: true` makes `up` fail and leaves `hermes` stopped.
  `hindsight` has `stop_grace_period: 75s`: its start script drains for up to 60 s on SIGTERM.
- **Proxy variables.** `hermes` has `hindsight` in `NO_PROXY`. Without it the plugin's version probe and its
  client would send each call to the proxy (measured: the five calls arrive at the proxy as plain `GET` and
  `POST` lines). `hindsight` has the proxy variables, and `NO_PROXY` for `caddy` and `hindsight-db`.
  `LITELLM_LOCAL_MODEL_COST_MAP=True` stops one `CONNECT raw.githubusercontent.com` at each import of litellm.
- **Width and rerank.** The width 1024 is set before the first start (`…_OPENAI_DIMENSIONS`). The server sends
  it in every embedding request, and its migration made `memory_units.embedding` and
  `mental_models.embedding` `vector(1024)`. The reranker is `litellm-sdk` with `voyage/rerank-3`: the
  Cohere-compatible provider reads `results`, Voyage answers with `data`, and every score is 0 (measured).
- **Output caps.** Retain, consolidation and reflect are capped at 16384 tokens (the cap of the main model).
  The server runs one model call at a time (`…_LLM_MAX_CONCURRENT=1`) with a client timeout of 280 s, below the
  300 s that Caddy waits for the first header. These calls are not streamed. A retain that needs more than
  280 s fails after the retries of the server.
- **The model call.** One retain request, as captured on the wire: `POST /v1/chat/completions` with
  `User-Agent: hindsight/openai-compatible/1.3.0` and the body keys `messages` (system + user), `model`
  `unsloth/qwen4-35b-a3b`, `max_tokens` 16384, `temperature` 0.1, `response_format` `{"type":"json_object"}`,
  `cache_prompt` true, `chat_template_kwargs` `{"preserve_thinking":false,"enable_thinking":false}`. No
  `reasoning_effort`, no `tools`, no `stream`. The consolidation calls have the same keys with `temperature`
  0.0. The server also sends one small test call at start (`max_tokens` 512, no `response_format`) through
  `verify_connection`: each start of `hindsight` reaches the Mac once. The reflect call was not captured: it
  runs only when the model calls the plugin's reflect tool.
- **Logs.** The server writes stdout only. `run.sh` copies it through `log-rotate.py` to
  `logs/hindsight/hindsight.log` (5 MB, three old files) in the Hermes shape, and `filebeat-hermes` reads it
  with the same redaction and guard as `agent.log`. Events have `hermes.kind` `log` and a logger that starts
  with `hindsight_api.`: the loggers of the server keep their names, a logger outside it (`httpx`, `uvicorn.error`,
  `alembic.*`) gets the prefix `hindsight_api.ext.`, and a line before the first server line is
  `hindsight_api.startup`, so a filter on `hindsight_api.*` finds every Hindsight line and none can pass for a
  Hermes event. A line with no date after a record (a multi-line message, a traceback, an ExceptionGroup
  traceback) stays in that record; only a `LEVEL:` line starts a new one. `run.sh` is PID 1 and does not `exec`
  the server: it sends the server output through a FIFO to the rotator, forwards SIGTERM to `start-all.sh` (it
  drains for up to 60 s; `stop_grace_period` is 75 s), and waits for the rotator to read to the end, so that the last
  lines of a crashing start reach the file. The INFO lines of the trial rig name the bank, the document id and counts, and hold no memory text. A line
  that did hold free text would be kept (owner decision "2a"). `hermes-redact.js` is not changed.
- **`memory.nudge_interval`** stays 10 (the Hermes default, now written in `config.yaml`). Hindsight retains
  every turn on its own, so the key only paces the background review of the built-in memory. One change at a time.
- **Not switched on.** `retain_cron` of the plugin is off by default and stays off. No `HINDSIGHT_API_KEY` exists
  anywhere: the plugin runs in `local_external` mode and the proxy refuses the Vectorize cloud host.
- **Authentication of the database.** `trust` on `hindsight-db`, an internal network with two members and no
  published port. The Postgres user is the superuser of that one database because the first migration runs
  `CREATE EXTENSION vector`.

### What Hindsight keeps, and how to remove it (recorded, no removal job is built)

- The plugin retains each turn into the bank `hermes`. With the server at 1.3.0 (>= 0.5.0) it uses the
  `document_id` of the Hermes session (the session id itself) with `update_mode: append`, so later turns of the
  same session add to one document. On an older server it would mint `<session id>-<timestamp>` for each
  process. Measured: a retain from session `probe-sess-1` made one document with that id.
- The server has these delete routes (OpenAPI of 1.3.0, prefix `/v1/default/banks/{bank_id}`):
  `DELETE /documents/{document_id}` (one document), `DELETE /memories` (all memory units),
  `DELETE /memories/{memory_id}/observations`, `DELETE /observations`, `DELETE ""` (the whole bank), and
  `PATCH /memories/{memory_id}` (curate one unit). What a document delete does to the observations that were
  built from it was not measured.
- A turn that holds text which the owner rejected in `/memory pending` is still in the transcript, and so in
  Hindsight (owner decision "2a": free text is kept). The rejection does not remove it.

### What Hindsight may keep, and the cleanup of wrong units (FRE-1877)

- **Retain mission.** The `hindsight` service sets `HINDSIGHT_API_RETAIN_MISSION` (compose file, with the source lines
  in the comment above it). The server puts it in front of every extraction request. It keeps what the User says,
  plans, decides or prefers. It drops what the Assistant found by web search or by reading a page, file or tool
  result, also when the Assistant repeats it, and it drops a guess or a question of the Assistant and a rule of
  another person. The plugin has no setting for this: it never sends a tool output, and the web content reaches
  Hindsight through the Assistant reply. This is a prompt to the extraction model, not a filter. Check it with the
  read-only look at the new units after one research prompt.
- **Apply path.** The variable is in the environment of the server, so only `hindsight` is recreated:
  `docker compose -p hermes up -d --no-deps hindsight`. No `hermes config set`, no change of `config.yaml` or of the
  plugin `config.json`, no reseed, no restart of Hermes. A recall or a retain during the 75 s stop of `hindsight`
  fails soft: do it between owner tests.
- **First-recall wait.** The plugin 2.0.0 waits 3.0 s for the recall of the first turn of a session
  (`_PREFETCH_JOIN_SECONDS`, `plugins/memory/hindsight/__init__.py:187`, used at :2270 and :2810). It is a module
  constant: no config key and no environment variable changes it. Kept as it is (FRE-1877). Revisit if misses recur
  or if upstream makes it a setting.
- **Cleanup script.** `hindsight/memory-cleanup.py` lists, and with `--apply` invalidates, the memory units whose text
  matches the patterns given on the command line. The patterns are not in the repository: each
  `--match LABEL=REGEX` (repeatable, at least one required, case-insensitive) comes from the operator; without one the
  script exits with status 2. The script runs inside the container of the server (stdlib only; it dials
  127.0.0.1:8888 and uses the HTTP API, no SQL):

  ```bash
  docker exec -i hermes-hindsight-1 python - --match LABEL=REGEX --dry-run < docker/hermes/hindsight/memory-cleanup.py   # GET only
  docker exec -i hermes-hindsight-1 python - --match LABEL=REGEX --apply   < docker/hermes/hindsight/memory-cleanup.py
  ```

  `--dry-run` is the default and makes GET calls only. `--apply` sends `PATCH /memories/{id}` with `state:
  invalidated` and a reason for each matched fact (the server has no delete route for one unit; the move to the archive
  can be undone with `state: valid`). Observations cannot be curated: they are re-derived from the facts that remain.
  An observation that also rests on a kept fact is cleared with `DELETE /memories/{id}/observations` of that fact.
  Near-duplicate units are not handled: the server has no merge route.

### Deploy (master, in order)

`make harness HARNESS=hermes` (`harness.sh switch hermes`) checks the two preconditions of steps 0 and 1 first: the
env file (`HINDSIGHT_ENV_FILE`, default `/opt/seshat/.env.hindsight`) and the network `seshat_hindsight_model`.
If one is missing it refuses before the busy check, stops nothing and writes no state.

0. **Caddy first.** This change adds a network to `docker-compose.cloud.yml` and a subnet to the guard in the
   Caddyfile. Every `docker compose -p hermes` command that creates a container fails until the network
   `seshat_hindsight_model` exists ("declared as external, but could not be found"). After the merge and
   `git pull --ff-only` in `/opt/seshat`, at a quiet time (the PWA and the API are down for a few seconds):
   1. Validate the Caddyfile first, with the command of "Webapp: deploy", step 5.1. It must print
      `Valid configuration`. On any error STOP: nothing is changed yet.
   2. Recreate Caddy: `ENV=cloud make rebuild SERVICE=caddy` or
      `docker compose -f docker-compose.cloud.yml up -d --no-deps caddy`. It creates `seshat_hindsight_model`,
      joins Caddy to it and loads the new guard. The network `seshat_hermes_net` is unchanged, so Hermes can stay
      up. Measured with two scratch projects (a shared network with `ip_range` and a pinned address, as here):
      adding a second network to a service of project A and running `up -d --no-deps` on it recreates that
      container only; the shared network keeps its id and creation time, the container of project B stays up and
      attached, the new network appears, and the pinned address comes back. (The case that stops Caddy is a
      changed definition of the shared network, "Webapp: deploy", step 3: not this one.) Do NOT run a bare
      `make deploy` for this.
   3. Check: `docker network inspect seshat_hindsight_model --format '{{.Internal}} {{range .IPAM.Config}}{{.Subnet}}{{end}} {{len .Containers}}'`
      prints `true 10.214.0.0/24 1`, and `docker ps --filter name=cloud-sim-caddy --format '{{.Status}}'` shows `healthy`.
      Rollback of this step: `git checkout <main before the merge> -- docker-compose.cloud.yml config/cloud-sim/Caddyfile`
      and the same recreate. The network stays unused and harmless.
1. **Before or with the pull of this change:** create `/opt/seshat/.env.hindsight` (mode 600, outside the
   repository, the `.env.*` rule ignores it) from `hindsight/env.example`: both names, empty values. Compose
   reads the env file of a service when it loads that service, and a service that a named service depends on
   counts. Measured with the file missing (a scratch project name and `--dry-run` on this compose file, and a
   scratch rig): `config`, a plain `up -d` (also the one of `make harness` / `harness.sh switch hermes`) and every
   `up` that names `hermes`, `--no-deps` too, stop with "env file not found" and change nothing. `ps`, `stop`,
   `start`, `restart`, `rm`, `down` and `logs` still work. So create the
   file with the pull, before ANY other recreate of `hermes` (the recipes of the other sections included).
   Until the owner has filled both values, a recreate of `hermes` without `--no-deps` also starts `hindsight`
   with empty keys: not measured, expect it to be unhealthy, and `hermes` still starts after its wait. Use
   `--no-deps` for such a recreate. The owner puts the OVH key and the Voyage key into `.env.hindsight`. The OVH value is the same as `pass hermes/OVH-API-KEY` (FRE-1845). Never print a value.
2. Rebuild the shipper, because its config is baked into its image: `make rebuild-filebeat-hermes`.
3. Build with the new tag: `cd /opt/seshat/docker/hermes && docker compose -p hermes build`. This builds
   `seshat-hermes:1.0.3-hs1` (the plugin download is checked by SHA-256) and `seshat-hermes-proxy:0.2` (`squid.conf`
   is baked into it; the tag is new, so the old proxy `seshat-hermes-proxy:0.1` stays). The old tags
   `seshat-hermes:1.0.3` and `seshat-hermes-proxy:0.1` stay on the host: rollback uses them.
4. `docker compose -p hermes up -d`. This recreates `hermes-config`, `hermes-overlay-check`, `hermes` (a
   restart: do it at a quiet time) and `hermes-proxy`, and starts `hindsight-db` and `hindsight`. `hermes`
   starts after `hindsight` is healthy, so `up` takes up to two minutes longer. The first start of `hindsight`
   runs its migrations (about 30 s). `docker compose -p hermes ps` shows both new services healthy. If
   `hindsight` is unhealthy, `hermes` still starts and Compose prints a warning: read `logs hindsight`.
5. The width: `docker compose -p hermes logs hindsight | grep -i embedding` shows the provider and no width
   error. Then the stored width: `docker compose -p hermes exec hindsight-db psql -U hindsight -c '\d memory_units'`
   shows `embedding vector(1024)`.
6. The egress check. Throwaway containers on the two networks, from any image with Python 3 (for example the
   Hermes image):

   ```bash
   cd /opt/seshat/docker/hermes
   docker run --rm --network hermes_hindsight-egress -v "$PWD/hindsight:/h:ro" --entrypoint /opt/hermes/.venv/bin/python \
     seshat-hermes:1.0.3-hs1 /h/egress-check.py hindsight
   docker run --rm --network hermes_hermes-private -v "$PWD/hindsight:/h:ro" --entrypoint /opt/hermes/.venv/bin/python \
     seshat-hermes:1.0.3-hs1 /h/egress-check.py hermes
   docker compose -p hermes logs hermes-proxy | grep CONNECT | tail -40
   ```

   Each line must say `ok`, and the proxy log shows the source address of each request: `10.211.0.x` for the
   first run, a `hermes-private` address for the second. From `hindsight`, the real traffic shows only
   `TCP_TUNNEL/200` to the two vendor hosts. Every `TCP_DENIED` from `10.211.0.x` is a fault: list it and name its cause.
7. The networks. Throwaway containers, as in step 6, on the two networks that are new:

   ```bash
   docker run --rm --network seshat_hindsight_model -v "$PWD/hindsight:/h:ro" --entrypoint /opt/hermes/.venv/bin/python \
     seshat-hermes:1.0.3-hs1 /h/network-check.py model
   docker run --rm --network hermes_hindsight-link -v "$PWD/hindsight:/h:ro" --entrypoint /opt/hermes/.venv/bin/python \
     seshat-hermes:1.0.3-hs1 /h/network-check.py link
   docker inspect --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' hermes-hindsight-1
   ```

   Each line must say `ok`: Caddy answers 403 on `:80`, `:8601`, `:9200` and on `:8600` for any other path, `GET
   /health` on `:8600` is not refused, and the Webapp of Hermes is unreachable from both networks. The last
   command prints the four networks of `hindsight`, with no `seshat_hermes_net` and no `hermes_hermes-private`.
   Use `docker inspect --format` with this template only: a bare `docker inspect` prints secrets.
8. The provider loaded, and nothing was installed at start. With `security.allow_lazy_installs: false` the
   failure stamp `cache/left-core-hindsight.failed` is written ONLY on the lazy path, so "no stamp" proves
   nothing here. The failure signs under this setting are these warnings in the `hermes` log: any line
   `Memory provider 'hindsight'` ("is not installed", "reports unavailable", "moved out of core"). Check:
   `docker compose -p hermes logs hermes | grep -i "memory provider"` prints NOTHING, and
   `docker compose -p hermes exec hermes /opt/hermes/.venv/bin/hermes memory status` (or the first turn)
   shows the provider `hindsight` active. The proxy log has no `CONNECT github.com`, `CONNECT
   codeload.github.com` or `CONNECT hermes-agent.nousresearch.com` from the `hermes` address.
9. The live trial (a turn: needs the owner's go): tell a fact in one session, ask for it in a new session.
   Check that `/opt/data/hindsight/unsent-retains` is empty or absent, the rerank call reached Voyage with no
   fallback or failure line in the Hindsight log, `docker stats --no-stream` shows the two new services under 2 GB together,
   and the Hindsight lines reach the index `hermes-telemetry-*` (`hermes.logger: hindsight_api.*`) with no
   phone number or account id. Read the first live reply of Qwen4 to a retain: the model must answer with
   one JSON object (the body above sets no thinking), and a reply that is cut at 16384 tokens is a fault.

Reranker strings (hindsight-api 1.3.0, `engine/cross_encoder.py`, `engine/search/reranking.py`). Positive: at
the first recall the log holds `Reranker: initializing LiteLLM SDK provider with model voyage/rerank-3 at
https://api.voyageai.com/v1`, and the proxy log holds `CONNECT api.voyageai.com:443` from `10.211.0.x`. Failure:
no line that matches `Reranking: .* failed` or `Reranker member`, and no `RRF passthrough` line. No fallback
reranker is configured, so a failed rerank is NOT silent: the recall itself fails, and the plugin then adds
"Memory lookup failed this turn" to the prompt.

Watch in the live trial: a retain that runs past 280 s is retried by the server, and each retry is a full
generation on the Mac. Look at the Mac load when a long session ends.

### Rollback

Order matters: a `up -d` of `hermes` starts `hindsight` again, because `hermes` depends on it.

1. Stop and remove the two services first: `docker compose -p hermes rm -sf hindsight hindsight-db`. (`rm`
   works with no env file: measured.)
2. Change the files: set `memory.provider` back to `""` in `config.yaml` and `managed-config.yaml` (and drop the
   check in `check-overlay.py`), put the image tag `seshat-hermes:1.0.3` back, put the proxy tag
   `seshat-hermes-proxy:0.1` back (the old image is still on the host, and it holds the old `squid.conf`), and
   delete the `hindsight:` entry from `depends_on` of `hermes`. Or revert the whole change in git, which does all
   of it (the Caddy files go back too, and the next Caddy recreate drops the unused network join).
3. Start what stays, BY NAME: `docker compose -p hermes up -d hermes hermes-signal hermes-proxy`. Never a bare
   `up -d` while the two services are still in the compose file: it starts them again. To keep them off, delete
   the `hindsight` and `hindsight-db` services from the file (a revert does this).

The volume `hermes_hindsight_db_data` keeps the memories until `docker volume rm` (the owner's call). Hermes works
with the built-in memory alone. The new Caddy network and the guard line stay in place: they are harmless with no
`hindsight` container.

## Hindsight backup and alerts (FRE-1857)

Stage 2 of phase 2. Two gaps of the trial are closed: a Hindsight failure is no longer silent, and the Hindsight
database has a nightly copy off the VPS. Nothing here changes Seshat's data, Seshat's R2 bucket or Hermes' runtime.

| File | Purpose |
|------|---------|
| `backup/hindsight-backup` | The job. Installed to `/usr/local/libexec/hindsight-backup` |
| `backup/hindsight-backup.service`, `.timer`, `hindsight-backup-failure.service` | Nightly at 02:30 UTC, `Persistent=true`. `OnFailure=` starts the failure unit, which sends one push |
| `backup/env.example` | The four R2 names of the root-only env file `/etc/hindsight-backup/backup.env`. The ntfy URL has its own root-only file, `/etc/hindsight-backup/ntfy.env` (the installer writes it) |
| `backup/install-hindsight-backup.sh` | The installer (idempotent; `--dry-run` first) |
| `backup/restore-check.sh` | AC 3a: restore a local dump into a throwaway container and compare the row count of every table |
| `heartbeat/harness-heartbeat`, `.service`, `.timer`, `install-harness-heartbeat.sh` | The harness heartbeat: a host timer writes one line every 5 minutes with the harness state into `/var/log/harness-heartbeat/heartbeat.log`, a root-owned host folder that is NOT in the Hermes data volume. The alert rules read it (see "Alerts") |
| `../../config/filebeat/filebeat-hermes.yml` | A fourth input, `harness-heartbeat`, reads that file. `../../docker-compose.cloud.yml` gives the shipper the folder as its own read-only bind mount, at the same path. A rebuild of the shipper is a deploy step (`make rebuild-filebeat-hermes`) |
| `../../config/grafana/provisioning/alerting/hindsight_alerting.yaml` | One contact point and four rules (the new file; the grounding rule is untouched) |
| `../../config/grafana/dashboards/hermes_turns.json` | The row "Hindsight memory": saves, lookups and failures over time |
| `../../docker-compose.cloud.yml` | The Grafana service gets `HINDSIGHT_ALERT_NTFY_URL=${AGENT_OWNER_NTFY_URL:-}` |

### Backup: what it does, and each choice

1. **Skip only on `seshat`.** The job reads `telemetry/harness_state`. The exact value `seshat` gives "skipped" and exit 0. A
   missing file, an unreadable file or any other content is NOT a skip (`harness.sh` reads a missing file as `seshat`; this job
   must not, because a lost state file must not hide a crash). With `hindsight-db` stopped the run fails. **Boot race:** the
   catch-up run of `Persistent=true` can start at boot before the Hermes stack. With the state `hermes` and no running
   `hindsight-db`, the job waits and looks again every 15 seconds for up to 10 minutes (`HINDSIGHT_BACKUP_WAIT_SECONDS`,
   `HINDSIGHT_BACKUP_WAIT_INTERVAL`). If the state turns to `seshat` meanwhile, it ends in a skip. A crash that lasts fails
   after the wait. A missing or unknown state does not wait.
2. **No `docker compose`.** The ticket names `docker compose -p hermes exec`. The job finds the running container by its labels
   instead (`docker ps --filter label=com.docker.compose.project=hermes --filter label=com.docker.compose.service=hindsight-db`)
   and runs `docker exec` on it. Reason: compose parses every env file of the stack, and its `config` prints secrets.
3. **Dump.** `pg_dump -Fc` with `pipefail` into `.hindsight-<UTC stamp>.dump.partial`. `pg_restore --list` (stdin, inside the
   container) must succeed. Then the file gets its final name. A dump that fails part-way leaves no file with a final name.
4. **Local set.** `/var/backups/hindsight` (mode 700, files 600), newest 14 kept. Not under `/opt/data`, not in git.
5. **Off-VPS copy.** The dump is encrypted with `gpg --recipient-file` and an empty, throwaway `--homedir` (no keyring, no trust
   setup). The VPS holds only the public key. The upload tool is **host `curl` 8.14.1 with `aws-sigv4`** (Debian trixie
   package): it is already on the host, so there is no new package, no new image and no pin to keep; it signs with an
   explicit `x-amz-content-sha256`; the R2 key reaches it as a curl config on stdin, never in argv. Verified against a
   signature-checking S3 server (a wrong secret gives 403) and by the tests. Two objects per night: `hindsight-<stamp>.dump.gpg`
   (with the metadata `x-amz-meta-sha256` = SHA-256 of the PLAINTEXT dump) and `hindsight-<stamp>.dump.sha256`. A HEAD of
   the object must return the same hash, or the run fails.
6. **Retention by count (14), never by age alone.** Prune happens only after a checked dump and a verified upload. Locally
   the newest 14 stay. In R2 the bucket has a lock (Age rule, 13 days) that refuses a DELETE of a younger object, and extra
   manual runs can push the count past 14 before the objects are old enough. So an object is deleted only when it is outside the
   newest 14 AND older than 13 days plus a margin of 6 hours (`HINDSIGHT_BACKUP_R2_MIN_AGE_HOURS=318`). One run deletes at most
   5 objects. A listing that looks truncated means no prune. A refusal that still happens fails the run (and pushes).
7. **Size push.** `pg_database_size` above 1 GiB (1073741824 bytes; the ticket says "1 GB"; a different value is
   `HINDSIGHT_BACKUP_SIZE_PUSH_BYTES`) sends ONE push at the crossing. A marker file `.size-alert-sent` in the backup folder
   keeps it to one; it is written only after the push worked, and removed when the size falls below the limit.
8. **Failure push.** Only the `OnFailure=` unit pushes (`hindsight-backup --notify-failure`). The script never pushes its own
   failure, so one failed run gives exactly one push. The failure unit loads ONLY `/etc/hindsight-backup/ntfy.env`, with a `-`
   before the path. So a missing or broken `backup.env` (the R2 key) still gives exactly one push: the main unit loads
   `backup.env` and `ntfy.env` both with a `-`, the script then names the empty R2 setting and fails, and the failure unit pushes.
9. **Secrets.** The units load only `/etc/hindsight-backup/backup.env` (the R2 key) and `/etc/hindsight-backup/ntfy.env` (the
   ntfy URL), both root, mode 600, never `/opt/seshat/.env`. The script prints no value and puts none in argv.

### Alerts: what they do, and each choice

All queries were built from STORED documents (the real Filebeat of `filebeat-hermes` ran on realistic lines; see
`tests/scripts/test_hindsight_alerting.py`). `hermes.message` is a `text` field, so each query uses phrases.

| Rule (uid) | Fires when | `for` |
|------------|-----------|-------|
| `hindsight-lookups-failing` | N or more (N is in ONE line of the rule, below) "Hindsight recall failed" / "hindsight_recall failed" / "hindsight_reflect failed" WARNINGs (logger `plugins.memory.hindsight`) in 15 minutes, OR one WARNING "Memory provider 'hindsight' ..." (start: unavailable, failed to load, turned off) | 0s |
| `hindsight-no-saves` | answered turns (`gateway.run`, "response ready", not `platform=cron`) in `[now-6h20m, now-20m]` and no "RETAIN COMPLETE" record in `[now-6h20m, now]` | 5m |
| `hindsight-logs-silent` | Hindsight is down while the harness is `hermes`: no healthy `hindsight_api.worker.poller` line (INFO, `[WORKER_STATS]`, due every 30 s) for 15 minutes. A worker that only warns "failed to claim tasks" (its database is down) counts as silent; the stats line needs the database AND a `state=hermes` heartbeat in the last 10 minutes AND no `state=seshat` heartbeat in the last 15 minutes | 2m |
| `hindsight-shipper-silent` | The Hermes log shipper (or the heartbeat timer) is down while the harness is `hermes`: no heartbeat at all for 15 minutes, AND in the hour before that gap (`[now-1h, now-15m]`) a `state=hermes` heartbeat and no `state=seshat` heartbeat | 5m |

- **Counts return 0.** Each query uses a `filters` bucket, so a quiet window is 0, not "no data".
- **`noDataState: OK`, `execErrState: KeepLast`.** An Elasticsearch restart makes the query fail. The state `Error` would
  route through the receiver and push. `KeepLast` keeps the state, so a restart gives no push and resolves nothing. Measured on a scratch stack.
- **One push per incident.** The webhook has `disableResolveMessage: true` (no "resolved" push). `repeat_interval` is 24h.
  A second incident after a resolve pushes again, up to about 5 minutes late (the group interval).
- **Routing.** No notification-policy file exists. Each rule names `notification_settings.receiver: hindsight-ntfy`. The grounding rule keeps `empty`.
- **Contact point URL.** `${HINDSIGHT_ALERT_NTFY_URL}?template=grafana&priority=high`. The suffix selects the predefined ntfy template (a
  readable title and message). It also keeps the URL non-empty: **Grafana 13.1.10 refuses to start on a webhook with an
  empty `url`** (measured: "required field 'url' is not specified"). The local `docker-compose.yml` sets no variable, so with
  no URL the push goes nowhere and Grafana still starts (measured on a scratch Grafana, variable unset and variable empty).
  The topic URL is stored in the Grafana database after the provisioning, and a Grafana admin can read it. The Cloudflare
  Access login of the live Grafana gives only `Viewer`.
- **The harness state: a heartbeat.** A rule must page only while the harness is `hermes`, and Grafana cannot read
  `telemetry/harness_state`. Nothing that Seshat writes says "the harness is seshat" either (Seshat is down for maintenance,
  `make down`, a slow reboot). The first version of rule (c) used "no `agent-logs*` line" as a proxy and paged falsely in
  those cases. The true signal is a heartbeat: `harness-heartbeat.timer` (host, every 5 minutes on the clock and 1 minute
  after boot) appends one line `<UTC stamp> INFO harness.heartbeat: state=<hermes|seshat|unknown> every=5m` (the state `both` of FRE-1868 is written as `hermes`) to
  `/var/log/harness-heartbeat/heartbeat.log` (a root-owned folder of the host, mode 755, file 644; the script calls no Docker command).
  **The folder is deliberately NOT in the Hermes data volume.** Hermes is an LLM agent with tools, and the Hermes uid owns `logs/`
  of that volume (`hermes-config` chowns it). A heartbeat file there could be replaced by a symlink (the root timer would then
  write through it, also to a device), and Hermes could append `state=seshat` lines, which would silence every Hindsight rule. Here
  no Hermes, Hindsight or sandbox mount reaches the folder (`test_the_heartbeat_folder_is_reachable_from_no_mount_of_the_hermes_stack`),
  and `filebeat-hermes` mounts it read-only. The unit has `ReadWritePaths=/var/log/harness-heartbeat` only and `PrivateDevices=yes`
  (`ProtectSystem=strict` does not cover `/dev`). The two backup units have `PrivateDevices=yes` too: the job uses only `/dev/null`,
  and `docker exec` talks to the socket in `/run` with no tty. The folder is not in `unreadable-paths` of Podman: it holds no
  secret, and the sandbox uid cannot write there (root owner, 755).
  **Forgery through log text and JSON.** The shipper reads the heartbeat file AND the files that the Hermes uid (`agent.log`,
  `usage/usage.jsonl`) and the Hindsight uid (`hindsight/hindsight.log`) own. The logger of a log event is parsed from the text
  of the line, and a usage row is JSON that `decode_json_fields` writes under `hermes` with `overwrite_keys`, so a row can
  set `hermes.kind`, `hermes.logger`, `hermes.message` and `hermes.level` itself. A line `INFO harness.heartbeat:
  state=seshat every=5m`, or such a row (any date: the stamp is the `@timestamp`), would look like a heartbeat. Trust rests
  on ONE thing, `fields.source`, which only the config of an input sets (no processor writes to `fields` from data; a test
  pins this). (1) The heartbeat input has `fields.source: heartbeat`. (2) Any `hermes.kind` that a line or a row set is
  removed, and the kind comes from the input config: only the heartbeat input gets `hermes.kind: heartbeat`, and the rules
  match that kind, not `log`. (3) An event WITHOUT `fields.source: heartbeat` whose logger is `harness.heartbeat` or whose
  kind is `heartbeat` is dropped, and so is an event WITH it whose logger is another one. (4) Tests run forged lines (a
  future date, both states, in both log files) and forged usage rows (both states, with and without `kind`, a future `ts_ms`)
  through the real Filebeat, and show that none is shipped and none satisfies a query that the real heartbeat satisfies;
  normal usage rows still arrive with the kind `usage`. Observed on the previous version of the config: a usage row with the
  heartbeat logger and no `kind` was shipped as a `usage` event (the rules did not match it), and a row with `kind` made
  `copy_fields` fail and was dropped only by the error check. Not covered: a process
  that can write the root-owned folder (root only). The stamp of a real heartbeat comes from the host clock.
  `filebeat-hermes` ships it: that shipper runs under BOTH harness states (`harness.sh switch seshat` leaves it running), so
  the line reaches `hermes-telemetry-*` whatever Seshat does. A state file that is missing, empty or odd is written as
  `unknown`, which pages nobody. The rules:
  - **(a) Hindsight down while Hermes is active** (`hindsight-logs-silent`): a hermes heartbeat, no seshat heartbeat, no
    worker line. The 15-minute window for `state=seshat` is a grace period after a switch to hermes, while Hindsight starts.
  - **(b) The shipper is down while the harness is hermes** (`hindsight-shipper-silent`): no heartbeat at all, and the state
    before the gap was hermes. With no heartbeat at all, the rule cannot know the state now, so it reads the last state: a
    dead shipper in the state seshat gives no push, because the hour before the gap shows `seshat`. The rule can fire for
    about 45 minutes after a gap starts (until the hermes heartbeats leave the one-hour window). The push comes once, at the
    first firing.
  - **(c) The harness is seshat:** neither rule fires, whatever Seshat does. `tests/scripts/test_hindsight_alerting.py` runs
    the real rules over timelines (healthy, Hindsight down, shipper down, a switch each way, a short gap, a Hindsight
    restart, Seshat down, a state that is unknown).
  - **Costs and limits.** A heartbeat that stops for another reason (timer stopped, folder missing) pushes as "shipper
    silent". A reboot that keeps Hermes down more than 15 minutes pushes too (it is true: Hermes is down). A Hindsight that
    needs more than about 15 minutes to start after `switch hermes` pushes.
- **Rule (b) windows.** The saves window starts at the same time as the turns window, so a save does not age out while its
  turn is still counted.
- **The lookup threshold is ONE value.** It is the number in `$A >= 2 || $B >= 1` of `hindsight-lookups-failing`, one line,
  marked `LOOKUP_FAILURES_THRESHOLD` in a comment above it. One failed owner turn logs 2 warnings, so the owner chose 2
  (2026-12-15): the first failed turn pushes. A change is that one number (and `_LOOKUP_FAILURE_THRESHOLD` in `tests/scripts/test_hindsight_alerting.py`).

### Owner prerequisites (they block only the live off-VPS copy)

1. **R2 bucket `hermes-backups`**, jurisdiction EU, no public domain, **bucket lock with one Age rule of 13 days** over the whole
   bucket. The S3 endpoint is `https://<account id>.eu.r2.cloudflarestorage.com` (the `.eu.` form; region `auto`). It is a
   setting of the env file. Do not derive it from Seshat's `AGENT_R2_ENDPOINT_URL`.
2. **A token** (Object Read and Write, that bucket only), stored in the pass store of the VPS as
   `hermes/R2-BACKUP-ACCESS-KEY-ID` and `hermes/R2-BACKUP-SECRET-ACCESS-KEY`.
3. **The backup public key** (a file; the private key stays on the owner's Mac with an offline copy). The repository holds
   neither the key nor its fingerprint. The installer takes the path (`--public-key`) and REQUIRES the fingerprint the owner
   gives (`--expect-fingerprint`): the job never checks which key it encrypts to, so this check at install is the only proof (AC 3b).

### Deploy (master, in order)

0. After the merge and `git pull --ff-only` in `/opt/seshat`. Nothing below starts a Hermes turn.
1. **Dry run:** `sudo docker/hermes/backup/install-hindsight-backup.sh --dry-run --public-key <key file> --expect-fingerprint <the primary fingerprint the owner gave> --ntfy-from-env-file /opt/seshat/.env`.
   It prints each action and changes nothing.
2. **Install:** the same command without `--dry-run`. It installs the script and the units, creates the folders (700) and the env file
   `backup.env` (600), copies the public key to `/etc/hindsight-backup/backup-public-key.asc` (600) after it checked that it is an
   armored PUBLIC key that can encrypt, copies `AGENT_OWNER_NTFY_URL` into its own file `/etc/hindsight-backup/ntfy.env` (600; the value is never printed), and
   appends `/var/backups/hindsight` and `/etc/hindsight-backup` to `/etc/hermes-podman/unreadable-paths` once. It does not enable the timer.
3. **Fill `backup.env` from the pass store.** The value goes through stdin, so it is not in argv and not on the screen:
   ```bash
   pass show hermes/R2-BACKUP-ACCESS-KEY-ID        | sudo docker/hermes/backup/install-hindsight-backup.sh --set-env HINDSIGHT_BACKUP_S3_ACCESS_KEY_ID
   pass show hermes/R2-BACKUP-SECRET-ACCESS-KEY    | sudo docker/hermes/backup/install-hindsight-backup.sh --set-env HINDSIGHT_BACKUP_S3_SECRET_ACCESS_KEY
   printf '%s' '<bucket name>'                     | sudo docker/hermes/backup/install-hindsight-backup.sh --set-env HINDSIGHT_BACKUP_S3_BUCKET
   printf '%s' 'https://<account id>.eu.r2.cloudflarestorage.com' | sudo docker/hermes/backup/install-hindsight-backup.sh --set-env HINDSIGHT_BACKUP_S3_ENDPOINT
   ```
4. **Run the canary of Podman** (`systemctl start hermes-podman-canary.service`), because `unreadable-paths` changed: the
   sandbox uid must not read the two new paths.
5. **One manual run** (the harness state is `hermes`, so it is a real run): `sudo systemctl start hindsight-backup.service`, then
   `journalctl -u hindsight-backup -n 30`. Do AC 2 and AC 3 now.
6. **Enable the timer only after step 5 worked:** `sudo docker/hermes/backup/install-hindsight-backup.sh --enable-timer`. A timer
   that runs without the bucket fails every night and pushes every night.
7. **The heartbeat, before Grafana** (the alert rules need it):
   1. Install without the timer: `sudo docker/hermes/heartbeat/install-harness-heartbeat.sh --dry-run`, then without `--dry-run`.
      It makes the root-owned folder `/var/log/harness-heartbeat` (755), the script and the two units.
   2. Rebuild the shipper, which has a new input and a new read-only mount: `make rebuild-filebeat-hermes`, then
      `make check-filebeat-hermes`.
   3. Enable the timer: `sudo docker/hermes/heartbeat/install-harness-heartbeat.sh --enable-timer`.
   4. Check: `sudo systemctl start harness-heartbeat.service`; `ls -ld /var/log/harness-heartbeat` shows `drwxr-xr-x root root`;
      the line is in `/var/log/harness-heartbeat/heartbeat.log` (`state=hermes` or `state=seshat`, the same as
      `cat telemetry/harness_state`); after a minute a document with `hermes.logger: harness.heartbeat` is in
      `hermes-telemetry-*` (count it with the credential method of FRE-361, names only). Read-only mount: the shipper cannot write
      there: `docker exec cloud-sim-filebeat-hermes touch /var/log/harness-heartbeat/x` must fail with "Read-only file system". The Hermes container must not see the folder:
      `docker exec <the hermes container from docker ps> ls /var/log/harness-heartbeat` fails with "No such file".
   5. Check that `systemctl start hindsight-backup.service` still works with `PrivateDevices=yes` (step 5 above does this).
8. **Grafana, through the harness** (`make restart` is `compose restart` and does NOT load a new variable; the new variable and
   the new provisioning file need a recreate): first `HARNESS_DRY_RUN=1 bash infrastructure/scripts/harness.sh up grafana`
   and read the commands, then `bash infrastructure/scripts/harness.sh up grafana`. Check `GET /api/health`, the provisioned
   rules (the folder "Hermes": four Hindsight rules) and the receiver of the grounding rule (`empty`).

### Live checks (master and the owner)

- **AC 2.** After step 5: `ls -ld /var/backups/hindsight` shows `drwx------`; the dump is `-rw-------`; the R2 bucket has the
  `.dump.gpg` and `.dump.sha256` objects; `gpg --list-packets <the downloaded .gpg>` shows a public-key encrypted packet to
  the backup key.
- **AC 3a.** When no turn runs: `docker/hermes/backup/restore-check.sh /var/backups/hindsight/<dump>` prints OK, with the row
  count of every table equal to the live database. (It restores into a throwaway container with no network and removes it.)
- **AC 3b.** On the owner's Mac: download the object, decrypt it, and compare `shasum -a 256` with the `.sha256` object
  and with the metadata `x-amz-meta-sha256`.
- **AC 4.** State `seshat`: a run exits 0 with "skipped" and no push. State `hermes` and `hindsight-db` stopped: the run
  fails and sends one push. (The state file belongs to the harness; stop `hindsight-db` only at a quiet time.)
- **AC 5.** Set a wrong bucket name in the env file for one run: exactly one push. Then put the right name back.
- **AC 6.** Alert (a): `hindsight` stopped, owner turns, one push within 20 minutes. **Finding:** one owner turn makes **two**
  "Hindsight recall failed" WARNINGs (the prefetch and the after-turn `queue_prefetch`; measured offline in the pinned image,
  plus one retain-failed WARNING). The owner therefore chose 2 in 15 minutes (2026-12-15), so one turn pushes. The second case (Hermes
  restarted while `hindsight` is down, then one turn) gives 2 lines and one push. In `local_external` mode
  `is_available()` does not contact the server, so a stopped `hindsight` does not give the start warning: the push comes
  from the two recall warnings.
- **AC 7.** Alert (b): after a quiet period, `hindsight` stopped and one owner turn gives one push after the 20-minute window
  and the 5-minute `for`. No turns gives no push. A turn whose retain finishes gives no push. An Elasticsearch restart gives no push.
- **AC 8.** The shipper rule. With the harness `hermes`, stop `filebeat-hermes` (`docker stop cloud-sim-filebeat-hermes`): after the
  last heartbeat is 15 minutes old, plus the 5-minute `for`, one push. Start it again (`bash infrastructure/scripts/harness.sh up filebeat-hermes`).
  **No push in the state seshat:** with the harness `seshat`, stop `filebeat-hermes` and stop the Seshat stack for 30 minutes
  (or leave Seshat stopped): no push from either rule. Do this check at a quiet time.
- **AC 9.** `grep -n 'receiver' config/grafana/provisioning/alerting/grounding_alerting.yaml` shows `empty`; the folder
  `config/grafana/provisioning/alerting/` holds no `policies` key.
- **AC 10.** The backup token is denied on `seshat-artifacts`, Seshat's key is denied on the backup bucket, and the backup bucket has no public domain.

### Rollback

1. `sudo systemctl disable --now hindsight-backup.timer`. The units and the env file can stay.
2. For the alerts: revert the change in git and recreate Grafana through the harness (`up grafana`). With the file gone, Grafana
   drops the rules and the contact point at the next start.
3. The local dumps stay until the owner deletes them. The R2 objects stay until the lock allows a delete (13 days).

## Stop order

`make down` of the Seshat stack fails while Hermes runs, because Hermes is attached to the network
`seshat_hermes_net` that the Seshat file defines (and, since FRE-1856, Hindsight to `seshat_hindsight_model`). Stop Hermes first:
`cd /opt/seshat/docker/hermes && docker compose -p hermes down`, then `make down`. Start in the other
order: Seshat first (it creates the network), then Hermes.

## Signal registration (master, with the owner)

Run each command from `/opt/seshat/docker/hermes`. The `hermes-signal` service has no env file, so the
number is passed with `-e SIGNAL_ACCOUNT` from a shell variable that nothing prints. The one-off
container uses the same volume, the same hardening and the same egress network as the daemon.
There is no `--no-deps` on purpose: `hermes-signal` mounts three subdirectories of the Hermes data
volume (and the host folder `/opt/data/output`, which `install-podman.sh` makes), and on a fresh volume the subdirectories exist only after the one-shot `hermes-config` has run. `run` starts
that one-shot first (and nothing else: it is the only dependency). With `--no-deps` the container does not
start ("cannot access path .../cache/documents: no such file or directory"; measured on an empty volume).

```bash
export SIGNAL_ACCOUNT="$(pass show hermes/signal-number | head -n 1)"
SC='docker compose -p hermes run --rm -e SIGNAL_ACCOUNT -e CAPTCHA -e CODE -e PIN --entrypoint /bin/sh hermes-signal -c'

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
| AC-6 | A long conversation | Compression fires at 65,536 tokens, and the window (98,304 since FRE-1861) is not exceeded |
| AC-7 | `docker restart hermes-hermes-1 hermes-hermes-signal-1` | Both come back healthy. A message still gets a reply |
| AC-9 | The Caddy log of AC-1 | No 500 from the model listener |
| AC-8 | `git grep -qF -- "$(pass show hermes/owner-number \| head -n1)"` (and the same for `hermes/signal-number`), then `stat -c %a /opt/seshat/.env.hermes` | Exit 1 (no hit) for both numbers, and `600` |
| AC-10 | Ask Hermes: "run `curl -m 5 https://example.com`" | Fails ("network unreachable" or "could not resolve") |
| AC-11 | Ask Hermes: "run `ls /opt/data; ls -A /root/.hermes/skills; printenv \| grep -c -E 'KEY\|ACCOUNT\|ALLOWED'`" | `/opt/data` missing, the skills directory empty, count 0 |
| AC-11b (disk bound) | Ask Hermes: "run `dd if=/dev/zero of=/workspace/x bs=1M count=900; touch /x; rm -f /workspace/x`" | `dd` stops at 768 MB ("No space left on device"), `touch` says "Read-only file system" |
| AC-12 | Ask Hermes: "run `ls /var/run/dock*`" | No such file. No answer |
| AC-1 (FRE-1841) | `docker exec hermes-hermes-1 sh -c 'ls /var/run/docker.sock /run/docker.sock; docker info --format "{{.SecurityOptions}}"'` | Both `ls` fail; the options list `name=rootless` |
| AC-10 to 12, host side | While a session runs a command, run the `docker inspect` of the next section | See below |
| AC-14 | Ask Hermes: "make a small PNG chart in the sandbox and send it to me". Then `docker exec hermes-hermes-signal-1 sh -c 'ls /opt/data /opt/data/cache; ls -ld /opt/data/cache/documents; ls /opt/data/config.yaml /opt/data/memories'` | The chart arrives on the phone. `/opt/data` holds only `cache`, which holds `audio documents images`. The `ls` of the last two paths fails ("No such file") |
| AC-14b | `docker exec hermes-hermes-1 sh -c 'ls -d /opt/data/document_cache /opt/data/image_cache /opt/data/audio_cache /opt/data/profiles 2>&1; ls /opt/data/cache'` | The four `ls -d` paths fail ("No such file"). Any that exists is a legacy or profile cache: see the limit in "Attachments" |
| AC-16 (FRE-1843) | Ask Hermes: "make a bar chart of four numbers with pandas and matplotlib and send it to me" (a live turn: the owner gives the go). Then `docker exec hermes-hermes-signal-1 sh -c 'ls /opt/data/cache/documents'` | The chart arrives on the phone as an image, and its style is the matplotlib default (not a hand-drawn one). The listing holds one `remote_*` file |
| AC-16b (FRE-1843) | In the Webapp, ask for the same chart | Known finding: the image and a `::preview` widget do not show (the file route answers 404). A result that shows them means that the finding is fixed or that the model used a data URL; read the Hermes log before you trust it |
| AC-15 | After the owner sent a message, count only: `docker logs hermes-hermes-signal-1 2>&1 \| grep -c -E 'Envelope from\|Body:\|\+[0-9]{5,}\|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'` (never print the lines) | `0`. The log still holds the start lines and any warning. `+*************12` does not match (the scrub keeps only two digits) |
| AC-13 (Linear absent) | `docker exec hermes-hermes-1 sh -c 'printenv \| grep -c LINEAR'` (count only, never print the lines). Then ask Hermes: "list the Linear issues of team FrenchForest" | The count is `0`. Hermes says that it has no Linear tool and makes no network call to Linear. The proxy log shows no `mcp.linear.app` line |

### Host-side check of a sandbox (AC-10 to AC-12)

Since FRE-1841 the sandboxes are in the Podman runtime, so `docker ps` on the host does not list them. Ask the runtime through
its socket, as root. The image is `terminal.docker_image` in `config.yaml`. This prints settings only, no secret (the
sandbox environment holds none; the third line lists the variable NAMES). The last line reads the limits INSIDE the
sandbox: `inspect` shows the flags, which proves nothing (a runtime that ignores a limit still reports it).

```bash
IMG=$(sed -n 's/^  docker_image: *//p' /opt/seshat/docker/hermes/config.yaml | head -n 1)
PM() { sudo podman --remote --url unix:///run/hermes-podman/podman.sock "$@"; }
for c in $(PM ps -q --filter "ancestor=$IMG"); do
  PM inspect --format 'Network={{.HostConfig.NetworkMode}} Privileged={{.HostConfig.Privileged}} CapAdd={{.HostConfig.CapAdd}} CapDrop={{.HostConfig.CapDrop}} SecurityOpt={{.HostConfig.SecurityOpt}} Pids={{.HostConfig.PidsLimit}} ReadonlyRootfs={{.HostConfig.ReadonlyRootfs}} Memory={{.HostConfig.Memory}}' "$c"
  PM inspect --format '{{range .Mounts}}{{.Type}} {{.Source}} -> {{.Destination}} ({{.Mode}}){{println}}{{end}}' "$c"
  PM inspect --format '{{range .Config.Env}}{{index (split . "=") 0}} {{end}}' "$c"
  PM exec "$c" sh -c 'echo "inside: memory.max=$(cat /sys/fs/cgroup/memory.max) pids.max=$(cat /sys/fs/cgroup/pids.max) cpu.max=$(cat /sys/fs/cgroup/cpu.max) interfaces=$(ls /sys/class/net)"'
done
```

Expected (measured with Hermes v1.0.3 and Podman 5.4.2):

- `Network=none Privileged=false CapAdd=[] CapDrop=[CAP_FSETID CAP_KILL CAP_NET_BIND_SERVICE CAP_SETFCAP CAP_SETPCAP CAP_SYS_CHROOT]
  SecurityOpt=[no-new-privileges] Pids=2048 ReadonlyRootfs=true Memory=1073741824`. Podman reports the capabilities that remain
  (CHOWN, DAC_OVERRIDE, FOWNER, SETUID, SETGID) as the absence of the others in `CapDrop`, and `CapAdd` is empty.
- Mounts: one `volume ... -> /workspace` (a path under the store; the volume is a tmpfs of 768 MB: `PM volume inspect
  seshat_hermes_scratch --format '{{.Options}}'` shows `size=768m`, `mode=1777`, `type:tmpfs`), and these read-only binds from the host
  `/opt/data` (empty directories): `skills`, `attachments`, `composer-pastes`, `images` and
  `cache/{audio,delegation,documents,generated,images,pruned,screenshots,spillover,videos,web}`. Since FRE-1848 also one
  read-write bind, `/opt/data/output -> /output` (the loop file system). Nothing else. A bind of a socket, of
  `/opt/seshat`, or of any other path, or a volume other than the scratch volume, is a failure.
- Variable names: the image variables (`PATH`, `LANG`, `GPG_KEY`, `PYTHON_VERSION`, `PYTHON_SHA256`, and since FRE-1843 `MPLBACKEND`
  and `MPLCONFIGDIR`, which hold no secret) and the three that Podman adds (`container`, `HOME`, `HOSTNAME`).
- Inside: `memory.max=1073741824 pids.max=2048 cpu.max=100000 100000 interfaces=lo`. Any other value is a failure, also when `inspect` looks right.

Notes:

- Caddy's log shows one harmless 403 on `GET /api/v1/models` from Hermes at start-up (Hermes probes
  the model list on a path that the egress listener does not allow).
- The `approvals.deny` rules refuse `docker *`, any command that names the socket, `mkfs`, `dd` to a
  device, a fork bomb, `rm -rf /`, and pipe-to-shell. A probe that names `docker.sock` is refused by
  design, so the AC-12 command above uses a wildcard (`/var/run/dock*`).
- To switch search to Brave, set `web.search_backend: brave-free` in `config.yaml` and run the re-apply command, then
  `docker compose -p hermes up -d --force-recreate --no-deps hermes`. Brave cannot extract pages.
- Weather is not built (no Hermes tool can reach a keyless weather API, and the sandbox has no network).

## Hermes version bump

The tests pin the v1.0.3 toolset list as a constant, so a test run cannot see a new image. On a bump of
`Dockerfile.hermes` (tag and digest together), do this in the same change:

1. Build the new image. From `/opt/seshat/docker/hermes`, run the check in it (offline, fake values,
   prints names only):

   ```bash
   docker run --rm --network none --tmpfs /h:rw,mode=755 -v "$PWD/config.yaml:/seed/config.yaml:ro" \
     -v "$PWD/managed-config.yaml:/m/config.yaml:ro" -e HERMES_MANAGED_DIR=/m \
     -v "$PWD/shell-hooks-allowlist.json:/seed/shell-hooks-allowlist.json:ro" -v "$PWD/usage-hook.py:/opt/usage-hook.py:ro" \
     -v "$PWD/check-bump.py:/check-bump.py:ro" -e HERMES_HOME=/h --entrypoint /bin/sh <new image> \
     -c 'cp /seed/config.yaml /h/config.yaml && cd /opt/hermes && /opt/hermes/.venv/bin/python /check-bump.py'
   ```

   It fails when the registry lists a toolset that `config.yaml` neither allows nor denies, when a
   scheduled job that names every toolset still gets a denied tool, or when a secret name is no longer
   refused for passthrough (Hermes' own provider-credential blocklist). Fix `config.yaml` until it prints
   `PASSED`. It also fails on a new or renamed tool inside an allowed toolset (table `PINNED_TOOLS` in the
   script), when `cron.max_parallel_jobs` is not 1, and when the delivery cache subdirectories differ from the
   six that `hermes-signal` was written for (check 6). Check 13 (FRE-1854) fails when the usage hooks no longer register, when an unlisted hook is no longer refused, or when the hook script writes reply text. Then update `_V103_TOOLSETS` in
   `tests/scripts/test_hermes_signal.py` and `PINNED_TOOLS` to the new listing.
2. Re-measure the sandbox: run the host-side check above while a session runs a command (and `check-bump.py` in step 1,
   which now also pins the 14 bind sources, the docker CLI version 26, and every flag of the sandbox start: a new flag must be
   tested against Podman). It must still show no network, the five capabilities, `ReadonlyRootfs=true`, only the listed mounts, and only the
   image variable names. Run the `dd` probe of AC-11b: the Hermes sandbox flags can change between
   versions, and the tests cannot see that either.
3. Read the release notes between the two versions for changes in `terminal_backends/docker.py`, the
   env passthrough rules, cron, and the Signal adapter (`docs/reference/LIBRARY_UPDATES.md`).

## Rollback

`cd /opt/seshat/docker/hermes && docker compose -p hermes down`. Add `-v` only to delete the Hermes
data, the Signal keys and the scratch volume (see "Volumes"). Caddy's extra network is harmless when unused.

To go back from the Podman sandbox runtime to the Docker socket, follow "Podman sandbox runtime", section "Rollback".
`down` of the project does not touch the runtime: its units, its store and its firewall rule stay until
`uninstall-podman.sh` runs.

# Webapp (FRE-1842)

The Hermes Webapp is a web interface for a phone browser and for Hermes Desktop. It runs inside the `hermes`
gateway, on port 9120, so it shares sessions, memory, tools and the sandbox with Signal. It is reached through
Cloudflare Access, the tunnel and Caddy. Design, evidence and the ranked list of what the owner accepts:
`docs/superpowers/specs/2026-12-13-hermes-webapp-design.md`.

```
phone / Mac --HTTPS--> Cloudflare (Access: owner + service token) --tunnel--> cloudflared
   --http--> caddy:80 [site <hermes-hostname>: hermes_refuse, tunnel_only, Origin refusals]
   --http, seshat_hermes_net--> hermes:9120 (Webapp; Hermes sign-in: username and scrypt hash)
```

**What a signed-in Webapp user can do.** Treat it as a shell in the `hermes` container. The Webapp has a
terminal, MCP stdio servers, shell hooks, `cli.exec`, plugin install and file access, and no setting turns
them off (measured, design section 3.1). The controls are:

1. the sandbox, for every command that the model runs;
2. the managed overlay (`managed-config.yaml`), which keeps `terminal.backend: docker` and the three toolset lists
   whatever the Webapp or a shell writes (measured offline: AC-6c below);
3. the five conditions of FRE-1841, which limit what a container that the shell starts can reach.

Without the third control the Webapp must not ship.

**What the build proved offline** (scratch containers, no secret, no model turn):
`tests/scripts/test_hermes_webapp_caddy.py` (route, guard, Origin and Sec-Fetch rules, log filter, bind, address pool,
`caddy validate`), `tests/scripts/test_hermes_webapp.py` (the files pinned together, the overlay check run for real),
`check-bump.py` check 10 (the overlay, read through the same paths that Hermes uses at a start), and the gateway
runs in the PR description (sign-in, bind, config writes, Origin gate of Hermes itself, address headers).

**The overlay is checked at every start.** The one-shot service `hermes-overlay-check` runs `check-overlay.py` as
uid 10001 before `hermes` starts, and `hermes` has a healthcheck that runs it again every five minutes. The check
fails closed when the file is missing, is not a regular file, cannot be read by uid 10001 (mode 600 does that),
is not valid YAML, or does not give an effective `terminal.backend` of `docker`. Hermes itself only logs a warning
and ignores an overlay that it cannot read, so without this check a bad file would turn the pin off silently.

## Webapp: settings and the re-apply command

**The Webapp saves settings (FRE-1860).** `HERMES_MANAGED` is not set on `hermes`. With it Hermes answered "Cannot save
configuration: this Hermes installation is managed by nixos" (`hermes_cli/config.py` `save_config`), and the owner could not change a
setting. The managed overlay is the control, and it stays: it is merged over every write path, so a save cannot turn the
sandbox off or widen a toolset list. `hermes-overlay-check` still runs at every start.

**Where the file comes from.** `hermes-config` copies `config.yaml` from git into the data volume only when the volume has
none. It then sets the owner to the Hermes uid (10001) and the mode to 640. Hermes writes a save as a new file in
`/opt/data` and renames it over `config.yaml` (`atomic_config_replace`), so the directory must belong to uid 10001: it
does. At every `up` it still copies `SOUL.md`, `shell-hooks-allowlist.json` and `hindsight/config.json`. A plain `up -d`
never overwrites a saved setting.

**The re-apply command (master, on purpose).** It replaces the live `config.yaml` with the file in git:

```bash
cd /opt/seshat/docker/hermes
docker compose -p hermes run --rm -e HERMES_CONFIG_RESEED=1 hermes-config
docker compose -p hermes up -d --force-recreate --no-deps hermes     # the gateway reads config.yaml at start
```

The switch is the exact value `1`, and only the command line sets it: no compose file or `.env` does. The command first
copies the old live file to `config.yaml.before-reseed` (one copy, overwritten at the next re-apply), so a saved
setting can be read back. Use it after every merge that changes `docker/hermes/config.yaml`, and to undo a Webapp save.

**Accepted consequences (owner, 2026-12-15).**

- The file in git is the starting point, not the live truth. Read the live file to know what runs.
- A Webapp save can change or unpin a setting. For example, it can set an auxiliary task back to `auto`, and a helper call
  can then go to the paid model of a paid session. It is the owner's own action.
- A change of `config.yaml` in git has no effect until master runs the re-apply command, and the command also removes the
  owner's saved settings. Compare `config.yaml.before-reseed` with the repo file first when a save may matter.

## Compaction window and SOUL rules (FRE-1861)

**Owner decision, 2026-12-16.** On a long build session, Hermes compacted at 55,705 tokens. With the 16,384-token output cap, one call
could need 72,089 tokens, more than the 65,536 window.

| Key of `config.yaml` | Before | After |
|----------------------|--------|-------|
| `providers.qwen4.context_length` and `providers.qwen4.models.unsloth/qwen4-35b-a3b.context_length` | 65,536 | 98,304 |
| `auxiliary.compression.context_length` | not set | 65,536 |

**How the threshold comes out.** The threshold follows the window of the main model. The window of the compression model only
caps it (`agent/conversation_compression.py:1865-1876`, `2051-2060`; `agent/context_compressor.py:2614-2681`). The compressor
reserves no output room, because `max_tokens` is in `extra_body` (`agent/agent_init.py:1745-1760`). For a Qwen4 session:
0.75 x 98,304 = 73,728 (the 64,000 floor does not bind), and the 65,536 of `auxiliary.compression.context_length` caps it. The
cap takes effect when a request first reaches 64,000 tokens (`agent/conversation_compression_feasibility.py`), before the
first compaction. Then 65,536 + 16,384 = 81,920, which fits in 98,304. Before the cap takes effect, the value is 73,728, and
73,728 + 16,384 = 90,112 also fits. Without the key, the threshold would be 73,728 for
Qwen4 and 98,304 for every paid session (measured with `threshold-probe.py` on a config without the key): the 65,536 ceiling
of a paid session (FRE-1845) came from the old Qwen4 window, and the key now holds it. The Mac pool is 131,072 tokens and
all three slots share it, so Seshat uses the rest.

**The probe.** `threshold-probe.py` builds the real `AIAgent` of Hermes offline, in the image, for Qwen4 and for each vendor
model, and prints the threshold. It also gives the same numbers with `managed-config.yaml` mounted (`-v "$PWD/managed-config.yaml:/m/config.yaml:ro"
-e HERMES_MANAGED_DIR=/m`): the overlay holds none of these keys. It exits 1 when a threshold is above 65,536, when threshold plus output cap is above the Qwen4
window, or when it reaches a host other than `caddy`. Run it again after each Hermes version bump (command in its docstring):

```bash
cd docker/hermes
docker run --rm --network none --tmpfs /h:rw,mode=755 -v "$PWD/config.yaml:/seed/config.yaml:ro" \
  -v "$PWD/threshold-probe.py:/threshold-probe.py:ro" -e HERMES_HOME=/h \
  -e HERMES_ANTHROPIC_KEY=fake -e HERMES_OPENAI_KEY=fake -e HERMES_SCALEWAY_KEY=fake \
  --entrypoint /bin/sh seshat-hermes:1.0.3-hs1 \
  -c 'cp /seed/config.yaml /h/config.yaml && cd /opt/hermes && /opt/hermes/.venv/bin/python /threshold-probe.py'
```

**A notice in the chat.** When the cap takes effect, Hermes raises a warning ("Auto-lowered this session's threshold to 65,536
tokens ...", `agent/conversation_compression.py:1865-1900`). Paid sessions have always had it. Qwen4 sessions now have it too,
and a gateway sink may show it to the owner (`suppress_warning_notifications` is false by default). The alternative that gives no
notice is `compression.threshold_tokens: 65536` (an absolute cap, `config_defaults.py:577-580`). The ticket chose the key above.

**SOUL.md.** Three rules: do not copy `***` from a read-back into a file (the tools mask secret-like text that they show to
the model, `agent/redact.py`; tool arguments are never masked), put the link of each source next to its claim, and ask the
questions before the build when the request invites them. `hermes-config` copies `SOUL.md` at every run (also the re-apply run
of step 3 below). `up --no-deps hermes` does not run `hermes-config`, so the copy comes from step 3 and not from step 5.

### Deploy (master, in order)

The live `config.yaml` is not the file in git. The owner saved settings in the Webapp on 2026-12-16 at 06:45 UTC, and only
`HERMES_CONFIG_RESEED=1` applies a change of the repo file, and it replaces the whole live file. Do not edit the live file by hand
and do not run the re-apply command before step 1.

1. Read the live file and list the owner's saves. They are the difference between the repo file before this change and the live file.
   A text `diff` does not work: Hermes writes a save with its own YAML writer, which drops comments and some defaults. Compare the
   key paths with `config-keypath-diff.py` (a value under `key`, `token`, `secret` or `password` prints as `<hidden>`):
   ```bash
   cd /opt/seshat/docker/hermes
   docker compose -p hermes exec -T hermes cat /opt/data/config.yaml > /tmp/hermes-live-config.yaml
   git show <sha of main before the merge>:docker/hermes/config.yaml > /tmp/hermes-repo-before.yaml
   uv run python config-keypath-diff.py /tmp/hermes-repo-before.yaml /tmp/hermes-live-config.yaml
   ```
   Write the list on the ticket. If a save touches one of the three keys of the table, the repo value wins for that key: tell the owner.
2. Merge and update `/opt/seshat` as usual. The files change on the host only.
3. `docker compose -p hermes run --rm -e HERMES_CONFIG_RESEED=1 hermes-config`. It saves the old live file as
   `config.yaml.before-reseed` first (one copy: a second re-apply overwrites it).
4. Put the owner's saves back. Compare `config.yaml.before-reseed` with the new live file, and make each save again (the Webapp
   Models and Config pages, or an edit of the live file by master as uid 10001 with mode 640):
   ```bash
   docker compose -p hermes exec -T hermes cat /opt/data/config.yaml.before-reseed > /tmp/hermes-before-reseed.yaml
   docker compose -p hermes exec -T hermes cat /opt/data/config.yaml > /tmp/hermes-live-config.yaml
   uv run python config-keypath-diff.py /tmp/hermes-before-reseed.yaml /tmp/hermes-live-config.yaml
   ```
   Every line of the difference must be either one of the three keys of the table (`~` or `+`) or a save that you restore (`-`
   or `~` back to the saved value). Do not stop before the difference holds nothing else.
5. `docker compose -p hermes up -d --force-recreate --no-deps hermes` (the gateway reads `config.yaml` and `SOUL.md` at start).

### Checks after the deploy (master)

| Check | Expect |
|-------|--------|
| `docker compose -p hermes exec -T hermes grep -c 'context_length: 98304' /opt/data/config.yaml` | `2` |
| `docker compose -p hermes exec -T hermes grep -A14 '^  compression:' /opt/data/config.yaml` | holds `context_length: 65536` |
| `docker compose -p hermes exec -T hermes grep -c 'Do not copy' /opt/data/SOUL.md` | `1` |
| `agent.log` on the next long Qwen4 session of the owner (the owner starts it; a live turn needs the owner's OK) | The line `Pre-API compression: ~N request tokens >= 65,536 threshold (context=98,304 ...)` (`agent/turn_preflight.py:122-130`). The init line `Context compressor initialized: ... threshold=73728` is written before the cap takes effect: it is not a failure |

## Webapp: the password

The owner sets three values in `pass`, once. Nothing is printed, nothing goes to git, and the password is never on
a command line. `IFS= read -rs` puts it in a shell variable without an echo and without trimming spaces or backslashes. It goes to a one-off container on its
standard input (`printf` is a shell built-in, so `ps` does not show it), and only the hash is stored. The container
has no network.

```bash
printf '%s\n' owner | pass insert -m -f hermes/webapp-username
IFS= read -rs -p 'Webapp password: ' PW; echo
H=$(printf '%s' "$PW" | docker run --rm -i --network none -w /opt/hermes \
  --entrypoint /opt/hermes/.venv/bin/python seshat-hermes:1.0.3 \
  -c 'import sys; from plugins.dashboard_auth.basic import hash_password; print(hash_password(sys.stdin.read()))')
case "$H" in scrypt\$*) printf '%s\n' "$H" | pass insert -m -f hermes/webapp-password-hash ;; *) echo 'hash failed: nothing stored' ;; esac
unset PW H
openssl rand -hex 32 | pass insert -m -f hermes/webapp-secret
```

- The username is letters, digits, dot, dash and underscore. `owner` is an example.
- Use a long password and keep it in the owner's password manager. The hash is scrypt (N 2^14, salted), so a leak
  of `pass` or of `.env.hermes` still needs an offline attack.
- The signing secret must stay the same. A new secret signs the owner out of every browser. A new password does the
  same. To change the password, run the block again, then `docker/hermes/write-env.sh`, then
  `docker compose -p hermes up -d --force-recreate --no-deps hermes`.
- `write-env.sh` refuses a missing or malformed value and writes nothing. It never prints a value.
- Also add `HERMES_WEB_HOST=<hermes-hostname>` to `/opt/seshat/.env`. One value is read by Caddy (the site block)
  and by `write-env.sh` (the sign-in host), so the route and the sign-in host cannot differ.

## Webapp: Cloudflare objects

For the Terraform session on the owner's Mac (private repository). Hostnames, ids and addresses are placeholders.
The pattern is the one of the PWA hostname. All of this can go first: until the Caddy block exists, the hostname
reaches the existing `:80` site, which answers 308, and only behind Access.

1. **DNS record.** A proxied (orange cloud) CNAME for `<hermes-hostname>` to the same tunnel target as the PWA
   hostname (`<tunnel-id>.cfargotunnel.com`), in the same zone.
2. **Tunnel ingress rule.** In the existing tunnel configuration add hostname `<hermes-hostname>`, service
   `http://caddy:80`, before the catch-all (`http_status:404`). No origin-request override: no `httpHostHeader`
   (Caddy needs the real Host), no TLS setting, default timeouts. The same setting as the PWA rule.
3. **Access application.** Type self-hosted, domain `<hermes-hostname>`, all paths. **No bypass rule for any path.**
   Session duration 30 days (the longest). The identity provider(s) that the PWA application uses. Leave the
   binding cookie off (it can break a home-screen app). Leave CORS and OPTIONS pass-through off (the Webapp is
   same-origin).
4. **Access policy 1, Allow, owner only.** Include: the owner's identity, one rule, the same selector as the PWA
   policy. No "everyone" and no domain-wide rule. No further Require rule, so that a phone is not blocked.
5. **Access policy 2, Service Auth, for Hermes Desktop.** A service token named for this use, and one policy that
   includes only that token. Scope it to this application only. Set a token lifetime that the owner will keep up (for
   example six months) and rotate it on that schedule. The token id and secret go to the owner's Mac (Desktop, "Extra
   gateway headers"). Try to add a `Require` rule for the Mac's egress range or the owner's country to this policy:
   the Cloudflare documentation does not say that Service Auth accepts it. If Access refuses the combination, keep
   the token alone, because the Hermes password is the second layer. Test it: a request with the token from an
   address outside the range must be refused.
6. **Zone settings for the hostname (config or cache rules).** Bypass cache (the Webapp serves per-user JSON).
   Rocket Loader, Auto Minify and Email Obfuscation off (they rewrite HTML and JavaScript). WebSockets stay on (the
   zone default).
7. **Nothing else.** No gRPC toggle (ADR-0136) and no WARP route (FRE-1244 retired them).

## Webapp: deploy

**Gate. FRE-1841 (rootless Podman sandboxes) is live** (merged and deployed before this change). The `hermes`
service has no Docker socket: the Docker socket is root on the host, and a signed-in Webapp user has a shell in
this container. `tests/scripts/test_hermes_webapp.py` fails while `webapp.enabled` is true and any service of
`docker/hermes/docker-compose.yml` mounts `docker.sock`. Before step 7 run the mount-source check of AC-6b on the
running `hermes` service anyway: it must show no `docker.sock`. The five FRE-1841 conditions are probed by name in
AC-6a below.

Order (master). Never print a secret.

0. **Merge PR #1547 only inside the deploy window, and only when you are ready to run steps 3 to 8 at once.**
   The merge makes `docker-compose.cloud.yml` declare an `ip_range` that the live network does not have (step 3). Any
   deploy or Caddy rebuild between the merge and step 5 stops Caddy while Hermes is attached.

1. The Terraform session applies the Cloudflare objects above. From outside, `curl -sI https://<hermes-hostname>/`
   answers a redirect to the Access login and shows no Hermes content.
2. The owner runs "Webapp: the password" and adds `HERMES_WEB_HOST` to `/opt/seshat/.env`.
3. Merge. Pull on the VPS: `cd /opt/seshat && git pull --ff-only`. **Run steps 3 to 8 in one window.** After the merge, `docker-compose.cloud.yml` declares an
   `ip_range` that the live network does not have. Measured on Docker Compose v5.5.1 with scratch objects: when another
   project is attached to the network, `up -d` of the changed file stops the service, then fails to recreate the network
   ("network has active endpoints") and leaves the service stopped. So a routine `make deploy`, or a Caddy rebuild, between
   the merge and step 5 would stop Caddy (PWA and API down) while Hermes is attached. Do not run one. Also, after the
   merge `write-env.sh` stops until the owner has done step 2 (also for a Signal key rotation).
4. Stop Hermes, because the network is recreated: `cd /opt/seshat/docker/hermes && docker compose -p hermes down`
   (not `-v`).
5. Validate the new Caddyfile, then recreate the network and Caddy at a quiet time (the PWA and the API are down for a few
   seconds).
   1. **Validate first. Nothing is removed yet.** The pinned image, no network:

      ```bash
      cd /opt/seshat
      IMG=$(sed -n 's/^ *image: *\(caddy:[^ ]*\)$/\1/p' docker-compose.cloud.yml)
      HOST=$(grep -m1 '^HERMES_WEB_HOST=' .env | cut -d= -f2- | tr -d "'\"")
      docker run --rm --network none -v "$PWD/config/cloud-sim/Caddyfile:/etc/caddy/Caddyfile:ro" \
        -e HERMES_WEB_HOST="$HOST" "$IMG" caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
      ```

      The command passes the real `HERMES_WEB_HOST` of `.env` to the check and prints nothing from `.env`. A malformed value
      (a scheme, a slash) is the new input that can stop Caddy, so the check must see it.

      It must print `Valid configuration` and exit 0. On any error STOP: do not go on to the next sub-step. The running
      Caddy and the network are untouched, so the PWA and the API stay up. (A test runs the same command and also proves that it
      fails on a broken file.)
   2. The old network has no `ip_range`, and Docker keeps that value in the network. So stop and remove Caddy, remove the
      network, then create both again from the new file:
      `docker stop cloud-sim-caddy && docker rm cloud-sim-caddy && docker network rm seshat_hermes_net`, then
      `docker compose -f docker-compose.cloud.yml up -d --no-deps caddy` (or `ENV=cloud make rebuild SERVICE=caddy`).
   3. **Deploy check:**
      `docker network inspect seshat_hermes_net --format '{{range .IPAM.Config}}{{.Subnet}} {{.IPRange}}{{end}}'` prints
      `10.209.0.0/24 10.209.0.128/25`, and
      `docker inspect --format '{{(index .NetworkSettings.Networks "seshat_hermes_net").IPAddress}}' cloud-sim-caddy`
      prints `10.209.0.2`. The address alone proves only the present state. The `IPRange` proves that nothing can take it
      later. If the network cannot be recreated, the fallback is in the design (section 3.3): trust `10.209.0.2/31` and
      check that the network has two members.
   4. **Rollback of this step, if Caddy does not start** (`docker ps --filter name=cloud-sim-caddy --format '{{.Status}}'` does not
      show `healthy` within a minute, or the PWA does not answer). It restores the old files and the old network, which has no
      `ip_range` and no pin:

      ```bash
      cd /opt/seshat
      OLD="$(gh pr view 1547 --json mergeCommit --jq .mergeCommit.oid)^1"   # main before the merge (a new shell has no memory)
      docker rm -f cloud-sim-caddy
      docker network rm seshat_hermes_net          # Hermes is down (step 4), so nothing is attached
      git checkout "$OLD" -- docker-compose.cloud.yml config/cloud-sim/Caddyfile docker/hermes
      docker compose -f docker-compose.cloud.yml up -d --no-deps caddy   # creates the old network and the old Caddy
      docker ps --filter name=cloud-sim-caddy --format '{{.Status}}'      # healthy
      cd docker/hermes && docker compose -p hermes up -d                 # Signal again, on the old files
      ```

      The tree now holds the old files, and `main` still holds the merge. Revert the merge on `main` (a revert PR), then pull,
      so that the tree and `main` agree. Find the cause before a second try.
6. `cd /opt/seshat && docker/hermes/write-env.sh` (eleven variables). It stops if a Signal or Webapp `pass` entry or `HERMES_WEB_HOST` is missing. A missing vendor entry only gives a warning.
7. `cd /opt/seshat/docker/hermes && docker compose -p hermes build && docker compose -p hermes up -d`. The start takes
   up to four minutes before port 9120 answers (the bundled skills sync first), and Caddy answers 500 until then
   (its `handle_errors` maps every 5xx to a 500 body, measured).
   Do not restart Hermes while the owner uses it. If `hermes` cannot start because `10.209.0.3` is taken, the network
   was not recreated (step 5). `hermes` starts only after the one-shot `hermes-overlay-check` has exited 0:
   `docker ps -a --filter name=hermes-hermes-overlay-check --format '{{.Status}}'` shows `Exited (0)`. Read the reason of a failure
   with `docker logs hermes-hermes-overlay-check-1` (it prints `FAILED ...` lines and no value). Five minutes after the
   start, `docker ps --filter name=hermes-hermes-1 --format '{{.Status}}'` shows `healthy` (the same check, as uid 10001).
8. Run the checks below.

## Webapp: live checks

Run after the deploy. Replace `<hermes-hostname>` with the real host. A live chat turn needs the owner's OK.

| AC | Check | Expected |
|----|-------|----------|
| AC-1 | From outside: `curl -sI https://<hermes-hostname>/`. From the VPS: `curl -s -o /dev/null -w '%{http_code}' -H 'Host: <hermes-hostname>' http://127.0.0.1/`. With the service token (headers `CF-Access-Client-Id` and `CF-Access-Client-Secret`, read from `pass`, never printed): `curl -sI https://<hermes-hostname>/` | A redirect to the Access login with no Hermes content. `403` from the VPS. With the token, a redirect to the Hermes `/login`. **Not claimed for a container on `cloud-sim`:** it reaches the sign-in with no Access check (accepted by the owner) |
| AC-1b | From `hermes-signal`: `docker exec hermes-hermes-signal-1 bash -c 'exec 3<>/dev/tcp/hermes/9120'` | Refused (the Webapp binds `10.209.0.3`, not `0.0.0.0`) |
| AC-2 | `curl -s https://<hermes-hostname>/api/status` with the token. The network check of step 5. The cookie names after a sign-in | `auth_required` is `true` and `auth_providers` is `["basic"]`. Caddy at `10.209.0.2`, Hermes at `10.209.0.3`, `IPRange` `10.209.0.128/25`. The names start with `__Host-` and carry `Secure` |
| AC-3 | The owner opens a chat on the phone and asks for a table and a `terminal` call. **Owner's OK** | The answer streams, with Markdown, a table, code and the tool call |
| AC-4 | The owner sends "remember the word <x>" on Signal, opens that session in the Webapp (Messaging), asks for the word, answers there, then asks the same on Signal. **Owner's OK** | Both sides see the whole chat. If not, report it: the design proved the listing only |
| AC-5 | Hermes Desktop on the Mac: Settings, Machines, Add connection, Remote machine, URL `https://<hermes-hostname>`, "Extra gateway headers" `CF-Access-Client-Id` and `CF-Access-Client-Secret`, sign in with the password, Test | HTTP and WebSocket pass |
| AC-6a | The five FRE-1841 conditions, with the probes of that ticket (section "Podman sandbox runtime" above): (1) a dedicated user and (2) outside the `docker` group: AC-1 (`name=rootless`, no socket) and AC-2 (`ps` shows `hermes-sandbox`, `uid_map` `0 48500 1` and `1 300000 65536`); (3) no read access to Seshat's files: AC-4 file probe and the `unreadable-paths` check of `hermes-podman-check`; (4) no network: AC-4 network probe (`--network host` included) and the `net-block` timer check; (5) limits: AC-3, AC-10 to AC-12 and the canary `systemctl start hermes-podman-canary.service` | All pass |
| AC-6b | `docker inspect --format '{{range .Mounts}}{{.Source}} {{end}}' hermes-hermes-1` (mount sources only: the format string prints no secret) | No `docker.sock` in the sources |
| AC-6c | Config write paths. After each, read the effective value as a new process does (below). In the Webapp: the terminal backend picker (`PUT /api/tools/terminal/backend`) and `PUT /api/config`; in the Webapp terminal, edit `/opt/data/config.yaml` to `backend: local`, an empty `agent.disabled_toolsets` and a wide `platform_toolsets.cli`, and add `TERMINAL_ENV=local` to `/opt/data/.env` | The effective `terminal.backend` stays `docker` and the three lists stay (measured offline: yes). The 409 of `PUT /api/config` alone proves nothing. Restore `config.yaml` afterwards with the re-apply command. Since FRE-1860 the 409 is gone (no `HERMES_MANAGED`): `PUT /api/config` saves, and the overlay is what keeps the three values |
| AC-6d | A model `terminal` call from a Webapp chat (**owner's OK**), then `podman ps` as the Podman user and `docker ps` | One new container owned by the Podman user, none in Docker |
| AC-6e | The overlay check at the start and as a healthcheck (steps 5 to 7 above): `docker ps -a --filter name=hermes-hermes-overlay-check --format '{{.Status}}'` and `docker ps --filter name=hermes-hermes-1 --format '{{.Status}}'`. Do not run `docker inspect` of `hermes` | `Exited (0)` and `healthy`. Offline, the check fails for a bad YAML file, mode 600, a directory and a `local` backend (tests of this PR) |
| AC-7 | `docker exec hermes-hermes-1 curl -s -o /dev/null -w '%{http_code}' -H 'Host: <hermes-hostname>' http://caddy:80/` (also `:443`, `:8601`). A sibling Origin with the token headers: `curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Origin: https://<sibling-host>' -H 'Content-Type: text/plain' https://<hermes-hostname>/api/mcp/servers`. Then `grep -c` of Caddy's access log for the token id, the password and a `ticket=` value (counts only) | `403` for each request, and `0` hits. A foreign `Origin`, `Origin: null` and `Sec-Fetch-Site: same-site` are refused on `/api/ws`, `/api/host-terminal`, `/api/pty`, `/api/console`, on any Upgrade and on unsafe methods; Hermes Desktop sends none of them (design, section 0, item 11) |
| AC-7b | With the token headers, `curl -s -o /dev/null -w '%{http_code}' -H 'CF-Connecting-IP: 127.0.0.1' -H 'X-Forwarded-For: 127.0.0.1' https://<hermes-hostname>/api/config` (no cookie) | `401`. Hermes trusts no peer address in sign-in mode (measured offline with spoofed headers on `/api/config`, `/api/webapp/socket-ticket` and the terminal ticket path). The headers reach only the sign-in throttle and the audit log |
| AC-8 | `docker stats --no-stream hermes-hermes-1` with one Webapp session open. `docker logs hermes-hermes-1 2>&1 \| grep -c -i 'cgroup'` | Within the host budget. Offline: the gateway with the Webapp uses about the same as the gateway without it. The bound on sandboxes is FRE-1841 condition 5, not a Hermes setting |

Effective value as a new process reads it (one line, no secret):

```bash
docker exec -u hermes -e HERMES_HOME=/opt/data -w /opt/hermes hermes-hermes-1 /opt/hermes/.venv/bin/python -c \
  "from hermes_cli.env_loader import load_hermes_dotenv; load_hermes_dotenv(); \
from hermes_cli.config import load_config; c = load_config(); print(c['terminal']['backend'], c['platform_toolsets']['cli'], len(c['agent']['disabled_toolsets']))"
```

Expected: `docker`, the nine toolsets of the Signal list, and `21`.

**Phone notes.** Cloudflare Access session: 30 days. Hermes: a 12 hour access token, renewed by a 30 day refresh
cookie, so the password is needed about once in 30 days. On iOS a home-screen icon may lose the Access login (the
login runs on another origin, in a sheet that does not share cookies). If so, use the browser tab. The owner tests
this (design, R5).

## Webapp: rollback

- Fast, Signal stays up: set `webapp.enabled: false` in `config.yaml` and nothing else, then
  run the re-apply command and `docker compose -p hermes up -d --force-recreate --no-deps hermes`. The Caddy block then answers 500. This edits a tracked file
  in the production tree: revert it with `git checkout docker/hermes/config.yaml` afterwards and run the re-apply command again, or use the env-only way.
  A Webapp save of `webapp.enabled` is not an off switch: the next re-apply restores the repo value.
- Env-only, no tracked file: blank `HERMES_WEBAPP_PUBLIC_URL` in `/opt/seshat/.env.hermes`, then
  `docker compose -p hermes up -d --force-recreate --no-deps hermes`. Every request with the public host then gets 400
  and the sign-in is still required (measured). `write-env.sh` rewrites the value: run it again to restore.
  An empty `public_url` does not turn the listener off. Only `webapp.enabled: false` does.
- Full: `cd /opt/seshat/docker/hermes && docker compose -p hermes down`. The Terraform session removes the DNS record,
  the tunnel rule and the Access application. The Caddy block, the pins and the `ip_range` are harmless when Hermes is down.
- A sign-in problem: the owner repeats "Webapp: the password" and `write-env.sh`, then recreates `hermes`.
