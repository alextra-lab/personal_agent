# Hermes sandboxes on rootless Podman (FRE-1841): design

Status: design (phase 1), second revision after the `second-opinion` review; built in phase 2 (see section 16 for what the build
changed or confirmed). Where a section below still says `MemoryMax=2G`, the build uses 2.5 GB (section 16).
Ticket: FRE-1841. Parent design: `2026-12-13-hermes-signal-qwen-design.md` (FRE-1839).
Hermes version: v1.0.3 (image `seshat-hermes:1.0.3`). Source line numbers are from `terminal_backends/docker.py` of
that image. Host: Debian 13 (trixie), kernel 6.12, cgroup v2, Podman 5.4.2.

Host-specific details (file names and modes of secrets, the inventory of readable files, package versions, the
memory incident) are **not in this public document**. They are in a private comment on the ticket.

## 1. Summary

1. Hermes v1.0.3 drives its sandboxes with the **`docker` CLI binary** (`/usr/bin/docker`, 26.1.5, in the
   image). It uses no Python client and no raw HTTP. The CLI reads `DOCKER_HOST`. Podman's Docker-compatible API
   answers every subcommand that Hermes uses (measured: section 3).
2. **Design S1 (from the review, measured).** One system service runs `podman system service` as the user
   `hermes-sandbox`. There is no user manager, no linger and no user bus. A system socket unit owns the socket, with
   owner uid 10001 and mode 0600. All limits sit on the unit. Admin commands use the socket (section 5).
3. S1 needed **three additions to work**. Each was measured:
   - **A start wrapper (cgroup leaf).** Without it, Podman puts the sandbox in the unit cgroup and **silently
     ignores `--memory`, `--cpus` and `--pids-limit`** (`memory.max` read 1.5 GB, the unit's value, not the 128 MB
     that was asked). The wrapper moves itself into a leaf cgroup and hands the controllers to the children. It
     fails closed (section 5.3).
   - **`netns = "none"` in `containers.conf`.** The default network (pasta) fails inside the unit
     (`Couldn't open PID file ... Permission denied`), which broke the Hermes limit probe (it has no `--network`
     flag). With `netns = "none"` the probe works and shows only `lo`.
   - **`XDG_DATA_HOME` on a bounded store.** The `rootless_storage_path` key of `storage.conf` did not take effect in the test (the test
     home still held the store of the first design), so the store is put where `XDG_DATA_HOME` points, which was measured.
4. Every control of the FRE-1839 sandbox holds: no network, read-only root, `/workspace` tmpfs that stops at its
   size, memory 1 GB, pids 2048, no Hermes data, no secret variables. The processes run as the dedicated user
   (section 4).
5. Things that are **not** safe by default, each with its control:
   - **Image name** (section 6): a short name makes Hermes recreate the sandbox at every reuse.
   - **Silent loss of limits**: Hermes drops the limits when its probe fails; S1 without the wrapper drops them
     without any error. The check must read `memory.max` and `pids.max` **inside** a sandbox, not the `inspect`
     output (section 3.4, 8.3).
   - **Network** (section 8.2): a uid-range firewall rule with `reject`, loaded before any process of the user.
   - **Readable host files** (section 7): the sandbox user is a normal local user. The control is directory
     gates and file modes on the host, and a recurring probe through the socket.
6. A leak was found: every `docker exec` through the API leaves two `conmon` processes for about 280 s (section 9).
   The unit caps bound it.

## 2. Host changes made during this spike

Nothing of the running Hermes stack, of Docker's configuration, of sshd or of a Seshat container was changed.

| Change | State now |
|--------|-----------|
| apt packages (`--no-install-recommends`): `podman`, `uidmap`, `passt`, `dbus-user-session`, `crun`, `netavark`, `aardvark-dns`, `catatonit`, `slirp4netns` and dependencies (`conmon`, containers-common, containers-image) | Installed. Podman is **5.4.2** (Debian trixie). S1 does not need `passt`, `slirp4netns`, `aardvark-dns`, `netavark` or `dbus-user-session`. They stay (no host churn); purge them in the build only after `apt-cache rdepends` shows no other user. |
| Units enabled by the `netavark` package script: `netavark-dhcp-proxy.socket` and `.service`, `netavark-firewalld-reload.service` | Enabled. The build disables them. |
| User `hermes-sandbox` | uid 48500, gid 48500, shell `/usr/sbin/nologin`, no password, home `/var/lib/hermes-sandbox`. In no group beyond its own (`id`, `sudo -l -U` checked). |
| subuid and subgid | `hermes-sandbox:300000:65536` in both files. |
| Linger and the drop-in `user@48500.service.d/delegate.conf` | **Removed in this revision** (`loginctl disable-linger`, `terminate-user`, drop-in unlinked, `daemon-reload`; `/run/user` holds only the admin user; no process of the user). |
| Swap | A 4 GB swap file and `vm.swappiness=10` were added **by master** (owner decision, option (a)). Not a change of mine. |
| Podman store | Empty. No unit, no rule, no file of mine under `/etc`, `/run`, `/usr/local`, `/var/lib` or `/tmp`. |

