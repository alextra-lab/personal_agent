# Go repo: how to work here

You build one Go program. It is a Go module with its own tests. Seshat checks it before it accepts it, and it runs the check with no network. Write the program so that it passes that check.

Seshat builds the program twice, for two systems: Linux on x86-64 (the check runs this one) and macOS on Apple silicon (arm64). The owner gets both files.

## Layout

- `go.mod` and `go.sum`: the module and the checksums of its dependencies. Commit both. Go creates and changes them when you run `go get` and `go mod tidy`. A program with no dependency has no `go.sum`.
- `main.go`: the command line. `program.go`: the logic, so that the tests can call it. A program with several commands has one `main` package for each in `cmd/<name>/`.
- `*_test.go`: the tests, next to the code that they test.
- Rename the template. Change the module name in `go.mod` to fit what you build, for example `module wordcount`. The program file is named after the last element of the module path (`wordcount`), and so is the download. A major-version element (`/v2`) does not count. Use letters, digits, `-` and `_` only.

## Rules

- Every command of the program (each `main` package) must exit with status 0 when it is called with `--help`, within 10 seconds, with no input and no network. The standard `flag` package does this.
- The owner gets the program that has the name of the module, which is the last element of the module path. If a repo has more than one `main` package, only the one with that name is offered. A repo with no such program is a library: it passes the check and has no download.
- Use only modules that `proxy.golang.org` serves, with a version number. Do not use a `replace` line that points to a folder, a `vendor/` folder or a `go.work` file. The check fetches only `go.mod` and `go.sum`, and it ignores `vendor/`.
- Commit `go.sum`. The check builds with `-mod=readonly`, so a missing line of `go.sum` fails the build.
- Do not use cgo. The image has no C compiler, and `CGO_ENABLED=0` is set. A file that imports `"C"` is left out of the build. Use pure Go modules (for example `modernc.org/sqlite`, not `mattn/go-sqlite3`).
- Write portable code. The same source is built with `GOOS=darwin GOARCH=arm64` for the Mac. A file with Linux-only calls (for example `syscall.Epoll...`) needs a build tag and a Mac version, or the Mac build fails and so does the check. Run the Mac build yourself before you end (see below).
- Seshat ignores the `GOFLAGS`, `GOWORK` and `go env -w` settings of the repo. `go generate` is never run: commit the files that it makes.
- The `go` line of `go.mod` must not be newer than the Go of the image. Do not add a `toolchain` line: Go never downloads a toolchain here.
- Prefer few and small dependencies. A job has 3 GiB of memory, 2 CPUs, and 2 GiB of disk for the build cache and the modules. Do not commit a built program, a `vendor/` folder or a symlink. `.gitignore` lists them.
- Commit your work on the current branch. Do not create, rename or delete branches. Seshat takes only this branch.
- The network reaches only `proxy.golang.org` and `sum.golang.org`, through the proxy that is already set. A module that Go would fetch from another host (a `direct` fetch from GitHub) fails.

## The tests and the validation (required)

Write tests and a validation that fit what you build, and run them before you end. A repo where no test passes fails the check.

- Keep at least one test that runs the program's real logic and asserts its result. The three tests of the template only show the form: replace them with tests of your logic.
- A validation shows that the program does what the task asks: run the program on a small real input, and assert its output. Write that as a test too, with a `_test.go` file that calls `run` (or the function that holds the logic).
- The tests do not use the network, and they do not write inside the repo (the check mounts the repo read-only). Use `t.TempDir()` for files.
- The check runs the tests with `-count=1`. A test that depends on the time of day, on a random seed that you did not fix, or on the order of a map fails sometimes. Make it deterministic.

## Run it the way the check runs it

`GOPATH`, `GOCACHE` and `GOTMPDIR` already point into `/build`, outside the repo. Each step below must end with status 0. Build with `-o /build/bin/`, so that no program file appears in the repo.

```sh
go build -o /build/bin/ ./...                                       # 1. build every package
GOOS=darwin GOARCH=arm64 go build -o /build/bin-darwin-arm64/ ./... # 2. the same for the Mac
go vet ./...                                                        # 3. vet: a finding fails the check
go test ./...                                                       # 4. the tests: at least one must pass
/build/bin/<name> --help                                            # 5. each program, with --help
```

What the check does, exactly:

1. **Fetch.** It reads only `go.mod` and `go.sum`, and downloads each module from `proxy.golang.org`. It checks every module against `go.sum`.
2. **Build.** `go build -buildvcs=false -o /build/bin/ ./...` on the downloaded modules, with no network. Then the same with `GOOS=darwin GOARCH=arm64`, for the Mac. Both must succeed. The program for the Mac is never run: only the Linux one runs.
3. **Vet.** `go vet ./...`. A finding is an error.
4. **Run.** Each `main` package of the module with `--help`. Exit status 0 passes. A repo with no `main` package passes this step.
5. **Test.** `go test -count=1 ./...`. At least one test must pass, none may fail, and no result may come from the cache.
