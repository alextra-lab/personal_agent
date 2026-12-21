# Docker disk hygiene

> **Ticket:** FRE-1880. **Pinned:** Docker 29.10.2 (the version on the VPS when this guide was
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