Scratch work, all removed: transient units, a loop file system (600 MB, earlier), nft tables (loaded for under 90 s
each, scoped to the user and its subuid range, deleted; Docker's tables untouched), temporary `set-property` on a
slice (reverted), image tags in Docker's store (untagged), the extracted Hermes source (RAM-backed scratch, deleted).

## 3. How Hermes drives the runtime (questions 1 and 2)

### 3.1 Mechanism

- `find_docker()` (`docker.py:308-327`) picks `HERMES_DOCKER_BINARY`, else `docker` on `PATH`, else `podman`.
  In the image it is `/usr/bin/docker` (Docker client 26.1.5).
- All calls are `subprocess` of that binary (`run_capture`, `_popen_bash`). The environment is inherited
  (`client_env_with`, `remote_common.py:86-89`), so `DOCKER_HOST` reaches the CLI. Hermes sets no `DOCKER_HOST` and no other
  path to the socket. The CLI default is `/var/run/docker.sock`.
- The one other place that names the socket is the image hook `docker/stage2-hook.sh:240`. It loops over
  `/var/run/docker.sock` and `/run/docker.sock` to add a group. With a different path it does nothing.

### 3.2 Subcommands and flags (complete list, from the source and a census at run time)

I wrapped the CLI (`HERMES_DOCKER_BINARY`) and ran `DockerEnvironment` (create, one command, a second command,
force-remove). Calls seen: `version` 1, `run` 2 (the limit probe and the sandbox), `image inspect` 1, `ps` 1,
`exec` 1 per command (the first is the session snapshot), `stop` 1, `rm` 1.

| Subcommand | Source | Notes |
|------------|--------|-------|
| `version` | `:525-` `_ensure_docker_available` | Every start. |
| `run --rm --cpus 0.5 --memory 64m --pids-limit 32 IMAGE sleep 0` | `:475-` `_cgroup_limits_available` | Once per process. No `--network` flag. See 3.4. |
| `run -d --init --name --label -w ... IMAGE sleep infinity` | `:1065-1100` | The sandbox. |
| `exec [-i] [-w /] [-e NAME] CID bash -c ...` | `:1153`, `:1186` (kill) | One per command, plus one per kill. |
| `ps -a [-q] --filter label=... --format {{.ID}}\t{{.State}}` | `:1346`, `:189`, `docker_ownership.py:265` | Reuse and reaper. |
| `inspect --format {{.Config.Image}} / {{json .Mounts}} / {{.HostConfig.NetworkMode}} / {{.State.FinishedAt}}` | `:1298`, `:1307`, `:1325`, `:266` | Reuse checks. |
| `image inspect IMAGE --format {{json .Config.Entrypoint}}` / `{{.Id}}` | `:435-440`, `:1047` | Before every start. |
| `pull IMAGE` | `:1051` | Only when the image is absent. |
| `start CID`, `stop -t 10 CID`, `rm -f -v CID` | `:1057`, `:1412`/`:1446`, `:1011`, `:1024`, `:1417` | Lifecycle. |
| `info --format {{.SecurityOptions}}` | `docker_ownership.py:67` | Handback only (see 3.5). |
| `create --storage-opt size=1m hello-world` | `:1272` | Only if `container_disk` > 0. We set 0. |

Flags of the sandbox `run`: `--init`, `--cap-drop ALL`, `--cap-add DAC_OVERRIDE|CHOWN|FOWNER|SETUID|SETGID`,
`--tmpfs /tmp|/var/tmp|/run|/home|/root`, `--security-opt no-new-privileges`, `--cpus`, `--memory`, `--pids-limit`,
`--shm-size 1g`, `--network=none`, `-v NAME:/workspace`, 14 times `-v /opt/data/...:/root/.hermes/...:ro`, `-e NAME`
(names only), `--read-only`.

### 3.3 Result against Podman 5.4.2 (rootless)

Every subcommand and flag worked, with the Docker 26.1.5 CLI (API 1.45 negotiated down to 1.41). I ran the real
`DockerEnvironment` class of Hermes, from a container as uid 10001, with the socket directory mounted (first form of the
design; the API side did not change in S1):

```
cgroup_limits_ok: True
uid=0(root) gid=0(root)            # root inside the user namespace
1073741824                         # memory.max
2048                               # pids.max
ls: cannot access '/opt/data'      # no Hermes data
touch: cannot touch '/x': Read-only file system
Reusing container ... (task=probe-task, profile=default, prior state=running)   # with the qualified image name
```

Not tested: the Signal turn and the scheduled job (no live Signal; AC-5 is for master after the deploy).

### 3.4 Measured differences that matter

1. **Image name** (section 6).
2. **The limit probe fails open.** With a missing controller the probe prints `unable to upgrade to tcp, received 500`.
   This text has no word "cgroup", so Hermes (`docker.py:503`) logs "could not determine support", does not cache, and
   starts the sandbox **without** `--memory`, `--cpus` and `--pids-limit`. Control: repeat the limits in
   `docker_extra_args` (they go last, `:772`; the last repeated flag wins: measured). With a missing controller the
   start then **fails with an error** (measured: `crun: controller 'cpu' is not available`).
3. **S1 without the wrapper fails open in a worse way.** `docker run --cpus 1 --memory 128m --pids-limit 2048`
   returned exit 0, and inside the sandbox `memory.max`, `pids.max` and `cpu.max` read `1572864000`, `6000` and
   `max`: the values of the unit. `docker inspect` still shows `HostConfig.Memory` = the flag. So **`inspect` proves
   nothing**. Repeating the flags does not help here, because no error occurs. Control: the wrapper (5.3, fail
   closed) and a check that reads the values inside a sandbox (8.3, 12).
4. **`CapDrop`** in `inspect` is the expanded list of 11 names, not `[ALL]`. Rootless Podman applies no AppArmor
   profile; seccomp is the default profile.
5. **Env names.** Podman adds `container`, `HOSTNAME` and `HOME` to `Config.Env`.
6. **`docker top`** fails through the compat API. Hermes does not use it.
7. **Bind sources must exist** (section 8.1).
8. **`docker exec` leaks conmon** (section 9).
9. **A restart of the API unit stops every sandbox** (section 10). In the first design they survived.
10. **`oom_score_adj`.** A process started by `docker exec` reads the value of the unit (500). A `--oom-score-adj` flag
    cannot lower it. Hermes passes no such flag. The unit setting is the control that counts (8.3).

### 3.5 Ownership handback

`docker info --format {{.SecurityOptions}}` returns `[name=apparmor name=seccomp,profile=default name=rootless]`.
`_daemon_remaps_users` (`docker_ownership.py:61`) sees `rootless` and skips the handback. `container_persistent: false`
means `_sandbox_mounts` is empty anyway. No effect.

## 4. Measurements through the socket (question 3, AC-2, AC-3)

Docker CLI 26.1.5 as host uid 10001, against the rootless Podman API, with the Hermes flags. The values marked (S1)
come from the final unit form of section 5.

| Control | Measured |
|---------|----------|
| Memory | (S1) `memory.max` = `1073741824` for `--memory 1024m`; `67108864` for the probe `--memory 64m`. `--memory 32m` + an allocation loop: `OOMKilled=true`, exit 137. |
| Swap | (S1) `memory.swap.max` of a sandbox = its `--memory` (Podman default), bounded by the unit (8.3). |
| Pids | (S1) `pids.max` = `2048`; probe: `32`. |
| CPU | (S1) `cpu.max` = `100000 100000` (`--cpus 1`); probe: `50000 100000`. |
| Cgroup delegation | The unit has `Delegate=cpu memory pids`; the wrapper writes `+cpu +memory +pids` to the unit's `cgroup.subtree_control`. `io` and `cpuset` are not delegated (Hermes uses neither). |
| Network | `--network=none`, and the default (`netns = "none"`): only `lo`. |
| Read-only root | `touch /x`: `Read-only file system`. |
| `/workspace` | Named tmpfs volume created through the socket with `type=tmpfs device=tmpfs o=size=768m,mode=1777`; mount shows the size, mode `drwxrwxrwt`. A 64 MB volume stopped a 100 MB `dd` with `No space left on device`. (S1) A 64 MB volume reads `64` MB in `df`. |
| tmpfs counts against the sandbox | Writing 50 MB to the volume: `memory.current` 0.7 MB to 53.6 MB. The scratch bound stays inside the sandbox limit. |
| No Hermes data, no secrets | `ls /opt/data` in the sandbox: no such file. The 14 `ro` binds show empty directories. Env names only. |
| Caps and privileges | `CapEff 0xcb` (CHOWN, DAC_OVERRIDE, FOWNER, SETUID, SETGID), `NoNewPrivs: 1`, `Privileged=false`. |
| AC-2, host side | `ps` shows `conmon`, the init process and the command owned by `hermes-sandbox`. `uid_map`: `0 48500 1` and `1 300000 65536`. (S1) The sandbox process is in `/system.slice/hermes-podman.service/<id>` (a child of the unit). |

**Not measured at full size: the 768 MB write.** The mechanism was proven at 64 MB with a 128 MB limit (stop at the
tmpfs size, no OOM). A larger write on this host without swap caused memory trouble earlier (details on the ticket).
With swap (option (a)) the full-size test is still run by master, after a free-memory check (section 11).

## 5. Service design S1 (question 4, AC-1, master's conditions 1 and 3)

### 5.1 Why not the user's own socket

A user manager socket is under `/run/user/<uid>` (mode 0700, fixed by logind): uid 10001 cannot traverse it. The
design therefore has no user manager at all. A system `.socket` unit makes a socket that only uid 10001 can open.
`SocketUser=10001` fails (`Failed to resolve user 10001`, status 217/USER: uid 10001 has no passwd entry on the host),
so `ExecStartPost=/usr/bin/chown 10001:10001 ...` sets the owner. The socket is `root 0600` until then, so there is
no open window.

### 5.2 Layout and access (measured)

```
/run/hermes-podman/            root:root 0755 (made by systemd, DirectoryMode)
/run/hermes-podman/podman.sock 10001:10001 0600   <- hermes-podman.socket
hermes-podman.service          User=hermes-sandbox, `podman system service --time=0` (socket activation)
```

| Caller | Result |
|--------|--------|
| host uid 10001 / `hermes` container, uid 10001, directory mounted | `docker version` works (server 5.4.2) |
| host uid 48500, uid 1000, container users 13 and 65534, and **root without `DAC_OVERRIDE`**, directory mounted | `permission denied` |
| host root | works (root can open any socket; not a new power) |
| any container without the directory mounted (`hermes-signal`, `hermes-proxy`, sandboxes) | the path does not exist |

`hermes-signal` also runs as uid 10001. The barrier is **not mounting the directory**. The sandboxes never see the
socket: Hermes mounts only the scratch volume and the 14 read-only `/opt/data` directories.

### 5.3 Files for the build (to put under `docker/hermes/podman/`)

`hermes-podman.socket`

```
[Unit]
Description=Hermes sandbox runtime, Podman API socket (FRE-1841)
Requires=hermes-podman-netblock.service
After=hermes-podman-netblock.service
Before=docker.service

[Socket]
ListenStream=/run/hermes-podman/podman.sock
SocketMode=0600
DirectoryMode=0755
ExecStartPost=/usr/bin/chown 10001:10001 /run/hermes-podman/podman.sock

[Install]
WantedBy=sockets.target
```

`hermes-podman.service` (tested form; the test unit had other names and no `Requires=`/`Assert...` lines)

```
[Unit]
Description=Hermes sandbox runtime, rootless Podman API (FRE-1841)
Requires=hermes-podman-netblock.service
After=hermes-podman-netblock.service
RequiresMountsFor=/var/lib/hermes-sandbox/data
AssertPathIsMountPoint=/var/lib/hermes-sandbox/data

[Service]
Type=exec
User=hermes-sandbox
Group=hermes-sandbox
Environment=HOME=/var/lib/hermes-sandbox
Environment=XDG_RUNTIME_DIR=/run/hermes-podman-rt
Environment=XDG_DATA_HOME=/var/lib/hermes-sandbox/data
Environment=TMPDIR=/var/lib/hermes-sandbox/data/tmp
Environment=CONTAINERS_CONF=/etc/hermes-podman/containers.conf
Environment=CONTAINERS_STORAGE_CONF=/etc/hermes-podman/storage.conf
ExecStart=/usr/local/libexec/hermes-podman-start /usr/bin/podman system service --time=0
# no ExecStartPre that runs podman (see below), and no ExecStop (see 8.2)
Delegate=cpu memory pids
MemoryMax=2560M
MemorySwapMax=1G
TasksMax=6144
CPUQuota=200%
OOMScoreAdjust=500
TimeoutStopSec=15
ProtectSystem=strict
ReadWritePaths=/var/lib/hermes-sandbox/data
TemporaryFileSystem=/run/hermes-podman-rt:mode=0700,uid=48500,gid=48500,size=64M
TemporaryFileSystem=/tmp:mode=1777,nosuid,nodev,size=16M
TemporaryFileSystem=/var/tmp:mode=1777,nosuid,nodev,size=16M
TemporaryFileSystem=/dev/shm:mode=1777,nosuid,nodev,size=16M
TemporaryFileSystem=/opt:ro
TemporaryFileSystem=/home:ro
TemporaryFileSystem=/root:ro
BindReadOnlyPaths=-/opt/data
InaccessiblePaths=/run/dbus /run/systemd/resolve /run/docker.sock /run/containerd
ProtectProc=invisible
```

`hermes-podman-start` (root-owned, mode 755; fail closed: `set -eu`, every step must work)

```
#!/bin/bash
set -eu
cg=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)
mkdir "$cg/leaf"
echo $$ > "$cg/leaf/cgroup.procs"
echo "+cpu +memory +pids" > "$cg/cgroup.subtree_control"
for c in cpu memory pids; do grep -qw "$c" "$cg/cgroup.subtree_control"; done
exec "$@"
```

`/etc/hermes-podman/containers.conf` and `storage.conf` (the final form; the tests used earlier forms of the same keys)

```
[containers]
netns = "none"
log_driver = "k8s-file"
log_size_max = 1048576
[engine]
cgroup_manager = "cgroupfs"
events_logger = "file"
events_logfile_max_size = "1m"
runtime = "crun"
```
```
[storage]
driver = "overlay"
```

Measured facts behind each line:

- **Wrapper.** The cgroup v2 rule: a cgroup with processes cannot enable controllers for its children. A process of
  the unit in the unit's root cgroup makes the `echo "+cpu ..."` fail with `Device or resource busy`. I tested it with
  an `ExecStartPre=/usr/bin/podman info` (it starts the rootless "pause" process in the unit cgroup): the wrapper
  stopped with status 1, and the unit failed. So the wrapper fails closed. **No `ExecStartPre` may run `podman`.** The
  scratch volume is created through the socket instead (5.5).
- **Container cgroups.** With the wrapper, the unit cgroup has `subtree_control = cpu memory pids`, no process of its
  own, and a `leaf` child that holds the API process and every `conmon`. Each sandbox is a child of the unit.
- **`ProcSubset=pid` breaks Podman** (`open /proc/meminfo: no such file`). Do not set it.
- **`ProtectHome=yes` breaks Podman** in the first design (it hides `/run/user`). It is not used. `/home` and `/root`
  are replaced by an empty read-only tmpfs. `NoNewPrivileges=` must not be set: rootless Podman needs the setuid
  `newuidmap` and `newgidmap`.
- **`TemporaryFileSystem=/run/hermes-podman-rt`** works on a path that does not exist, and the `uid=` option is applied.
  After 20 `exec` calls the directory held 88 KB.
- **`TimeoutStopSec=15`.** Podman stops each container with SIGTERM and waits 10 s. A restart took 30 s with the default
  timeout and a container without an init that ignores SIGTERM. Hermes starts the sandbox with `--init`.
- **Pause process.** Rootless Podman joins the namespaces of the first Podman process ("pause" process). In S1 that
  process is started by the unit, so the mount-namespace hardening above holds for every Podman process. Measured: with
  the unit stopped, `podman` run by an admin with the same variables fails (`mkdir /run/hermes-podman-rt/libpod:
  permission denied`) and leaves no process; the run directory exists only in the unit's namespace. With the unit
  running, an admin must use the socket (root can: `DOCKER_HOST=unix:///run/hermes-podman/podman.sock docker ...`).
  Never `sudo -u hermes-sandbox podman ...` by hand.

### 5.4 Compose change (`docker/hermes/docker-compose.yml`, service `hermes`)

- Delete the `/var/run/docker.sock` volume and its comment.
- Add the directory mount, and fail when it is missing:
  ```yaml
  - type: bind
    source: /run/hermes-podman
    target: /run/hermes-podman
    read_only: true
    bind:
      create_host_path: false
  ```
  The directory bind survives a restart of the socket unit (a file bind does not).
- Add `DOCKER_HOST: unix:///run/hermes-podman/podman.sock` to `environment`.
- The `cap_add` list stays: `SETUID`, `SETGID`, `KILL` are for s6, `DAC_OVERRIDE` stays for the cache files.
- The docker CLI in the image is used as is. No change to `Dockerfile.hermes`.

### 5.5 Scratch volume (through the socket, not `ExecStartPre`)

The install script and the recurring check (8.4) run, as root:

```
DOCKER_HOST=unix:///run/hermes-podman/podman.sock docker volume create --driver local \
  --opt type=tmpfs --opt device=tmpfs --opt o=size=768m,mode=1777 seshat_hermes_scratch
```

Measured: the options read back `size=768m`, `mode=1777`, `type=tmpfs`. If the volume does not exist, Podman creates a
plain volume on the store, and the 768 MB bound is lost without a message. So the check reads `volume inspect` and
compares the options. If the volume exists with other options (an older version), the script removes it when no
sandbox uses it, and creates it again. The same script removes **all** sandboxes (`docker rm -f` of every container
in this runtime) when a fingerprint of image id, `docker_extra_args` and the scratch options changed since the last
install: Hermes reuses a sandbox by label and image name only, so a reused sandbox keeps its old limits.

## 6. Images (question 6)

Hermes resolves the image with `docker image inspect IMAGE` and pulls with `docker pull IMAGE` if absent (`:1047-1051`).
Podman looks in its own store. It has none of Docker's images, and the user has no network (8.2): no pulls.

**Name rule (measured).** Podman stores `Config.Image` in the qualified form. Hermes compares `Config.Image` with
`terminal.docker_image` as strings (`_attach_existing_container`, `:971-`, via `_container_image`, `:1293`). With a
short name, the log shows `Existing container ... runs image docker.io/library/... but docker_image is ... removing it
and starting fresh`: the sandbox goes at every reuse. With the qualified name, the log shows `Reusing container ...`.
Therefore:

- `terminal.docker_image` must be the **exact qualified string**: `docker.io/library/python@sha256:168d3a5d...` for the
  current pin, and **`localhost/seshat-hermes-sandbox:0.1`** for the new image of the parallel FRE-1839 change.
- `tests/scripts/test_hermes_signal.py` (`test_the_sandbox_has_no_network_no_host_mount_and_a_pinned_image`, line 744; the
  regex at 751 accepts only `python@sha256:`) is changed to accept these two forms and to refuse a name without a registry part.

**Hand-off for a local image, through the socket (measured in S1, from a stream, no file).** Build in Docker, tag the
qualified name, load into the Podman runtime:

```bash
docker tag seshat-hermes-sandbox:0.1 localhost/seshat-hermes-sandbox:0.1
docker save localhost/seshat-hermes-sandbox:0.1 | DOCKER_HOST=unix:///run/hermes-podman/podman.sock docker load
```

`docker load` printed `Loaded image: localhost/...` and the image was usable at once. The temporary files of the
load go to `TMPDIR` in the store, which the file system bound covers (8.3). Without the `localhost/` tag the image is
named `docker.io/library/...` and the name check fails. For the pinned `python@sha256` image, a load keeps the digest
in the record but gives no repository name, so the lookup by the pin string fails and Hermes would try to pull. Use the
new `localhost/` image only. A rollback to the Docker socket needs the `localhost/` name in Docker (`docker tag`).

## 7. What a takeover of the Hermes process, or a shell in the `hermes` container, can do (question 5, master's conditions 1 and 2)

The shell has uid 10001 in the `hermes` container (root if started as root: it holds `DAC_OVERRIDE`). It can open the
socket and ask the Podman API for anything. The API has no authorization. So the power of the shell is the power of the
user `hermes-sandbox`, plus what the kernel allows in a user namespace.

### 7.1 The user

`id`: a single group, its own. Not in `docker`, `sudo` or `adm`; `sudo -l -U hermes-sandbox`: not allowed. As that user,
`docker ps` is denied on the Docker socket (owner root, group `docker`), `/var/lib/docker` is denied, the containerd socket
is root-only, and the private directories of the admin account and of root are denied.
**Hardening of the account (build):**
- The home `/var/lib/hermes-sandbox` and everything under it (also `.config`, `.local`, `.cache`) is owned by **root**,
  mode 755, with no skeleton files. The user needs no writable home in S1: the unit sets `HOME` read-only
  (`ProtectSystem=strict`) and `XDG_DATA_HOME` to the store. The test ran with a root-owned home directory; the build also makes the contents root-owned.
- The account is locked (no password), the shell is `nologin`, no linger, no user manager, no `authorized_keys`.
- The install script always writes the user to `/etc/cron.deny` and `/etc/at.deny` (no cron is installed today; the
  files cost nothing and still work if it is installed later). A user crontab would run outside the unit's mount namespace and outside the firewall order.

### 7.2 Probes through the socket (as host uid 10001, container started by the API)

| Probe | Result |
|-------|--------|
| `ps -a`, `images`, `volume ls`, `network ls` | Only the Podman user's own objects. No Docker container, no Seshat volume or network. |
| `-v /var/run/docker.sock:/d`, then `connect()` | `PermissionError` (socket is root:docker). |
| `-v /:/host:ro` (first design, no mount hardening) | No Docker volume, no `/root`, no `/etc/shadow`, no key store. **Readable: every file with "other" read permission**, which included secret files and private data of the admin account and of Seshat (details on the ticket). |
| `--privileged -v /:/host` (rw) | Same reads. Writes to the repository, `/etc`: `Permission denied`. `mount` of a block device: `permission denied`. Caps are full inside the user namespace only. |
| `--user 1000 -v /:/host:ro` (host uid 300999) | Same reads. |
| `-v /:/host:ro --pid host` (S1) | `/host/opt` shows only `data` (empty directories), `/host/home` and `/host/tmp` are empty, `/host/opt/seshat` does not exist, `/host/run/dbus` and `/host/run/systemd/resolve` are `Permission denied`, `/host/run/docker.sock` is an inaccessible node, `cat /host/etc/shadow` is denied. **Only 4 processes visible.** |
| Host `/tmp` | (S1) `/host/tmp` is the unit's own 16 MB tmpfs, empty. A write does not reach the host `/tmp` (the write itself was not tested). |

**Readable files are the main exposure, and the unit hardening is the second barrier, not the first.** In S1 the
mount namespace of the unit hides `/opt` (except `/opt/data`), `/home`, `/root`, `/tmp` and `/var/tmp`. But the
namespace does not hide `/etc`, `/var`, `/usr`, `/srv` or `/mnt`, and any new bind of the host root by a future
change would show those. So the file modes stay the control. Required before the build starts:

1. **Directory gates.** `chmod o-rx` on the repository root (`/opt/seshat`) and `chmod 700` on the admin home. One
   mode change on each directory closes every file below it. Master applies them.
   Before the change, check host processes of other uids that traverse these paths. Measured here: no process of
   another uid has its cwd, root, exe or an open file under either tree; no systemd unit or cron entry names them
   with another `User=`. Docker bind mounts are resolved by the daemon (root) at start, so a non-root container needs
   only the mode of the **file** it reads, not of the directories above it. Master checks each non-root container that
   mounts a file from these trees.
2. **Secret files keep mode 600**, or `chown <container uid>:<admin group>` with mode 660 when a container uid must
   read the file (the case of a container that mounts its own settings file). Master applies this to the files named on the ticket.
3. **Recurring probe** (8.4): a root-owned list of paths that must be unreadable is kept on the host, **not in the
   repo**. The check starts a container through the socket (`-v /:/host:ro`) and fails when any path of the list is
   readable. Run it after each change of modes and every hour.

**Mount-namespace hardening is not a control against a different host mount.** `--pid host` alone shows the whole host
process list and `argv` of every process (measured without `ProtectProc`: 356 processes, `/proc/1/cmdline` readable).
`ProtectProc=invisible` on the unit reduces that to the unit's own 4 processes (measured). See 7.3 for the other risks of
`--pid host`.

### 7.3 Residual power after the controls

- Run containers: bounded by the unit (8.3) and the storage file system (8.3).
- Read world-readable host files outside the gated trees (the OS, `/etc`, `/var`). No execution on the host.
- Choose `--security-opt seccomp=unconfined`, `--privileged`, `--userns host`: capabilities stay inside the user
  namespace. The kernel attack surface of user namespaces is larger than for Docker's default (unprivileged user
  namespaces are enabled on this host). This is the accepted cost of a rootless runtime.
