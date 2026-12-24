# How the releases are made

This repository holds only tools. The source is always one commit of [orion2re/orion2re](https://github.com/orion2re/orion2re), built without changes. It is not a GitHub fork on purpose: GitHub rarely gives forks a Mac runner.

## `release.yml`

| Job | What it does | Secrets |
| --- | --- | --- |
| Plan | Runs this repository's tests, picks the upstream commit, shows "What's new" in the run summary | none |
| Build | Upstream's tests (ASan and UBSan), then upstream's `orion2re-app` target; checks the app; uploads an ad hoc image | none |
| Sign | **Waits for approval.** Signs, notarizes and staples the app, then the disk image | environment `signing` |
| Publish | Works out the tag and the notes, creates the release | none |

**Approving the sign job publishes the release.** Try the image from the artifact `ad-hoc-image` first. An approval can wait up to 30 days.

Start it by hand (a dry run is the default and stops after the build):

```sh
gh workflow run release.yml -R scottso/orion2re-releases -f kind=release -f version=2.0.4 -f dry_run=false
gh workflow run release.yml -R scottso/orion2re-releases -f kind=main -f dry_run=false
```

- `release` builds upstream's stable release `vX.Y.Z` as `vX.Y.Z-mac`, marked Latest unless a newer one exists.
- `main` builds the newest commit of upstream's `main` as `vX.Y.Z-pre-release.N`, where X.Y.Z is its `VERSION`. It does nothing if a pre-release or the latest upstream release already has that commit, or while `VERSION` is not newer than the latest release (`v2.0.4-pre-release.N` would look older than `v2.0.4-mac`). Pre-releases start again when upstream raises `VERSION`. A dry run always builds.
- The releases of the fork `scottso/orion2re`, which made these builds before, still count for numbering and for "What's new".
- An existing tag is never replaced.
- Don't push changes to `.github/workflows` while a run waits for approval: GitHub may then refuse to create the tag at the run's commit.

It also runs once a day (10:30 PM UTC-5, often later): one run checks upstream's `main`, one its releases. Scheduled builds wait for the same approval. The fork's own release workflow was turned off on 2026-12-24; don't turn it on again, or both build the same thing. A build that failed or was rejected is not tried again by the schedule until upstream has something newer.

## `retry-mac.yml`

Starts jobs again that never got a Mac runner, at most 8 attempts in all. Other failures are left alone. A sign job that is started again needs a new approval.

## Without a runner

`tools/release_local.sh` makes the same release on an Apple silicon Mac, with the same scripts and checks. `build release 2.0.4` (or `build main`) tests, builds, signs and notarizes, and publishes nothing. `publish FOLDER` shows what would be published; adding the tag publishes it. Cancel a waiting run for the same version first.

## Settings

Environment `signing`: required reviewer `scottso`, no admin bypass, deployment branch `main` only. A real run stops at the plan if this is not so. Secrets: `MACOS_CERT_P12_BASE64`, `MACOS_CERT_PASSWORD`, `APPLE_TEAM_ID`, `NOTARY_KEY_P8_BASE64`, `NOTARY_KEY_ID`, `NOTARY_ISSUER_ID`.

## The disk image window

`tools/dmg/background.tiff` and `tools/dmg/DS_Store` are made by hand with `tools/dmg/make_layout.py` on a Mac; the workflow only copies them.

## Tests

```sh
python3 -m unittest discover -s tests
```
