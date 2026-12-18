# AGENTS.md

Working notes for this repository. Read before changing anything.

## What this is

A Home Assistant **custom integration** (HACS) that copies a Google Photos
library onto a local disk. Not a general-purpose library — it runs inside a
live Home Assistant instance, so a bad release breaks someone's backups
silently.

## Shared rules

The same in all of Sebastian's repositories.

- **Branches and commits:** Conventional Commits, branch `<type>/<slug>`,
  never push to the default branch. Every change is a pull request.
- **Author:** commits are authored and committed as Sebastian Kornehl with
  his private address. The address is not written in any file of the
  repository: set `user.name` and `user.email` repo-locally from your own
  configuration before the first commit, and ask if you do not have it.
- **No agent lines:** no `Co-Authored-By`, "Generated with" or session link
  in commits, pull request descriptions or comments. The "AI assisted" badge
  in the README says it once for the whole project.
- **Language:** English in code, comments, docs, commits and pull requests;
  other languages only in the translation files. Short, plain sentences: a
  pull request description says what changes and why, not the diff again.
- **Data:** tests, fixtures, examples, screenshots and docs use invented
  values only. Never real names, addresses, meter readings, prices, bills,
  serial numbers, MAC addresses or entity IDs of his home, not even rounded.
- **Automated code reviewers:** judge each finding. Fix real bugs and risks,
  decline the rest with one line, one round. Before a merge, read every
  review, comment and thread, also the ones that came in late.
- **Merge, release, install:** merge only when Sebastian allows it, after
  the checks are green and every review is read. A release, an install into
  his Home Assistant and anything posted in his name (comments, issues, pull
  requests in other repositories) need his explicit word every time.
- **Before pushing:** run the checks CI runs (see below).
- **Any machine:** the work moves between Linux and Windows. Line endings are
  LF (`.gitattributes`), paths in docs and scripts use forward slashes, and
  scripts are Python rather than shell-only tools. No absolute paths of one
  machine.

## Conventions

- **Commits:** Conventional Commits (`feat:`, `fix:`, `docs:`, `chore:`,
  `ci:`, `release:`). Subject in the imperative, no trailing period.
- **Branches:** `<type>/<slug>`, e.g. `docs/google-cloud-console-2026-ui`,
  `feat/20-concurrent-downloads`, `ci/mypy-stricter`.
- **Never push to `master`.** Always a branch plus a pull request; PRs are
  squash-merged with `(#NN)` appended by GitHub.
- **Language:** the entire source, comments and docs are **English**
  (see #69). The only German is `translations/de.json`.
- **Releases:** tag `vX.Y.Z` with the same version in `manifest.json`. On
  publish, `.github/workflows/release.yml` attaches `google_photos_backup.zip`
  (the integration directory, files in the ZIP root); `hacs.json` sets
  `zip_release`, so HACS installs from it and counts its downloads. A tag that
  does not match the manifest gets no ZIP.

## The one thing to get right: Google's API reality

Google removed the `photoslibrary`, `photoslibrary.readonly` and
`photoslibrary.sharing` scopes on **2025-03-31**. Since then **no** app can
read a user's pre-existing library through the Photos API. This is not a bug
to work around, it is the constraint the whole architecture follows:

| Backend | Sees | OAuth |
|---|---|---|
| `library_api` | only what this integration uploaded, plus manual Picker selections | yes — two Photos scopes |
| `rclone` | same limitation, via rclone's own remote | none from us |
| `takeout` | **the complete library** | only if Drive sync is enabled |

`takeout` is the recommended backend and the only one that delivers a real
backup. Do not "improve" the others into something they cannot be.

**Takeout is incremental since June 2026** for Google Photos: the first
export is the full library, later scheduled exports contain only new or
changed items. Up to six exports, one every two months, then the schedule
must be recreated. Requires Google Photos to be the *only* product selected.

**`async_step_takeout_drive_choice` decides whether OAuth happens at all** —
it deliberately asks about Drive sync *before* the sign-in step, because that
routing cannot be decided later inside a plain form. Plain Takeout needs no
Google Cloud project whatsoever. Keep that property; it is the difference
between a ten-minute setup and a Cloud Console session.

## Docs rot faster than code here

Google renames Cloud Console UI elements regularly. The former *"OAuth consent
screen"* is now **Google Auth Platform** (Branding / Audience / Data access /
Clients / Verification center). When touching setup instructions:

- verify against the **live console**, not from memory — this has already
  produced one wrong claim that a user caught
- record the **date of verification** in the text
- name the scope **categories** (non-sensitive / sensitive / restricted),
  because that is what decides whether Google demands a review;
  `drive.readonly` is restricted, the strictest tier
- state that publishing status **Testing** avoids verification entirely
  (100 test-user cap), since that is what keeps a private setup out of a
  review process

## When changing dialogs

`strings.json`, `translations/en.json` and `translations/de.json` must stay
**key-identical**. Check with a set comparison of flattened key paths after
every edit — a missing key shows up as a raw identifier in the user's UI.
`en.json` is normally a copy of `strings.json`.

## Safety-relevant defaults

Anything that deletes data is **off by default** and must stay that way:
`takeout_delete_after_import`, `takeout_drive_delete_after_sync`,
`takeout_drive_delete_permanently`. Permanent Drive deletion is not
recoverable — the README says so explicitly and that warning must survive
edits.

## Development

`pyproject.toml` holds the ruff and mypy config; `requirements_test.txt` the
test deps for a local run. CI runs ruff, `mypy --strict` against the oldest
supported Home Assistant (newer releases type forms with probatio, see the
comment in `pyproject.toml`) and pytest against the oldest and the newest
supported Home Assistant, failing below 95 % coverage in total or for any
module. Run them before opening a PR.

`quality_scale.yaml` rates every quality scale rule; the integration is at
Platinum. A change that breaks a rule (an untranslated exception, an
untyped function, an untested branch) has to fix it or change the rating
with a reason. Settings the options dialog changes live in `entry.options`
(`const.OPTION_KEYS`); a new one needs a migration step for existing
entries, see `async_migrate_entry`.
