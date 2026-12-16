# Seshat Python Sandbox

Docker image used by the `run_python` primitive tool to execute untrusted Python
scripts in a hardened, isolated environment.

## Image

`seshat-sandbox-python:0.3`

## Build

```bash
make sandbox-build
# or
docker build -t seshat-sandbox-python:0.3 docker/sandbox/ -f docker/sandbox/Dockerfile.python
```

## Pre-installed libraries

`requests`, `httpx`, `pandas`, `numpy`, `pyyaml`, `psutil`, and `pytest` (pinned, FRE-1867; the version is
in the Dockerfile and in `config/third_party_inventory.yaml`, id `sandbox-pytest`).

## Node.js (FRE-1875)

The image holds the Node.js LTS `node` binary (no npm), so `run_python` can run a JavaScript
test (`node --test`, or `node file.js`) on `/workspace`. The Dockerfile checks the SHA-256 of the
official tarball. The image tag changed from `0.1` to `0.2` with it. A gateway that still names
`0.1` in `AGENT_SANDBOX_IMAGE` has no Node.js.

## Image tag 0.3 (FRE-1866, FRE-1867)

The entrypoint is `python -P -c`. The `-P` flag keeps the working directory off `sys.path`, so a
module that a run without network wrote to `/sandbox` cannot run inside a later run with network
(that run asks the user, and its card shows only its own script). `-P` applies to the entrypoint
interpreter only. A child process that a script starts, such as `python -m pytest` or
`python -m unittest discover` with `cwd='/workspace'`, runs as before, in a run without network. A run
with network also gets `PYTHONSAFEPATH=1` (set by `sandbox.py`, not by the image), so a child Python process
ignores `/sandbox` too. That run has no `/workspace`, so no test command is affected. (A `pytest` child
still collects a `conftest.py` in its own directory, as pytest does for any directory; the card shows that
call.) The tag moved from `0.2`
to `0.3` with this and with `pytest`, so a gateway cannot reuse the old image by accident. After
a rebuild, a gateway that still names `0.2` in `AGENT_SANDBOX_IMAGE` runs the old image.

## Security model

- Runs as non-root user `appuser` (uid/gid 1000)
- Read-only root filesystem (`--read-only`)
- `/tmp` mounted as `tmpfs` (64 MB, rw) for temporary files
- `/sandbox` bind-mounted from per-trace host scratch dir (rw)
- No network access by default (`--network=none`); `network=True` uses `cloud-sim`
- All Linux capabilities dropped (`--cap-drop=ALL`)
- No privilege escalation (`--security-opt=no-new-privileges`)