- **`--pid host`.** With `ProtectProc=invisible` the container sees and can signal only the processes of the unit's user:
  the API process and every `conmon` (the user can kill the API; it restarts on demand by the socket, and the sandboxes
  die with it: a denial of service of the sandbox runtime only). It cannot read other uids' `/proc/<pid>/environ` or
  `cmdline`. If `ProtectProc` is ever removed, a takeover reads the command line of every host process, which can hold
  secrets in `argv`. A test for the unit file requires `ProtectProc=invisible`.
- **`--network host` inbound.** The firewall rule matches only locally generated packets (`output` hook). It does not stop
  the **receipt** of UDP datagrams by a container that binds a port in the host network namespace (not measured). A reply
  is impossible (blocked), and a TCP connection cannot complete (the SYN-ACK is blocked). The residual risk is the receipt
  of datagrams that other hosts or local clients send to a port that no service holds. A guard needs an `input` rule by
  socket owner, which is unreliable for UDP; the build does not add one.
- **`--network host` and DNS.** The resolver path `/run/systemd/resolve` is closed by `InaccessiblePaths=`. A host-network
  container then fails to start (`building resolv.conf ... permission denied`), also with `--dns`. With `--dns none` it starts
  and the firewall rule is the barrier (8.2). So the closed path is a side effect, not the control. The system bus
  (`/run/dbus`) is closed the same way; the container cannot reach `systemd` or the resolver.
