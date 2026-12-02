# Local wk releases of this fork

This fork carries local patches on top of upstream Zendure-HA. A local version is named `X.Y.Z-wkN`, for example `2.0.0-wk1`. The release branch for v2 is **`wk/v2`**: the local patches are merged there, not into `v2` (which follows upstream). Releases are cut only from the tip of `wk/v2` on this fork.

Numbering: semver compares pre-release names as text, so `wk10` sorts before `wk9`. Keep `N` below 10 for a base version; after `wk9` the next local version moves on with the next upstream version.

## How HACS finds the version

- `hacs.json` has `zip_release: true` and `filename: zendure_ha.zip`. HACS downloads the asset `zendure_ha.zip` of the chosen GitHub release, not the branch.
- The zip holds the files of `custom_components/zendure_ha` at its root (same layout as upstream's release workflow and as the `1.4.6-wk1` asset).
- HACS shows the release tag. Home Assistant shows `version` from `manifest.json`. For v2 releases both carry the wk version.
- v2 wk releases are **pre-releases and never marked latest**. HACS lists pre-releases only when "Show beta versions" is on for this repository, so nobody is offered a v2 release as an update. The version is chosen by hand when installing (HACS, repository, Redownload, pick the version).

Today's state, for comparison: `1.4.6-wk1` is a full release marked Latest, built from branch `wk/1.4.6`, and its `manifest.json` says `1.4.6`. On the plant it was installed by file copy with checksums, not through HACS. Whether to mark it differently is for the lead.

## GitHub Actions on this fork

Actions are enabled on the fork and the upstream workflows are present.

- The tag push starts the on-push workflows (`hacs_action`, `hassfest`, `test`, `validate`) on GitHub (public repository, no cost). They only check; they publish nothing.
- `release.yml` no longer runs on a published release: on `wk/v2` its only trigger is `workflow_dispatch` (lead decision 02.12.2026). GitHub takes the workflow file from the tagged commit, so a release of a `wk/v2` commit starts no release run. There is no automatic release from this fork; publishing is by hand with `scripts/wk_release --publish` after the lead's yes.
- The fork's workflow permissions stay on **read** as a second guard.

`WK_REMOTE`, `WK_REPO`, `WK_BRANCH` and `WK_REMOTE_URL` exist only for the tests. The lead never sets them: they move what the safety checks compare against.

## Steps

1. All patches for the version are merged into `wk/v2`, and the tests are green locally.
2. A reviewed commit on `wk/v2` sets `version` in `custom_components/zendure_ha/manifest.json` to the wk version.
3. Check out the tip of `wk/v2` and dry run: `scripts/wk_release 2.0.0-wk1`. It checks the version format, that the remote `fork` fetches from and pushes to the GitHub URL of `gittiischda/Zendure-HA` (https or ssh) and that HEAD is exactly the tip of `fork/wk/v2` (after a fetch), the manifest, `hacs.json`, a clean tree, and that the tag exists neither locally nor on the fork. It builds `dist/zendure_ha.zip` from the committed files only (`git archive`, no `__pycache__`), checks that `manifest.json` in the zip has the version, writes `dist/release-notes.md` with the SHA-256 and prints the three commands.
4. Publish, **lead only**: `scripts/wk_release 2.0.0-wk1 --publish`. It runs exactly the commands the dry run printed: tag the commit, push the tag to `fork`, create the GitHub release as a pre-release (`--prerelease --latest=false`) with the zip.
5. Install on the plant only under the lead's install rules; the zip SHA-256 in the release notes is the check against what is installed.

## Going back

Reinstalling `1.4.6-wk1` through HACS alone is **not** a way back: the v2 migration rewrites `core.config_entries`, `core.entity_registry` and `core.device_registry`, and 1.4.6 cannot load the migrated entry. The way back is the rollback document in the Home Assistant repository (`docs/2026-12-02-zendure-v2-rueckweg.md`): way A restores the full backup taken right before the switch, way B swaps the integration files back and restores those registry files.
