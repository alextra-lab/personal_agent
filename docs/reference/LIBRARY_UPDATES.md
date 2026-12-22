# Library updates: how the repository watches third-party components (FRE-1809)

The owner directive: follow the functionality and security recommendations of every library that
the project uses.

## What covers what

| Component | Pinned in | Watched by |
|---|---|---|
| Python libraries | `uv.lock` | Dependabot security updates; `lock-audit` job in CI |
| npm libraries | `seshat-pwa/package-lock.json`, `e2e/artifact-lib/package-lock.json` | Dependabot security updates; `lock-audit` job in CI |
| Container images, Dockerfile version arguments, packages that a Dockerfile installs, GitHub Actions, CI tools | the compose files, Dockerfiles and workflows | `config/third_party_inventory.yaml` and the weekly report |
| Artifact toolkit libraries (`/lib/`) | `config/artifact_lib_manifest.json` | the inventory points at the manifest |
| SearXNG image, llama.cpp build | outside the repository | the inventory lists them as "not in the repo" |

## The inventory

`config/third_party_inventory.yaml` lists every component that no lock file covers.
`tests/scripts/test_third_party_inventory.py` compares it with the files, in both directions:

- An image, a version argument (`*_VERSION`), an installed package or an action that a file names
  and the inventory does not list fails the test.
- An inventory entry that no file names fails the test.
- A third-party image needs a version tag (not `latest`) and a `@sha256:` digest.
- Each GitHub Action needs a full commit SHA, with the tag in a comment.

Images that the repository builds itself (`seshat-*`) are not third-party. The eval compose files
tag the gateway image `latest`. The test names those two uses.

## Move a version

1. Read the release notes between the old and the new version. Look for breaking changes and
   security fixes.
2. Change the tag and the digest together in the file. Read the digest with
   `docker buildx imagetools inspect <image>:<tag>`.
3. Change `version` in the inventory.
4. Record the breaking changes and the security fixes on the ticket.

## CI: lock-file audit

The `lock-audit` job runs `scripts/check_lock_advisories.py`. It fails on a high or critical npm
advisory that has a fix. `pip-audit` reports no severity, so for Python it fails on any advisory
that has a fixed version. An advisory that the owner decides to carry goes in
`config/lock_audit_ignore.yaml`, with id, reason, date and decision.
The same rule covers the hash-pinned wheels of the Hermes sandbox image
(`docker/hermes/sandbox/requirements-sandbox.txt`, FRE-1843): the script runs `pip-audit` on that file too, and an
empty report is an error, not a pass. A new pinned requirements file goes in `DEFAULT_REQUIREMENTS` of the script.

## Weekly report

`.github/workflows/dependency-report.yml` runs each Monday and by hand. It reads the inventory,
asks the upstreams for newer releases and for advisories, and writes the job summary and one issue
("Library watch: weekly report"). It changes no file. It uses the default `GITHUB_TOKEN` with
`contents: read` and `issues: write`. The issue body is the full list of what is behind. The issue
body keeps the ids of the findings in a hidden comment. The job comments on the issue, and reopens
it if you closed it, only for a finding that the last report did not list. A pin that stays behind
stays in the body and notifies nobody again. A check that finds no release on the track is a failed
check in the report, and not "up to date". Local dry run (add `--previous-body-file <last report>`
to count only the new findings):

```bash
GITHUB_TOKEN=<token> uv run python -m scripts.dependency_report
```

**Advisories (FRE-1939).** The audit databases lag behind the advisories that a project publishes in
its own repository. So the report reads the repository advisories of each inventory component that has a
GitHub upstream, and of the direct runtime dependencies of the gateway (`pyproject.toml` with the
versions in `uv.lock`) and of the PWA (`seshat-pwa/package.json` with its lock file). It finds the
repository of a package in the npm or PyPI data of the locked version, and reads each repository
once. A full run makes about 110 GitHub calls and 70 registry calls. The default `GITHUB_TOKEN`
allows 1000 GitHub calls an hour, and a run without a token (60 an hour) does not finish.
Rules:

- The report compares the pinned version with the affected range of each advisory, at any age. It
  drops an advisory whose range excludes the pin. A pin equal to the fixed version is not affected.
- A range that the script cannot read, a pin that is not a version number, and a range that covers a
  pin above the listed fix go in "Advisories to check by hand". The report never drops them.
- A release read that finds nothing falls back to the git tags (a project can publish tags and no
  releases).
- A read that failed shows in "Checks that failed" as "not read". It never shows as "nothing found".
- Text from an advisory or a tag goes into the issue as inline code, or as a restricted token. A
  mention or a link in it does not notify anybody.
- A repository with more than 100 published advisories: only the newest 100 are read.
- **Several fix lines.** An entry that lists several fixed versions (`6.2.20, 7.2.11, 7.4.6`), one of
  them on the release line of the pin (same major and minor) and at or below the pin, excludes the pin.
  The report drops it. That is exact.
- **Probably old.** An advisory that was published before the release date of the pinned version is
  "probably old" when its range has no readable upper bound, or its fix is missing or is not a version, or
  a fix on the line of the pin is at or below the pin. The report prints one count for each component
  (`Probably old advisories`), not a row. The ids stay in the hidden list as `old:<component>:<id>`.
  An old advisory is never new, so it notifies nobody. An advisory published after the pinned release is
  never old: it stays a row, also when its range is unreadable. The release date is the commit date of the
  tag of the pin (one call, only for a component that has an advisory to judge) or, for PyPI, the upload
  date. When the date is unknown, nothing is old.
- **Platform.** A title that says Windows or macOS adds that word to the note of the row. The row stays.
- **The notification.** The comment names at most ten new advisories of the main table with the severity
  high or critical, and counts the rest (more new advisories, newer releases, advisories to check by
  hand). The run after that lists only the ids that the last report did not list, so a pin that stays
  behind adds nothing and notifies nobody.

## Limits to know

- Dependabot does not support security updates for the `docker` and `docker-compose` ecosystems.
  The entries in `.github/dependabot.yml` open no pull request today. The weekly report is the
  watch for images.
- A digest pin means that a rebuild never brings an unreviewed image. It also means that nobody
  moves the image unless a person does. The weekly report shows the gap.
- Debian packages that a Dockerfile installs with `apt-get` float with the base image digest.
