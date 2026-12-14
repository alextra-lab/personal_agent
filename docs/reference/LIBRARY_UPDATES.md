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
asks the upstreams for newer releases and new advisories, and writes the job summary and one issue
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

## Limits to know

- Dependabot does not support security updates for the `docker` and `docker-compose` ecosystems.
  The entries in `.github/dependabot.yml` open no pull request today. The weekly report is the
  watch for images.
- A digest pin means that a rebuild never brings an unreviewed image. It also means that nobody
  moves the image unless a person does. The weekly report shows the gap.
- Debian packages that a Dockerfile installs with `apt-get` float with the base image digest.
