# Python repo: how to work here

You build one Python program. It is a `uv` project with its own tests. Seshat checks it before it accepts it, and it runs the check with no network and nothing installed. Write the program so that it passes that check.

## Layout

- `pyproject.toml` and `uv.lock`: the project and its lock. Commit both. Create or change the lock with `uv lock` or `uv add`.
- `src/<package>/`: the code. A folder with an `__init__.py`.
- `tests/`: the tests.
- Rename the template. Change `[project] name`, the folder `src/program`, the `[project.scripts]` entry and the import in the tests together, so that they fit what you build.

## Rules

- Declare every command of the program in `[project.scripts]`. Each one must exit with status 0 when it is called with `--help`.
- `pytest` is a locked development dependency (`[dependency-groups] dev`). Do not remove it.
- Seshat installs only the locked **wheels** from PyPI, with `--no-build`. So each dependency in `uv.lock` must come from PyPI and must have a wheel. Do not use a source-only package, a URL, a git source or a path dependency, and do not rely on `[tool.uv]` settings: Seshat ignores them.
- Commit your work on the current branch. Do not create, rename or delete branches. Seshat takes only this branch.
- Do not commit a virtual environment, a cache, a symlink or a submodule. `.gitignore` lists the usual ones.
- The network reaches only PyPI (`pypi.org` and `files.pythonhosted.org`), through the proxy that is already set. Python is the one that the image holds. `uv` does not download another.

## The tests and the validation (required)

Write tests and a validation that fit what you build, and run them before you end. A repo with no test fails the check.

- `tests/` holds at least one `pytest` test that runs the program's real logic and asserts its result. A test that only imports the package is not enough. Use `tmp_path` for files.
- A validation shows that the program does what the task asks: run it on a small real input, and assert its output. Write that as a test too.
- The tests do not use the network.
- **No install.** The package is not installed when Seshat checks it. So a test must not start a console script by name (`subprocess.run(["program", ...])`), and must not read the installed package metadata (`importlib.metadata.version("program")`). Import the code, call `main([...])` directly, or run `sys.executable -m <package>`. Keep the version in `__version__`.

## Run it the way the check runs it

Set up once. This installs the locked dependencies and not the project:

```sh
uv sync --frozen --no-install-project --no-install-workspace --no-build --no-config
```

Then the three steps of the check:

```sh
# 1. Import. The source folder is `src/` (or the repo root when there is no `src/`).
PYTHONPATH=src .venv/bin/python -c "import program, program.cli"

# 2. Each entry point, with --help, must exit with 0.
PYTHONPATH=src .venv/bin/python -c "import sys; from program.cli import main; sys.argv = ['program', '--help']; sys.exit(main())"

# 3. The tests. At least one must run, and all must pass.
PYTHONPATH=src .venv/bin/python -m pytest
```

What the check does, exactly:

1. **Import.** It reads `[project.scripts]`, puts the source folder on `PYTHONPATH`, and imports every package (each folder with an `__init__.py` directly in the source folder, except `tests`) and the module of every entry point. An entry point must name a function that exists.
2. **Entry points.** It calls each entry point as a console script does (`sys.exit(main())`) with `--help`, in its own process. Exit status 0 passes.
3. **Tests.** It runs `pytest` of the locked environment. The repo is read-only, so a test must not write inside it.
