# systemd unit files

Persistent copies of `/etc/systemd/system/` unit files used on the VPS, so
they can be re-installed on a fresh host without re-deriving them.

## Install

```bash
# from /opt/seshat on the target host
sudo install -m 644 infrastructure/systemd/seshat-soak.service /etc/systemd/system/
sudo install -m 644 infrastructure/systemd/seshat-soak.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now seshat-soak.timer
```

The same steps install any other pair in this directory. Replace `seshat-soak` with the unit name,
for example `seshat-docker-prune`.

## Inspect

```bash
systemctl list-timers seshat-soak              # next/last fire times
systemctl status seshat-soak.timer             # timer state
journalctl -fu seshat-soak.service             # follow service logs
ls -la telemetry/soak/                         # dated output files
```

## Units

| Unit | Purpose | Schedule |
|---|---|---|
| `seshat-soak.service` + `.timer` | FRE-380 Stage 1 daily soak measurement | 09:00 UTC daily |
| `seshat-docker-prune.service` + `.timer` | Removes Docker build cache older than one week, and logs the free disk space before and after (FRE-1880; `scripts/docker-build-cache-prune.sh`, guide: `docs/guides/DOCKER_DISK_HYGIENE.md`) | 03:00 UTC Sundays |
| `seshat-nightly-tests.service` + `.timer` | FRE-1156 nightly run of the integration tests that need only the test databases, in its own clone of `main`; one push to the owner's phone when something is wrong (`scripts/nightly_integration_tests.py`, list: `tests/integration_coverage.toml`, notes: `tests/CLAUDE.md`) | 04:00 UTC daily |
| `seshat-disk-check.service` + `.timer` | Checks the free space of `/`; one push to the owner's phone above 85 percent used, at most one a day (FRE-1987; `scripts/disk-space-check.sh`, guide: `docs/guides/DOCKER_DISK_HYGIENE.md`) | every hour, minute 17 |
| `seshat-fx-age-check.service` + `.timer` | Checks the age of the EUR to USD rate in `config/fx/eur_usd.yaml`; one push to the owner's phone when its month ended more than 45 days ago, at most one a week (FRE-1927; `scripts/fx/eur-usd-age-check.sh`; the update: `scripts/fx/update_eur_usd.py`) | every day, 08:11 UTC |
| `infrastructure/backup/seshat-backup.service` + `.timer` | FRE-1881 nightly backup of Postgres, Elasticsearch and Neo4j (own folder; installer and guide: `docs/guides/SESHAT_BACKUP.md`) | 01:30 UTC daily |
| `infrastructure/backup/seshat-backup-restore-check.service` + `.timer` | FRE-1881 monthly restore check into the test stack | 06:00 UTC on the 5th |

## Adding a new timer

1. Copy an existing pair, rename to `<job>.service` / `<job>.timer`
2. Edit `ExecStart=` (service) and `OnCalendar=` (timer)
3. `sudo install -m 644 …` both into `/etc/systemd/system/`
4. `sudo systemctl daemon-reload && sudo systemctl enable --now <job>.timer`

## Removing

```bash
sudo systemctl disable --now <job>.timer
sudo rm /etc/systemd/system/<job>.{service,timer}
sudo systemctl daemon-reload
```
