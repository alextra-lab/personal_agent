# Seshat Python Sandbox

Docker image used by the `run_python` primitive tool to execute untrusted Python
scripts in a hardened, isolated environment.

## Image

`seshat-sandbox-python:0.2`

## Build

```bash
make sandbox-build
# or
docker build -t seshat-sandbox-python:0.2 docker/sandbox/ -f docker/sandbox/Dockerfile.python
```

## Pre-installed libraries

`requests`, `httpx`, `pandas`, `numpy`, `pyyaml`

## Node.js (FRE-1875)

The image holds the Node.js LTS `node` binary (no npm), so `run_python` can run a JavaScript
test (`node --test`, or `node file.js`) on `/workspace`. The Dockerfile checks the SHA-256 of the
official tarball. The image tag changed from `0.1` to `0.2` with it. A gateway that still names
`0.1` in `AGENT_SANDBOX_IMAGE` has no Node.js.

## Security model

- Runs as non-root user `appuser` (uid/gid 1000)
- Read-only root filesystem (`--read-only`)
- `/tmp` mounted as `tmpfs` (64 MB, rw) for temporary files
- `/sandbox` bind-mounted from per-trace host scratch dir (rw)
- No network access by default (`--network=none`); `network=True` uses `cloud-sim`
- All Linux capabilities dropped (`--cap-drop=ALL`)
- No privilege escalation (`--security-opt=no-new-privileges`)