- Abstract unix sockets in the host network namespace are reachable with `--network host`: the firewall rule does not cover unix sockets.
- Delete or replace the sandbox image and volumes of its own store, and fill its own storage (bounded).

## 8. `/opt/data` binds, network, resources and disk (master's conditions 4 and 5)

### 8.1 Bind sources under `/opt/data`

Hermes passes the 14 read-only binds with host paths (`_readonly_skill_mount_args`, `:575-598`; list in
`credential_files.py:_CACHE_DIRS`, `:346-`). The paths resolve on the **host**, and now inside the unit's mount
namespace. Measured with a missing source: Podman never creates a bind source and the start fails
(`making volume mountpoint ... mkdir ... read-only file system`). Docker created these directories as empty root
directories, which is why `/opt/data` holds `skills`, `images`, `attachments`, `composer-pastes` and `cache/<name>` today.
They are empty and readable.

**S1 and `/opt/data`.** `TemporaryFileSystem=/opt:ro` hides everything under `/opt`, and `BindReadOnlyPaths=-/opt/data`
puts `/opt/data` back, read-only (measured: a bind of `/opt/data/skills` works, a write gives `Read-only file system`;
`/opt/seshat` does not exist). The leading `-` lets the unit start when `/opt/data` is missing; the sandboxes then fail
closed at the start of the bind.

