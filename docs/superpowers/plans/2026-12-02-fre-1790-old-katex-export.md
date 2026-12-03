# FRE-1790 — export and share artifacts that load katex 0.16.47 or 0.16.11

> Backing ADRs: ADR-0089 Addendum A5 (export), ADR-0153 Amendment 1 L5 and L9 (share links).
> Owner decision of 2026-12-02: option 1 (pin the two old versions) plus a clear error text.
> Tier: Standard (`src/` logic, config). One phase, one PR.

## Measured facts

- `_find_refs` raises `ArtifactExportError` on a `/lib/` path that the map does not hold. The share
  create turns it into a 502 with no detail. The export endpoint turns it into a 502 with the raw text.
- Each version had two hosted files: `katex.min.js` and `katex.min.css`. Git history shows no
  `contrib/auto-render` and no `mhchem` in the manifest, the map or the generation prompt.
- The fonts are not map entries. The export fetches the stylesheet and its 60 relative `url(fonts/…)`
  files from jsdelivr (1,076,572 bytes per version, under the 8 MiB limit). The set is the same size
  in 0.16.11, 0.16.47 and 0.18.2.
- `katex.min.js` comes from our `/lib/` origin (R2). So `lib/katex@0.16.11/katex.min.js` and
  `lib/katex@0.16.47/katex.min.js` must still be in R2.
- SHA-384 of the jsdelivr bytes, 2026-12-02. They equal the npm tarball bytes and the pins in git
  history (6b586268 for 0.16.11, 61c7c00c for 0.16.47). jsdelivr sends `access-control-allow-origin: *`.
  - 0.16.47 js `sha384-CwjPRVHTvLiMBFjEoij+QZViMV5rhTOIp7CJzl24JEqpRDA1sJFHVXXLURktbYYp`
  - 0.16.47 css `sha384-nH0MfJ44wi1dd7w6jinlyBgljjS8EJAh2JBoRad8a3VDw2K69vfaaqm4WnR+gXtA`
  - 0.16.11 js `sha384-7zkQWkzuo3B5mTepMUcHkMB5jZaolc2xDwL6VFqjFALcbeS9Ggm/Yr2r3Dy4lfFg`
  - 0.16.11 css `sha384-nB0miv6/jRmo5UMMR1wu3Gz6NLsoTkbqJghGIsx//Rlm+ZU03BU6SQNC66uf4l5+`
- Cloudflare replaces the body of a 502 from the origin with its own page
  (https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-5xx-errors/error-502-504/).
  So a `detail` on a 502 does not reach the PWA. This agrees with the ticket: the PWA showed its
  fallback text "share link request failed: 502", not FastAPI's "Bad Gateway". A 4xx passes unchanged,
  and the PWA shows a string `detail` as it is (`shareLinkError` in `seshat-pwa/src/lib/agui-client.ts`).

## Decisions

1. **The old versions go in the substitution map only, not in the manifest.** Every consumer of the
   manifest offers its assets for new work: the dev-agent toolkit volume (`dev_agent/toolkit.py`), the
   generation prompt and its reference files (drift tests), and `make verify-lib`. The map is read by
   path for the export, so an extra entry offers nothing. This needs no flag and no filter code.
   Cost: `make verify-lib` does not check the old versions. The export checks the SRI of each file on
   every use, so wrong bytes still fail closed.
2. **An unmapped path gives 422, not 502.** The cause is the stored page, not an upstream, a retry
   cannot help, and the text reaches the PWA (see above). The create already returns 422 for "the
   snapshot still needs the artifact host". Fetch and SRI failures stay 502.

## Steps

1. **Tests first (RED).**
   - `tests/personal_agent/service/test_share_snapshot_old_katex.py` (new), through `_html_snapshot`
     - real map: a page with both versions (js and css) inlines the bytes of each file. The test swaps
       each entry's SRI for the SRI of small fake bytes, and asserts the committed SRI values separately.
     - real manifest: the only katex version is 0.18.2, and `load_toolkit_assets()` has no 0.16.
     - unmapped path: 422, and the text holds the path.
     - `integration` mark, network: the real jsdelivr bytes pass the committed SRI in a full inline export.
   - `tests/personal_agent/service/test_artifacts_router_export.py`: unmapped path → 422 and the
     detail names the path, in both modes.
   - `tests/personal_agent/service/test_share_links_db.py`: new item with an unmapped path → 422, the
     detail names the path, no row, no R2 object.
   - Run `uv run pytest -m "not integration" tests/personal_agent/service/test_share_snapshot_old_katex.py tests/personal_agent/service/test_artifacts_router_export.py -q`
     and `PERSONAL_AGENT_INTEGRATION=1 uv run pytest -m integration tests/personal_agent/service/test_share_links_db.py tests/personal_agent/service/test_share_snapshot_old_katex.py -q`.
     CI does not run the network test: its `-k` filter does not match the file name.
2. **Map (GREEN).** `config/artifact_lib_substitution_map.json`: four entries after katex 0.18.2, each
   with a `note` that says "old version, export only".
3. **Error (GREEN).**
   - `storage/artifact_export.py`: `UnmappedLibAssetError(ArtifactExportError)`. `_find_refs` raises it
     with "this artifact loads '<path>', which is not in the pinned toolkit, so it cannot be shared or
     exported".
   - `service/share_links_router.py` (`_html_snapshot`) and `service/artifacts_router.py`
     (`export_artifact`): the existing handler picks 422 with `detail=str(exc)` for this class, else 502
     as now. Update the `responses` texts and docstrings.
4. **Docs.** ADR-0153 L5 "Failure cleanup", the L9 create row and V-L13: 422 for an unmapped toolkit file.
   `docs/reference/artifact-builder/references/maintenance.md`: the rule for a version change (keep the
   old entry in the map, drop it from the manifest).
5. **Gates.** `make test`, mypy and ruff on the changed files, pre-commit.

## Acceptance criteria

| AC | Proof |
|----|-------|
| AC-1 | the real-map test and the network test pass |
| AC-2 | 422 tests on both endpoints: the text names the path, and no row or object exists |
| AC-3 | post-deploy, owner: a share link on one of the two artifacts opens with equations rendered |

## Codex plan review (2026-12-02) and dispositions

1. The old JavaScript must exist in R2. Accepted: master checks the two objects before the deploy. The
   SRI check still protects the bytes.
2. Both old versions have known advisories (GHSA-238p-pmpm-9mq7, low, `< 0.18.2`; GHSA-cg87-wmx4-v546,
   medium, `<= 0.16.20`). Accepted by the owner's choice of option 1. The old pages already run these
   files on the artifact host. Their formulas are part of the page, so no new untrusted input reaches
   KaTeX. A share link serves the snapshot in the sandbox of ADR-0153 L7. No new page uses them.
3. A page that loads the old file from a script string gets a link with a share-host URL. The Worker
   serves each `/lib/` path by a pattern, with no list of versions, so it works if R2 holds the file.
4. The PWA export menu does not show the API text. It is outside this PR (see below).
5. The network test had no command. Fixed in step 1.
6. V-L13 had no case for the unmapped file. Fixed in step 4.
7. The FRE-1668 eval harness reads every map entry to rewrite a page for a rating pack. An old page
   would then load its own version from jsdelivr, which is correct.

## Out of scope

- R2 uploads (master checks that the old files exist).
- The PWA export menu text: it says "try Online (lean)" for a 502, and shows no API text.
