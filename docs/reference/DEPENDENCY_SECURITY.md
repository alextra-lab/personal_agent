# Dependency Security

This document tracks known dependency vulnerabilities and mitigations.

## Current status

| Package      | CVE            | Status | Notes |
|-------------|----------------|--------|--------|
| cryptography | CVE-2026-26007 | **Fixed** | Overridden to `>=50.0.0` in `[tool.uv] override-dependencies` (pyproject.toml). |
| diskcache    | CVE-2025-69872 | **Removed** | Was transitive via `dspy`. FRE-1938 removed `dspy`, so `diskcache` left `uv.lock`. |

## diskcache (CVE-2025-69872)

- **History:** `diskcache` 5.6.3 had no patched release. Only `dspy` pulled it in.
- **Status:** FRE-1938 (2026-12-22) removed `dspy`. `diskcache` is no longer in `uv.lock`, so
  `pip-audit` needs no `--ignore-vuln CVE-2025-69872`. If a dependency brings it back, restore
  the ignore flag or an override until upstream ships a fix.

## Auditing

With dev dependencies installed:

```bash
uv sync --extra dev
uv run pip-audit
```

To fix what can be fixed automatically (and respect overrides):

```bash
uv lock   # after adding override-dependencies
uv sync --extra dev
uv run pip-audit
```