**Runbook entry: data-dependent bind sources (M5).** A new Hermes version that adds a cache directory makes the sandbox
fail to start (fail closed). Fix: `install -d -m 755 -o root -g root /opt/data/cache/<name>` on the host, then retry.
New subdirectories of `/opt/data` are in the same bind tree, so they should appear in the unit without a restart (**not
measured; confirm in the build**). If a directory does not appear, restart the API unit. If `/opt/data` itself was
missing at the unit start, restart the unit. `check-bump.py` compares the list of 14 with the new version (section 12).

### 8.2 Network: no connection at all, loopback included

Probes ran as the Podman user (the reach does not depend on the socket), the image loaded before the rule. They made
`connect()` and one UDP query, with no data sent.

| Case | No rule | Rule `skuid { 48500, 300000-365535 }` |
|------|---------|----------------------------------------|
| A. `--network host`, container root (host uid 48500): the loopback ports of the Seshat services (search, graph, SQL, cache, gateway) and the web port | **all OPEN** | all blocked |
| A. same, `[::1]` | refused (nothing listens) | blocked |
| A. same, an internet address on 443 | **OPEN** | blocked |
| A. same, UDP 53 to the resolver stub on loopback | **answered** | blocked |
| B. `--network host --user 1000` (host uid 300999): same targets | **all OPEN, UDP answered** | all blocked |
| C. default network (pasta), root: the search container's bridge address | **OPEN** | blocked |
| C. same, an internet address on 443 | **OPEN** | blocked |
| D. default network, `host.containers.internal` | refused (pasta does not map host loopback) | blocked |
| first run: rule on uid 48500 only, case B | **OPEN** | (not matched: needs the range) |

A container that sets `--user N` runs as host uid `300000 + N - 1`, which a uid-only rule does not match. The rule must
name both. Docker's bridge addresses are reachable from a pasta container: the host routes to them.

**`reject`, not `drop` (measured in the revision).** A probe of `127.0.0.1` TCP and a UDP query to the resolver stub, from
a `--network host --dns none` container:

| Rule | TCP to a loopback port | UDP |
|------|------------------------|-----|
| none | connected in 0.0 s | no reply (3 s time out; the stub does not answer a bare byte) |
| `reject with icmpx admin-prohibited` | `No route to host` in **0.0 s** | `PermissionError` at once |
| `drop` | **time out after 6 s** | `PermissionError` at once |

With `drop`, every blocked connect waits for the whole time out, and the Hermes limit probe and `docker run` hang
instead of failing. Use `reject`. The packet counter of the `drop` run read 7 packets, so the rule matched.

Rule file `/etc/hermes-podman/net-block.nft` (a dedicated table; never `flush ruleset`):

```
table inet hermes_sandbox_block
delete table inet hermes_sandbox_block
table inet hermes_sandbox_block {
  chain output {
    type filter hook output priority filter; policy accept;
    meta skuid { 48500, 300000-365535 } counter reject with icmpx type admin-prohibited
  }
}
```

**Order and lifetime (H3, M2).** The rule must exist **before any process of uid 48500 or its subuids**:

```
# hermes-podman-netblock.service
[Unit]
Description=Block all network of the Hermes sandbox user (FRE-1841)
DefaultDependencies=no
After=local-fs.target
Before=network-pre.target hermes-podman.socket hermes-podman.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/hermes-podman/net-block.nft
[Install]
WantedBy=multi-user.target
```

- The unit is **enabled** (`WantedBy=multi-user.target`), so the rule exists at boot even if the API never starts.
  `hermes-podman.socket` and `hermes-podman.service` have `Requires=` and `After=` on it (5.3).
- **No `ExecStop`.** A stop or restart of the netblock unit must not remove the rule (the API unit with `Requires=`
  would stop first, but an admin `stop` of the netblock unit alone must still leave the table). The file starts with the
  `table` and `delete table` pair so that a second load is repeatable. `systemctl stop` of the netblock unit leaves the rule.
- **Timer check.** `hermes-podman-check.timer` (every minute) runs `hermes-podman-check.service`, which runs
  `nft list table inet hermes_sandbox_block` and compares the rule text with the file. When the table is missing or
  different, the check **logs at `crit`, loads the file again, and exits 1**: the unit shows in `systemctl --failed`
  until the next good run, and the alert reaches master. The same service runs the probes of 8.4.
- Docker's rules are in `table ip raw|filter|nat` and `table ip6 filter|nat`. The new table is separate; loading it does
  not touch them. All Docker containers were unaffected while it was loaded.
- Debian's `/etc/nftables.conf` starts with `flush ruleset`, and `nftables.service` is disabled here. **Do not enable it
  for this rule**: it would delete Docker's tables.
- `inet` covers IPv6. The `output` hook sees the sockets of pasta and slirp4netns (run as the user) and the sockets of
  host-network containers. `--network none` sandboxes are not affected.
- The home and `.config` of the user are root-owned (7.1): the user cannot add a network configuration.

### 8.3 Resources, memory option (a), and disk

**Owner decision (master): option (a).** A 4 GB swap file with `vm.swappiness=10` exists (a host change by master).
Sandboxes keep 1 GB memory and a 768 MB scratch volume. The unit cap is 2 GB. All limits are on the **unit**, because
in S1 the sandboxes are children of the unit cgroup:

| Setting | Value | Reason |
|---------|-------|--------|
| `MemoryMax=` | `2G` | Master's number. |
| `MemorySwapMax=` | `1G` | A sandbox gets `memory.swap.max` equal to its `--memory` (measured), so two sandboxes could take 2 GB of the 4 GB swap. The unit cap keeps the share at 1 GB. Scratch tmpfs pages can swap, which is the purpose of option (a). |
| `TasksMax=` | `6144` | Two sandboxes at the Hermes limit of 2048 pids, the API and its threads, and the leaked `conmon` processes (section 9: about 560 at one command a second). |
| `CPUQuota=` | `200%` | |
| `OOMScoreAdjust=` | `500` | Every process of the unit has `oom_score_adj` 500 (measured, `docker exec` included). In a global OOM event the kernel prefers them over the other services (default 0). |
| tmpfs of the unit | runtime 64 MB; `/tmp`, `/var/tmp`, `/dev/shm` 16 MB each | See the table of writable paths below. |

