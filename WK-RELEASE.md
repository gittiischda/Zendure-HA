# Local wk releases of this fork

This fork carries local patches on top of upstream Zendure-HA. A local version is named `X.Y.Z-wkN`, for example `1.4.6-wk1` (branch `wk/1.4.6`) or `2.0.0-wk1` (branch `v2`). Home Assistant installs it through HACS as a custom repository, so the installed version is visible in HA.

## How HACS finds the version

- `hacs.json` has `zip_release: true` and `filename: zendure_ha.zip`. HACS downloads the asset `zendure_ha.zip` of the chosen GitHub release, not the branch.
- The zip holds the files of `custom_components/zendure_ha` at its root (same layout as upstream's release workflow).
- HACS shows the release tag. Home Assistant shows `version` from `manifest.json`. Both carry the wk version, so the two agree.
- Every wk release is a **pre-release** and never marked latest. HACS lists pre-releases only when "Show beta versions" is on for this repository, so an installed `1.4.6-wk1` is never offered `2.0.0-wk1` as an update. The version is chosen by hand when installing (HACS, repository, Redownload, pick the version).

The upstream `release.yml` workflow is not used: it runs on GitHub (no paid runs for this fork) and is not on the default branch. `scripts/wk_release` does the same steps locally.

## Steps

1. All patches for the version are merged into the branch, and the tests are green locally.
2. A commit sets `version` in `custom_components/zendure_ha/manifest.json` to the wk version (reviewed like any other change).
3. Dry run: `scripts/wk_release 2.0.0-wk1`. It checks the version format, the manifest, `hacs.json`, a clean tree and that the tag does not exist yet. It builds `dist/zendure_ha.zip` from the committed files only (`git archive`, no `__pycache__`), checks that `manifest.json` in the zip has the version, writes `dist/release-notes.md` with the SHA-256 and prints the three commands it would run.
4. Publish, **lead only**: `scripts/wk_release 2.0.0-wk1 --publish`. It tags the commit, pushes the tag to the remote `fork` and creates the GitHub release as a pre-release with the zip.
5. Install on the plant only under the lead's install rules; the zip SHA-256 in the release notes is the check against what is installed.

Going back: install the earlier wk release (for example `1.4.6-wk1`) through HACS the same way; the release of the newer version stays.
