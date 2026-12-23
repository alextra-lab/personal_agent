# Rust repo: how to work here

You build one Rust program. It is a Cargo project with its own tests. Seshat checks it before it accepts it, and it runs the check with no network. Write the program so that it passes that check.

## Layout

- `Cargo.toml` and `Cargo.lock`: the project and its lock. Commit both. Cargo creates and changes the lock when you build, and when you run `cargo add`.
- `src/main.rs`: the command line. `src/lib.rs`: the logic, so that the tests can call it. A program with several commands has more files in `src/bin/`.
- `tests/`: integration tests, if you want them. Unit tests go in `#[cfg(test)]` modules.
- Rename the template. Change `[package] name` in `Cargo.toml`, and the `use program::...` lines in `src/main.rs` and in the tests, together, so that they fit what you build. The library name is the package name, with `_` for `-`.

## Rules

- Every command of the program (each `[[bin]]`, and `src/main.rs`) must exit with status 0 when it is called with `--help`, within 10 seconds, with no input and no network.
- Use only crates from crates.io, with a version number. Do not use a git source, a path dependency, another registry, `[patch]` or `[replace]`. The check fails on each of them.
- Commit `Cargo.lock`. The check builds with `--locked`, so a lock that does not fit `Cargo.toml` fails.
- Seshat ignores `.cargo/config.toml`, `rust-toolchain.toml` and every `[build]` setting of the repo. A build script (`build.rs`) runs with no network, so it cannot download anything.
- The image has no OpenSSL and no C++ compiler. Use crates that need only Rust and a plain C compiler. For HTTPS use `rustls` (for example `reqwest` with its default features), not `native-tls`.
- Prefer few and small dependencies. A job has 6 GiB of memory, 3 CPUs, and 5 GiB of disk for `target/` and the crates. Do not commit `target/`, a vendored folder or a symlink. `.gitignore` lists them.
- Commit your work on the current branch. Do not create, rename or delete branches. Seshat takes only this branch.
- The network reaches only crates.io (`index.crates.io` and `static.crates.io`), through the proxy that is already set. Cargo reads the proxy from the environment.
- The compiler is the one that the image holds. Do not run `rustup`: it is not installed.

## The tests and the validation (required)

Write tests and a validation that fit what you build, and run them before you end. A repo where no test passes fails the check.

- Keep at least one test that runs the program's real logic and asserts its result. The three tests of the template only show the form: replace them with tests of your logic.
- A validation shows that the program does what the task asks: run the program on a small real input, and assert its output. Write that as a test too, with a `tests/` file that calls `run` (or the function that holds the logic).
- The tests do not use the network, and they do not write inside the repo (the check mounts the repo read-only). Use `std::env::temp_dir()` for files.

## Run it the way the check runs it

`CARGO_HOME`, `CARGO_TARGET_DIR` and `TMPDIR` already point into `/build`, outside the repo. Each step below must end with status 0:

```sh
cargo build --all-targets                       # 1. build, with the tests and the examples
cargo test                                      # 2. the tests: at least one must pass, none may fail
cargo clippy --all-targets -- -D warnings       # 3. clippy: a warning is an error
cargo run -- --help                             # 4. the program, with --help
```

What the check does, exactly:

1. **Fetch.** It reads only `Cargo.lock`, and downloads each crate with its SHA-256 from the lock. The crates come from crates.io and nowhere else.
2. **Build.** `cargo build --all-targets --locked --offline` on the vendored crates, with no network.
3. **Run.** Each program of the workspace with `--help`. Exit status 0 passes. A repo with no program passes this step.
4. **Test.** `cargo test`. At least one test must pass, and none may fail.
5. **Clippy.** `cargo clippy --all-targets -- -D warnings`. Every warning of the compiler is an error here too: an unused function or import fails the check.