**Arithmetic, for master.** Two sandboxes at their 1 GB limit already equal the unit cap of 2 GB, before the API, the
`conmon` processes and the leak (1.8 MB per leaked pair; 280 pairs is 0.5 GB). With both sandboxes busy at the same
time (a Signal turn and a scheduled job: `cron.max_parallel_jobs: 1`), the unit hits `MemoryMax=` and the kernel kills
the largest process in the unit (a sandbox process; Hermes recovers by starting a new sandbox). Swap (1 GB) absorbs part
of this. I did **not** change the number: if the owner wants two full sandboxes, `MemoryMax=` must be about `2.5G`.
Memory events of the unit (`memory.events`: `max`, `oom_kill`) show it; the check of 8.4 reads them.

**Writable paths, every one bounded (H2).** Everything else is read-only (`ProtectSystem=strict`).

| Path | What | Bound |
|------|------|-------|
| `/var/lib/hermes-sandbox/data` | Podman store, volumes, image-load temp (`TMPDIR`), container logs | Loop-mounted ext4 file, 4 GB (below) |
| `/run/hermes-podman-rt` | run root, state, events file (`events_logfile_max_size = 1m`) | 64 MB tmpfs, private to the unit. 88 KB after 20 `exec`. |
| `/tmp`, `/var/tmp`, `/dev/shm` | scratch | 16 MB tmpfs each, private to the unit |
| container logs | `log_driver = "k8s-file"`, `log_size_max = 1 MiB` | 1 MiB per container, inside the store |
| `/home`, `/root`, `/opt` | hidden | empty read-only tmpfs (`/opt/data` bound read-only) |
| sandbox root | `--read-only` | none writable; `/workspace` and the `/tmp` family are tmpfs, charged to the sandbox memory |

The socket directory `/run/hermes-podman` is made by systemd, root-owned, and the user does not write there.

Limits inside a sandbox are proven by `memory.max`, `pids.max` and `cpu.max` **read inside a running sandbox** (section 4).
**`docker inspect` does not prove them** (3.4, item 3). Hermes cannot drop them silently when the wrapper works, and the
wrapper stops the unit when it does not. `docker_extra_args` also repeats them (3.4, item 2).

**Disk bound.** The storage is a **size-limited ext4 file system on a loop device**. The host disk is ext4 without
project quota, and the mapped uids would make user quotas unusable.

```
truncate -s 4G /var/lib/hermes-sandbox-store.img
mkfs.ext4 -q -m 0 -L hsstore /var/lib/hermes-sandbox-store.img
# fstab: /var/lib/hermes-sandbox-store.img /var/lib/hermes-sandbox/data ext4 loop,nodev,nosuid,nofail 0 2
install -d -o hermes-sandbox -g hermes-sandbox -m 700 /var/lib/hermes-sandbox/data/tmp   # after the mount
```

No `noexec`: the overlay layers hold the sandbox binaries. Measured with a 600 MB file system: Podman's overlay store,
an image load and a container run worked. A write of 900 MB to the container layer stopped at `562M used, 0 free`; the host
root file system did not change. Podman then logs errors about its database (`cannot rollback - no transaction is active`)
and the store needs cleanup. Procedure for S1: stop the unit, create the loop file again (`truncate`, `mkfs.ext4`) or `mkfs` it in place, mount it, start the unit, then load the image and create the scratch volume through the socket. Never run `podman` as the user by hand (5.3). The file is sparse; its worst
case is its size on the host disk. 4 GB holds the new image (0.5 to 1 GB) and room for a second version. The unit has
`RequiresMountsFor=` and **`AssertPathIsMountPoint=`**: when the file system is not mounted, the unit does not start,
and the store can never land on the root file system by mistake. The sandbox root is read-only and `/workspace` is RAM,
so a sandbox writes no disk except its log.

### 8.4 Recurring checks (`hermes-podman-check.service`, every minute; the heavy probe every hour)

Run as root, through the socket. Each failure logs at `crit` and exits 1 (loud, visible in `systemctl --failed`).

1. The firewall table exists and equals the file (8.2). The first action on a mismatch is to load the file again.
2. `volume inspect seshat_hermes_scratch` options equal `size=768m,mode=1777,type=tmpfs`; create the volume when missing.
3. **Canary (hourly, and after every unit start by the deploy script).** `run --rm --cpus 0.5 --memory 64m --pids-limit 32 IMAGE`
   with the probe form that Hermes uses: read `memory.max` (`67108864`), `pids.max` (`32`), `cpu.max` (`50000 100000`)
   and the interface list (`lo` only). Any other value fails the check.
4. The probe of 7.2 (`-v /:/host:ro`), with the root-owned list of paths that must be unreadable.
5. `memory.events` of the unit: report a rise of `oom_kill`. Count the `conmon` processes (section 9).

## 9. Leak of `conmon` processes (found during the spike)

Every `docker exec` (and every `podman --remote exec`) through the API leaves **two `conmon` processes**, about 1.8 MB
resident for the pair. A native `podman exec` leaves none. Measured:

| Test | conmon before | after |
|------|---------------|-------|
| 5 `docker exec` through the API | 17 | 27 |
| 5 native `podman exec` | 27 | 27 |
| `podman --remote exec` (libpod API), 5 times | 25 | 35 |
| Hermes `DockerEnvironment`: create + 2 `execute()` = 3 exec calls | 11 | 17 |
| (S1) 20 `docker exec` through the unit's socket, after a few earlier runs | not counted | 43 `conmon` in total |

So the leak is in the API, not in the hosting, and Hermes makes exactly one `exec` per command (3.2). The processes
survive the removal of the container and exit by themselves after about 280 s (tracked 10 pids: all alive at 270 s, none
at 285 s).

**Where they live (M4, measured in S1).** `/proc/<pid>/cgroup` of a leaked `conmon` reads
`/system.slice/hermes-podman.service/leaf`: the **leaf of the unit**, next to the API process, not in the sandbox cgroup.
They count against the unit's `TasksMax=` and `MemoryMax=`, and not against a sandbox. **Sizing:** one command a second
gives `2 x 280` = 560 tasks and about 0.5 GB. `TasksMax=6144` (8.3) leaves room for two sandboxes at 2048 pids plus this.
**Memory is the binding limit, not tasks:** at about 4 commands a second the leak alone fills 2 GB. A runaway loop of
commands therefore hits `MemoryMax=` of the unit and the kernel kills processes inside it, **not** other services.
Unknown: whether a newer Podman fixes it (trixie has 5.4.2). The cause (probably the exec session timer of the compat
and libpod servers) was not investigated further. Acceptance check A9 counts the processes after a burst.

## 10. Reboot, recovery and order (question 8, AC-7)

| Event | Behaviour | Source |
|-------|-----------|--------|
| Boot | `hermes-podman-netblock.service` (enabled) loads the rule; then `hermes-podman.socket` (`Before=docker.service`) listens and makes `/run/hermes-podman`. The service starts on the first connect. Docker restarts `hermes` (`unless-stopped`) after `docker.service`, and the directory bind (with `create_host_path: false`) finds the directory. Without it `hermes` does not start (fail closed). | design |
| Sandboxes after a reboot | Gone. Hermes recovers: `No such container` or `is not running` starts `_recreate_container` (`:1196-`, label-based reuse first). The scratch volume is a tmpfs: its files are gone, as in FRE-1839. | source |
| `systemctl restart hermes-podman.service` | **Every process of the unit dies, the sandboxes included** (measured: with a running sandbox and leaked `conmon` processes, the user had 1 process after the restart; the sandbox state read `exited`, exit 0). The API comes back on the next connect. `docker start` of the old sandbox worked and had the limits again (`memory.max` read the flag). The stop took 30 s with the default timeout and the stuck container (now `TimeoutStopSec=15`). In the first design the sandboxes survived. Hermes restarts or recreates a sandbox that "is not running" (same path as a reboot). | measured |
| `hermes-podman.socket` restart | Socket file replaced inside the same directory. The directory bind keeps working. | design; confirm in the build |
| Socket missing or Podman down | `docker version` fails: Hermes raises `EnvironmentConnectionError` ("Docker daemon is not responding") for the terminal tool only. The Signal channel stays up. | `:525-` |
| Store not mounted | `hermes-podman.service` does not start (`AssertPathIsMountPoint=`). Same effect. | design |
| Netblock table missing | The timer check loads it again within a minute and fails loudly (8.2). | design |

