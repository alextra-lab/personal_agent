# Docker disk hygiene

> **Tickets:** FRE-1880, FRE-1987. **Pinned:** Docker 29.10.2 (the version on the VPS when this guide was
> written; the `builder prune` options below come from its `--help`).

The VPS disk holds the Docker data (`/var/lib/docker`, the largest part), the home directory, and the
volumes of the stack. The gateway raises `lifecycle_disk_alert` when free space gets low. This guide
says what the weekly job removes, what it never removes, and how to check it.

## The weekly job

| Part | Where |
|---|---|
| Unit | `infrastructure/systemd/seshat-docker-prune.service` (oneshot) |
| Timer | `infrastructure/systemd/seshat-docker-prune.timer` (Sundays, 03:00 UTC, `Persistent=true`) |
| Script | `scripts/docker-build-cache-prune.sh` |

The script runs one prune: `docker builder prune -a -f --filter until=168h`. It removes build
cache that no build used for 7 days. It logs the free space before and after, and the difference:

```
<UTC time> docker-build-cache-prune: free before: 26.0 GiB (27917287424 bytes), 87% used
<prune output>
<UTC time> docker-build-cache-prune: free after: 31.0 GiB (33285996544 bytes), 85% used
<UTC time> docker-build-cache-prune: reclaimed 5.0 GiB
```

If the prune fails, the script still logs the free space after it, and it exits with the exit code of
Docker. The unit then shows as failed.

### Install and check

The install needs `sudo`. Master does it, not a worker.

```bash
# from /opt/seshat on the host, after the merge
sudo install -m 644 infrastructure/systemd/seshat-docker-prune.service /etc/systemd/system/
sudo install -m 644 infrastructure/systemd/seshat-docker-prune.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now seshat-docker-prune.timer   # no change if it is already enabled
sudo systemctl start seshat-docker-prune.service        # the first run, on demand

systemctl list-timers seshat-docker-prune               # next and last run
journalctl -u seshat-docker-prune.service -n 40 --no-pager
```

### What a run removes

`docker builder prune` without `-a` keeps the internal and frontend records of BuildKit.
`-a` (`--all`: "Include internal/frontend images") removes them too. The job runs with `-a`, as the
unit did before FRE-1880: its runs on 2026-12-13 and 2026-12-20 freed 12.7 GB and 2.4 GB. In this
command `-a` reaches build cache only. It does not reach tagged images (`docker image prune -a` would,
and the job never runs it).

## The hourly disk warning (FRE-1987)

Elasticsearch places no new index above 90 percent used (the high watermark). A day with many deploys
took the disk from 84 to 91 percent, and nobody got a warning. Now a timer checks the disk each hour.

| Part | Where |
|---|---|
| Unit | `infrastructure/systemd/seshat-disk-check.service` (oneshot, user `debian`) |
| Timer | `infrastructure/systemd/seshat-disk-check.timer` (every hour at minute 17, `Persistent=true`) |
| Script | `scripts/disk-space-check.sh` |

At or below 85 percent used, the script runs one `df` and stops. Above it, the script sends ONE push to the
owner's phone, at most one for each UTC day. The text says how full the disk is, and names the parts that are
safe to remove, largest first: Docker build cache, unused images, merged worktrees. It removes nothing. The
"unused images" figure comes from `docker system df`. It includes the sandbox images and the rollback images,
so remove images only as this guide says below.

The push uses the channel that the backup job already has (FRE-1881): the unit loads
`/etc/seshat-backup/ntfy.env` (root-only; systemd reads it before it drops to the unit user). The URL goes to
`curl` on standard input, never into argv or a log. A successful push writes the day into
`/var/lib/seshat-disk-check/last-alert-date`. A failed push leaves no marker, the unit fails, and the next
hourly run tries again.

## Rollback images (FRE-1987)

Each deploy leaves a rollback image, tagged by hand as `<name>:rollback-<yyyymmdd><letter>`. The script
`scripts/docker-rollback-prune.sh` keeps the two newest tags of each image name (the order of the tag name, not
the creation date of the image) and runs `docker rmi <name>:<tag>` for the older ones. It never touches a tag
that is not in this form, an image that a container uses (running or stopped), or a volume.
`make rebuild` and `make rebuild-pwa` call it at the end and ignore its exit code, so a failed prune never
fails a deploy. To see what it would remove:

```bash
scripts/docker-rollback-prune.sh --dry-run
```

The tests are `tests/scripts/test_disk_space_check.py` and `tests/scripts/test_docker_rollback_prune.py`.

### Install the warning (master, after the merge)

```bash
# from /opt/seshat on the host; /etc/seshat-backup/ntfy.env must exist (the backup install writes it)
sudo install -m 644 infrastructure/systemd/seshat-disk-check.service /etc/systemd/system/
sudo install -m 644 infrastructure/systemd/seshat-disk-check.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now seshat-disk-check.timer
sudo systemctl start seshat-disk-check.service          # a first run; it prints "N% used", and sends nothing below 85
journalctl -u seshat-disk-check.service -n 20 --no-pager
systemctl list-timers seshat-disk-check
```

To prove the push once, run it with a low limit and a throwaway state folder (this sends one real push):
`sudo systemd-run --wait -p User=debian -p EnvironmentFile=/etc/seshat-backup/ntfy.env -E DISK_CHECK_LIMIT_PCT=0 -E DISK_CHECK_STATE_DIR=/tmp/disk-check-probe /opt/seshat/scripts/disk-space-check.sh`

## What the job never does

It never runs `docker image prune` (with or without `-a`), `docker system prune`, `docker volume prune`, or a prune of
containers or networks. A test (`tests/scripts/test_docker_build_cache_prune.py`) fails if the script
or a unit file contains one of them.

The reason is that Docker counts an image as unused when no container exists for it, and these images
are unused most of the time, but needed:

- `seshat-sandbox-python:*`: the `run_python` tool starts a container on demand. The setting
  `sandbox_image` names the tag in use.
- The Hermes sandbox image `localhost/seshat-hermes-sandbox:*`: Hermes starts it for each sandbox
  (`docker/hermes/config.yaml`, `terminal.docker_image`).
- `seshat-gateway:latest`: the eval compose file uses it (`docker-compose.eval.yml`).
- The previous build of a service: the only rollback target after a deploy.

A volume prune would remove the data of a stopped stack (the eval and the test databases).

## Remove an image by hand

Only master removes an image, one tag at a time, after a read-only check:

```bash
docker images --format '{{.ID}}\t{{.Repository}}:{{.Tag}}\t{{.Size}}' | sort -k2
docker ps -a --format '{{.Names}}\t{{.Image}}\t{{.Status}}'      # a stopped container still holds its image
docker rmi <repository>:<tag>                                     # one tag; Docker refuses a tag in use
```

The per-image sizes share layers. Their sum is larger than the space that a removal frees. Use
`docker system df` (the `RECLAIMABLE` column) for the real figure.