Runbook (README) additions: install (script), `DOCKER_HOST`, the prerequisites (directory gates, packages, network
rule), the checks of 8.4, recovery after a reboot, the entry of 8.1, and "if the sandbox start fails:
`systemctl status hermes-podman.service`, `nft list table inet hermes_sandbox_block`,
`mountpoint /var/lib/hermes-sandbox/data`, `test -S /run/hermes-podman/podman.sock`", and rollback. **Admin commands go
through the socket** (`DOCKER_HOST=unix:///run/hermes-podman/podman.sock docker ...` as root). Never run `podman` as the
user by hand.

## 11. Test safety (memory)

A large scratch write on this host, without swap and with little available memory, caused host-wide memory trouble
during the spike (details on the ticket). Rules for the build and for master:
- The probe that writes 768 MB (FRE-1839 AC-11b, and AC-3 here) runs only after `free -m` shows at least 4 GB available and
  nothing else heavy runs. With swap (option (a)) the host has more room, but the swap is not a reason to skip the check.
- The unit cap and `OOMScoreAdjust=500` mean that an overrun first kills processes inside the sandbox runtime.
- The build tests the design with small writes (under 64 MB) and the real limits; the full-size write is one manual
  check by master.

## 12. Acceptance criteria and checks

| AC | Check (build and post-deploy) | Evidence now |
|----|-------------------------------|--------------|
| AC-1 | `docker exec hermes-hermes-1 sh -c 'ls /var/run/docker.sock /run/docker.sock; docker info'`: the first fails; `docker info` shows a `Podman` rootless server; `docker inspect hermes-hermes-1` has no bind with `docker.sock`. Test `test_no_service_holds_the_docker_socket` (replaces `test_only_hermes_holds_the_docker_socket`, line 192). | Client in a container as uid 10001 with only the Podman directory: `/var/run/docker.sock` absent, server `5.4.2`, `name=rootless`. |
| AC-2 | Start a sandbox through Hermes. `ps -eo user,pid,args` on the host shows its processes owned by `hermes-sandbox`; `/proc/<pid>/uid_map` reads `0 48500 1`. | Measured (section 4). |
| AC-3 | The FRE-1839 checks AC-10, 11, 11b, 12, **plus `memory.max`, `pids.max` and `cpu.max` read inside a running sandbox** (not `inspect`), and the canary of 8.4. Run 11b after the memory check (section 11). | Section 4 (S1 values); the write at 64 MB. |
| AC-4 | Section 7.2 probes: `-v /:/host:ro`, `-v /opt/seshat:/s`, `-v /var/run/docker.sock:/d`, `--privileged`, `--pid host`, `--network host`, default network: nothing of Docker, no readable file of the list, no network. Needs the directory gates (7.2) and the rule (8.2). | Docker objects invisible and unreachable: measured. Network: measured with the rule. Files: the unit hides the repository root and the homes (measured); the gates are the control. |
| AC-5 | Master, live: a Signal message gets a reply that runs a command; a scheduled job runs in a sandbox. `docker ps` on the host shows no sandbox. | Not testable here. The same Hermes class ran create, command, reuse and removal through the socket. |
| AC-6 | `tests/scripts/test_hermes_signal.py`: replace the socket test; new tests below. `docker/hermes/check-bump.py`: new checks below. | Existing structure read: `PINNED_TOOLS`, `DELIVERY_SUBDIRS`, check 2 text "No Docker socket here". |
| AC-7 | README: install, units, `DOCKER_HOST`, reboot, recovery, rollback, probes. | Section 10. |
| Cond. 1 | `id hermes-sandbox`; `sudo -l -U`; groups; `docker ps` as the user. | Section 7.1. |
| Cond. 3 | Socket mode and owner; a container with the directory as uid 13, 65534 and root without caps; `hermes-signal` has no `/run/hermes-podman`. | Section 5.2. |
| Cond. 4 | Section 8.2 probe tables. | Measured. |
| Cond. 5 | Section 8.3. | Measured: `memory.max`, `pids.max`, `cpu.max` inside; unit tmpfs sizes; loop file system. |
| A9 | After 50 commands: `ps -u hermes-sandbox -o args= \| grep -c ^/usr/bin/conmon` stays below 150 and falls after 5 minutes. | Section 9. |

New and changed tests (all offline, in `tests/scripts/test_hermes_signal.py`):
- No compose service mounts `docker.sock` or `/var/run`; only `hermes` mounts `/run/hermes-podman`, with `create_host_path: false`, and sets `DOCKER_HOST` to that path.
- `docker_extra_args` holds `--cpus`, `--memory`, `--pids-limit` equal to `container_cpu`, `container_memory` and 2048.
- `docker_image` has a registry part (`docker.io/library/` or `localhost/`) and, for the registry form, the digest.
- Socket unit: `ExecStartPost` chown uid equals the `x-hermes-uid` anchor (10001); mode 0600; `Before=docker.service`; `Requires=` and `After=` on the netblock unit.
- Service unit: `User=hermes-sandbox`; `Delegate=cpu memory pids`; `ExecStart` runs the wrapper; **no `ExecStartPre` with `podman`**; no `ExecStop`;
  `ProtectProc=invisible`; `InaccessiblePaths` holds `/run/dbus`, `/run/systemd/resolve`, `/run/docker.sock`; `TemporaryFileSystem` for
  `/opt`, `/home`, `/root`, `/tmp`; `OOMScoreAdjust`, `MemoryMax`, `MemorySwapMax`, `TasksMax` set; `AssertPathIsMountPoint=`; no `ProcSubset=` and no `NoNewPrivileges=`.
- The wrapper starts with `set -eu` and contains the four steps (a seeded negative: a copy without `set -eu` fails the test).
- `containers.conf`: `cgroup_manager = "cgroupfs"`, `netns = "none"`.
- The nft file: names `skuid` with both the uid and the full subuid range, which equals the range in the install script; uses `reject`, not `drop`; a
  seeded negative (a rule with only the uid) fails the test. The netblock unit has no `ExecStop`, is `WantedBy=multi-user.target`.
- The install script is idempotent (dry-run mode that prints actions); it removes sandboxes when the fingerprint changes.

`check-bump.py` additions (it runs inside the image, offline):
- The set of read-only bind sources that `get_skills_directory_mount()` and `get_cache_directory_mounts()` return on an empty home equals the pinned list of 14. A new directory fails: a person adds it to the host (8.1).
- `find_docker()` returns `/usr/bin/docker` and the CLI major version is 26 (the compat API range of Podman is 1.24 to 1.41).
- The subcommand and flag set that `DockerEnvironment` builds equals the pinned list of 3.2 (run with a fake `HERMES_DOCKER_BINARY` that logs argv, as in this spike).

## 13. Build plan

1. **Prerequisites (master, before the build):** the directory gates and the file modes of 7.2 (done in part; the rest is on the ticket).
2. Add `docker/hermes/podman/`: `hermes-podman.socket`, `hermes-podman.service`, `hermes-podman-start`, `hermes-podman-netblock.service`,
   `net-block.nft`, `hermes-podman-check.service` and `.timer`, `containers.conf`, `storage.conf`, and `install-podman.sh` (idempotent, run
   by master with `sudo`): packages; user, subuid; root-owned home; `cron.deny`; the loop file and fstab; units (enable the netblock unit and
   the socket); `daemon-reload`; the image load through the socket; the scratch volume through the socket; disable the `netavark` units. No
   secret in any file. **Already done by the spike (undo nothing):** the user and subuid, the packages.
3. Edit `docker-compose.yml` (5.4) and `config.yaml`: `docker_image` (qualified; after the FRE-1839 image change merged, `localhost/seshat-hermes-sandbox:0.1`),
   `docker_extra_args: ["--read-only", "--cpus", "1", "--memory", "1024m", "--pids-limit", "2048"]`, and the comments about the socket (the "root on the host" paragraphs of `config.yaml`, the README "Where code runs", the compose comments).
4. Tests and `check-bump.py` as in section 12. Write the failing tests first.
5. README: the runbook (section 10, 8.1, 8.4), the host-side check commands, the memory rule (section 11), the rollback.
6. Deploy (master): install, load the image, start the socket, `docker compose -p hermes up -d hermes` (only `hermes` changes), run the section 12 probes
   (AC-1 to AC-4, then AC-3 11b after the memory check), then a live Signal turn and a job (AC-5).

Rollback: restore the compose volume line for `/var/run/docker.sock`, `unset DOCKER_HOST`, `docker tag` the image name, `up -d hermes`. Disable the check timer.

## 14. Risks and unknowns

| Risk | Status |
|------|--------|
| Readable host files | Closed by the directory gates, file modes and the recurring probe (7.2); the build must not start before the gates. |
| Silent loss of limits | Closed by the wrapper (fail closed), the repeated flags, and the checks that read values inside a sandbox. `inspect` is not a proof. |
| Network rule scope | Measured for TCP, one UDP query, IPv4 and `::1`. Unix sockets and ICMP are not covered. Inbound UDP to `--network host` is not blocked (7.3). |
| Rule missing at boot or after a manual stop | Netblock unit enabled and ordered; no `ExecStop`; timer check (8.2). |
| Conmon leak | Bounded by the unit caps (memory first); cause not found; a newer Podman might fix it. |
| Unit memory cap and two full sandboxes | Flagged for master (8.3). Number not changed. |
| Hermes upgrade adds a cache directory or a flag | Fail closed (start error). `check-bump.py` catches it first. |
| Full-size 768 MB test | Not run; one manual check by master (section 11). |
| `read_only: true` on the socket directory mount | Expected to allow `connect()`; confirm. |
| New subdirectory of `/opt/data` appears in the unit without a restart | Expected, not measured; confirm in the build (8.1). |
| Kernel user-namespace attack surface | Accepted, as for any rootless runtime. |
| Debian's Podman is 5.4.2 | Pinned by apt; add it to `config/third_party_inventory.yaml` and read the 5.4 release notes in the build. |
| Image digest pull | The user has no network: only `docker load` through the socket. The current `python@sha256` pin cannot be loaded with its name. Use the new image. |
| Disk | A full store breaks Podman's database until cleanup; bounded by the loop file. |
| The sandbox cannot reach the host `/tmp` (S1) | Intended. |
| Unknown: AC-5 (live turn), the reboot path, and the restart of the socket unit | Untested; master checks after the deploy. |

## 15. Changes from the first revision, and additions to S1

| Item | Change |
|------|--------|
| S1 as the review proposed | One system service, `User=hermes-sandbox`, `Delegate=`, `cgroup_manager=cgroupfs`, limits on the unit, no user manager. Adopted. |
| Added: start wrapper | Needed, or the sandbox limits are silently lost (3.4, item 3). |
| Added: `netns = "none"` | Needed for the Hermes probe (pasta fails in the unit). |
| Added: `XDG_DATA_HOME` store | Needed (`rootless_storage_path` of `storage.conf` did not take effect in the test). |
| Added: private tmpfs for the run directory | Instead of `RuntimeDirectory=` (host `/run`): the bound is explicit (64 MB). |
| Added: `/run/docker.sock`, `/run/containerd` inaccessible | The socket path was visible in the namespace. |
| Dropped: `ProcSubset=pid` | Breaks Podman. |
| Dropped: linger, `user@48500` drop-in, `Requires=user@48500.service`, `ExecStartPre` volume create, loop file at `~/.local/share/containers` | Replaced by S1 and the socket-side volume create. |
| Changed: `drop` to `reject`; no `ExecStop`; netblock enabled and ordered; timer check | M1, M2, H3. |
| Changed: memory | Option (a) only. `MemoryMax=2G`, `MemorySwapMax=1G`, `OOMScoreAdjust=500`. |

## 16. The build (phase 2): what changed and what was confirmed

Files: `docker/hermes/podman/` (units, wrapper, check script, rule file, configuration, `install-podman.sh`,
`uninstall-podman.sh`). The runbook is `docker/hermes/README.md`, "Podman sandbox runtime".

| Item | Result |
|------|--------|
| Memory | `MemoryMax=2560M` (master, with the 4 GB swap file). `systemctl show` reads 2684354560. |
| `XDG_CONFIG_HOME` | Added: `/run/hermes-podman-rt/config` (the private tmpfs). Podman needs a config directory that its user owns, and the root-owned home gave `path ... exists and it is not owned by the current user`. `CONTAINERS_CONF` makes Podman ignore files there. |
| `InaccessiblePaths=` | Entries have a leading `-`: the unit starts when a path is missing. |
| Image | The pinned `python@sha256:` name cannot be looked up after a load. The build tags the Docker image with `localhost/seshat-hermes-sandbox:python-3.13-slim-trixie-<12 hex of the digest>`, loads that tag, and `terminal.docker_image` is that exact string. (FRE-1843: the tag is now `...:python-3.13-sci-<12 hex of the hash of the build inputs of docker/hermes/sandbox>`, and the install script builds the image when Docker lacks it.) `Reusing container` appears in the Hermes log (real `DockerEnvironment`, second create with the same task id). |
| Scratch volume check | `volume inspect` prints the options as a map. The check compares `o`, `type` and `device` with `--format '{{index .Options "o"}}'`; a text match on `type=tmpfs` does not work (the map prints `type:tmpfs`). |
| Timers | Two: a minute timer (`fast`) and an hour timer (`full`: canary and readable-file probe). The readable-file probe tests the real file modes as the sandbox uid and as a subuid on the host (`setpriv`), and also through a container with `-v /:/host:ro`. The second alone proves nothing for the unit's hidden paths, which the namespace hides anyway. |
| `read_only: true` on the directory mount | Confirmed: `connect()` works from a container that mounts `/run/hermes-podman` read-only as uid 10001. |
| New subdirectory of `/opt/data` | Confirmed: a directory created on the host after the API started is visible to the next sandbox without a restart. |
| Restart of `hermes-podman.socket` | **A restart while the API runs fails** (`Socket service hermes-podman.service already active, refusing`) and leaves the socket unit inactive. Stop the service first, then restart the socket. A running client container with the directory mounted keeps working after the socket file is replaced (measured). |
| Admin `stop` of the netblock unit | The rule stays (no `ExecStop`). The socket and the API stop with it (`Requires=`) and do not start again by themselves. The minute check starts the socket unit once when the API does not answer. |
| Two restarts in a row of the service | Both work (the wrapper uses `mkdir -p`; systemd removes the empty cgroup at stop). |
| `docker exec` leak | 50 exec calls: 117 `conmon` processes (below the 150 of A9). Still 118 at 247 s; 0 at the next check at 488 s (a poll every 10 s). So the processes live longer than the 280 s of section 9 in this setup, but all of them end. |
| Admin client | The scripts and the runbook use `podman --remote --url unix:///run/hermes-podman/podman.sock` (one client for `load`, `volume`, `ps`, `exec`). The host Docker 29 client with `DOCKER_HOST` also answers (`version`, `ps`: measured), and the CLI in the Hermes image is 26.1.5. |
| `inspect` of a sandbox | `CapAdd=[]` and `CapDrop` = the six default capabilities that Hermes does not add back (CHOWN, DAC_OVERRIDE, FOWNER, SETUID, SETGID stay). Env names gain `container`, `HOME`, `HOSTNAME`. |
| Review of the build | The install script makes the user with `useradd --system` and holds exactly one subuid and one subgid range, equal to the nft set (a second range from `useradd` would map ids outside the rule). The install script and the minute check both assert this from `/etc/subuid`, `/etc/subgid` and the nft file. Root writes nothing below the store root: the user owns it, and a root `install -d` follows a planted link (measured). `check-bump.py` builds `DockerEnvironment` from the real `config.yaml` and covers the failed limit probe, the reuse path and the stop and remove calls. |
