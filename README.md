# Google Photos Backup (Home Assistant Custom Component)

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5?style=for-the-badge&logo=homeassistantcommunitystore&logoColor=white)](https://hacs.xyz/docs/faq/custom_repositories/)
[![Release](https://img.shields.io/github/v/release/skornehl/ha-google-photos-backup?style=for-the-badge&color=6366F1)](https://github.com/skornehl/ha-google-photos-backup/releases)
[![Home Assistant 2024.12+](https://img.shields.io/badge/Home%20Assistant-2024.12%2B-18BCF2?style=for-the-badge&logo=homeassistant&logoColor=white)](https://www.home-assistant.io/)
[![Checks](https://img.shields.io/github/actions/workflow/status/skornehl/ha-google-photos-backup/ci.yml?branch=master&style=for-the-badge&label=checks)](https://github.com/skornehl/ha-google-photos-backup/actions/workflows/ci.yml)
[![License](https://img.shields.io/github/license/skornehl/ha-google-photos-backup?style=for-the-badge&color=9333EA)](LICENSE)
![AI assisted](https://img.shields.io/badge/AI-assisted-8B5CF6?style=for-the-badge)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-support-yellow?style=for-the-badge&logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/skornehl)

Automatic backup of Google Photos/videos to a disk mounted locally in Home
Assistant. Installable via HACS (custom repository).

> **Important, read first:** On March 31, 2025, Google significantly
> restricted the Google Photos Library API. `mediaItems.list`/
> `mediaItems.search` now only return **media that was created/uploaded by
> the calling app itself** - no longer a user's complete, pre-existing
> library. This affects *all* third-party tools that go through this API,
> including `rclone`. This integration was deliberately built with
> **multiple layers** so you can still get a complete backup - make sure to
> read the comparison table below before choosing a backend.

## Architecture

```
custom_components/google_photos_backup/
├── __init__.py              # setup, unload, migration, removal of an entry
├── application_credentials.py  # Google OAuth2 endpoints (library_api + takeout's Drive sync)
├── config_flow.py           # setup, reauth, reconfigure and options dialogs
├── const.py
├── coordinator.py           # DataUpdateCoordinator, persisted sync state
├── diagnostics.py           # redacted diagnostics export
├── entity.py                # shared base entity (device info, unique_id)
├── sensor.py                # last_sync, files_backed_up, last_error, free_space,
│                             # download/extract activity, progress and speed
├── switch.py                # pause_download
├── repairs.py               # fix flow for the curl_session_expired repair issue
├── services.py / services.yaml  # backup_now, start_picker_session
├── icons.json
├── quality_scale.yaml       # Home Assistant integration quality scale, rule by rule
├── strings.json / translations/{en,de}.json
└── backends/
    ├── base.py               # BackupBackend ABC, BackupStats, SyncStateStore
    ├── checks.py             # directory and rclone checks for setup and the dialogs
    ├── fsutil.py             # shared file/folder/hash logic
    ├── throttle.py            # shared bandwidth-limited HTTP reads (library_api, takeout)
    ├── curl_session.py        # parses a pasted cURL/PowerShell command (see credit in README)
    ├── library_api.py        # Library API (app-owned) + Picker API
    ├── rclone_backend.py     # subprocess wrapper around `rclone`
    └── takeout_backend.py    # Takeout archive import, optional cURL-session fetch + Drive sync
```

Each backend implements the same `BackupBackend` interface
(`async_validate()`, `async_run_backup() -> BackupStats`). The
`GooglePhotosBackupCoordinator` (a `DataUpdateCoordinator`) doesn't know
about backend details - it only loads/saves the persisted sync state
(`homeassistant.helpers.storage.Store`) and calls
`backend.async_run_backup()` on a fixed interval. The config flow decides
at setup time which backend class gets instantiated
(`backends/__init__.py: async_create_backend`). New backends can be added
without touching the coordinator/sensors/services.

## Backend comparison

| | **library_api** | **rclone** | **takeout** |
|---|---|---|---|
| Coverage of an existing library | ❌ only what this integration itself uploads + manual per-session Picker selection | ❌ since March 2025, only what rclone itself has uploaded | ✅ complete (that's the whole point of Takeout) |
| Automation level | Medium (Picker requires manual user interaction per selection session) | High (unattended, but empty of content for existing photos) | Medium (Google auto-generates exports every 2 months, but delivery into the watch directory is a separate step) |
| EXIF/metadata fidelity | Original file straight from Google (`=d`/`=dv`) | Original file straight from Google | File + JSON sidecar; capture date/mtime is taken from the JSON, embedded EXIF is not rewritten |
| Setup effort | Google Cloud project + Google Auth Platform config + application credentials | rclone binary + `rclone.conf` + OAuth in the rclone context | Just a watch directory; manual Google Takeout export or "scheduled exports" |
| Dependency on external binaries | None | `rclone` must be provided separately (not included in HA OS) | None |
| Resilience to future Google API changes | Low (API surface can be restricted further at any time) | Low (same API under the hood) | High (Takeout is a user right under GDPR/data portability, not an API product Google can arbitrarily cut off) |

### Recommendation

**For a complete, durable backup of an existing library, the `takeout`
backend is the only option that can actually deliver that under the
current API reality.** `library_api` and `rclone` are fully implemented
and work correctly for what they can see - but structurally that's not
"the whole library", only what was uploaded through the respective OAuth
client itself or manually selected via a Picker session.

For the most automated flow possible anyway: Google Takeout offers
*"Scheduled exports"*, which can automatically generate a new Google
Photos export every 2 months for a year and deliver it directly to Google
Drive/Dropbox/OneDrive/Box. A second sync step, independent of this
integration (e.g. a dedicated rclone Drive remote or Nextcloud), fetches
the archives from there into `takeout_watch_dir` - from that point on,
this integration fully automatically handles unpacking, matching, and
filing. `library_api` (via the Picker service) works well as a complement,
to quickly back up recent photos on demand without waiting for the next
2-month export.

## Setup

### Common: install via HACS

1. HACS → Custom repositories → add `https://github.com/skornehl/ha-google-photos-backup`, category "Integration".
2. Install `Google Photos Backup`, restart Home Assistant.
3. Settings → Devices & Services → Add Integration → "Google Photos
   Backup" → choose backend.

### Bandwidth limiting

Every backend offers a **Bandwidth limit (KiB/s)** field during setup, and
it can be changed afterwards via Settings → Devices & Services → Google
Photos Backup → Configure - no need to re-run the whole setup. `0` (the
default) means unlimited. Useful for a large initial backup (easily a TB+
for a big photo library) so it doesn't saturate the rest of your
connection for hours.

- `library_api`: throttled in Python while streaming each photo/video
  download.
- `rclone`: passed straight through to rclone's own `--bwlimit` flag.
- `takeout`: applies to its own network transfers - downloading archives
  with a captured browser session (see "cURL session" below), and/or from
  Google Drive if Drive sync is enabled (see below). It's a no-op if you only ever drop archives into
  `takeout_watch_dir` manually, since that path never touches the network
  at all.

### Backend 1: library_api (Google Cloud OAuth)

> **Console UI note (verified 2026-08-27).** Google reorganised the Cloud
> Console: the single *"OAuth consent screen"* page older guides refer to no
> longer exists. It is now **Google Auth Platform**, split across sub-pages -
> *Branding* (app name, support email, authorised domains), *Audience* (user
> type, test users, publishing status), *Data access* (scopes), *Clients*
> (OAuth client IDs) and *Verification center*. The steps below use the
> current names.

1. Create a project in the [Google Cloud Console](https://console.cloud.google.com/),
   then under **APIs & Services → Library** enable both **Google Photos
   Library API** and **Google Photos Picker API** (that is how they are
   listed; the service names are `photoslibrary.googleapis.com` and
   `photospicker.googleapis.com`).
2. **Google Auth Platform → Branding**: fill in app name, user support email
   and an authorised domain. Do not upload a logo if you intend to stay in
   testing - a logo forces the app into Google's verification process.
3. **Google Auth Platform → Audience**: user type stays **External** for
   personal Google accounts ("Internal" requires a Workspace organisation).
   Add your own Google account under **Test users** - while the app is in
   *Testing*, only listed accounts can complete the OAuth flow (max. 100).
4. **Google Auth Platform → Data access**: add the scopes this backend needs.
   Categories Google assigns them, which decide whether verification is
   required:

   | Scope | Category |
   |---|---|
   | `photoslibrary.readonly.appcreateddata` | non-sensitive |
   | `photospicker.mediaitems.readonly` | sensitive |
   | `openid` (identifies the Google account, see below) | non-sensitive |
   | `drive.readonly` (only for Takeout + Drive sync) | **restricted** |

   `openid` gives the integration your Google account's ID and nothing else
   (no name, no email address). It is used for one thing: a
   re-authentication has to use the same account as the setup, so a backup
   folder never mixes two libraries.

5. **Google Auth Platform → Clients → Create client**, application type
   **Web application**. Under *Authorised redirect URIs* add the URI Home
   Assistant shows on its Application Credentials page - with My Home
   Assistant that is `https://my.home-assistant.io/redirect/oauth`; a direct
   `https://YOUR_HA/auth/external/callback` works too if you don't use the My
   redirect. Google notes changes can take minutes to hours to take effect.
6. Leave the publishing status on **Testing**. The *Verification center* then
   states that no verification is required - this holds even for the
   restricted Drive scope, which is what keeps a private single-user setup out
   of Google's review process entirely. Publishing the app would trigger a
   review that, for restricted scopes, can demand a privacy policy and a demo
   video.
7. In HA: Settings → Application Credentials → Add → domain
   `google_photos_backup`, enter client ID/secret. A client ID ends in
   `.apps.googleusercontent.com`; the secret starts with `GOCSPX-`.
8. Start the config flow, choose backend `library_api`, authorize your
   Google account, set the target directory + interval.
9. To actually get photos from your **existing** library: call the
   `google_photos_backup.start_picker_session` service, open the link from
   the notification, select photos/albums. The next sync (or
   `backup_now`) downloads the selection.

**Limitation:** without a manual Picker selection, practically nothing
happens here - see comparison table.

### Backend 2: rclone

1. `rclone` must be available inside the HA container/host - it is **not**
   part of Home Assistant OS. Options: a custom add-on that provides
   `rclone` and exposes the binary path via a bind mount, or a customized
   core image. The setup dialog checks the program, the config file and
   the remote (one `rclone lsd <remote>:`) and says which one is missing.
2. On a machine with a browser: run `rclone config`, choose the
   `google photos` backend, go through the OAuth flow. Copy the resulting
   `rclone.conf` to the HA host (specify the path in the config flow, or
   use the default path).
3. Config flow: backend `rclone`, remote name (as in `rclone.conf`),
   source path (default `media/by-month`), destination, interval.

**Limitation:** since March 2025, only returns files that were uploaded
through this exact rclone remote - see rclone docs
(`rclone can only download photos it uploaded`).

### Backend 3: Takeout (recommended)

> **No Google Cloud project needed.** Plain Takeout does not use OAuth at all -
> the config flow asks about Drive sync *before* deciding whether to route
> through a Google sign-in, and answering "no" skips it entirely. Everything in
> "Backend 1" above (Cloud project, consent screen, client ID, scopes) is
> irrelevant unless you enable Drive sync further down.

1. Open [Google Takeout](https://takeout.google.com/), select only "Google
   Photos", export format `.zip`, limit size as needed (smaller files are
   easier to handle).
2. Optional but recommended: set up a recurring backup under "Scheduled
   exports" (every 2 months, 1 year) and choose Drive/Dropbox/OneDrive/Box
   as the destination.
3. Get finished archives into the configured `takeout_watch_dir` - three
   ways, combinable:
   - Manually (or via your own separate sync step from the cloud
     destination in step 2 - rclone, Nextcloud, whatever you already run).
   - Paste a **captured browser session** (cURL/PowerShell) into
     `takeout_curl_session` - see "cURL session" below. The only
     automatable option for a one-time "send download link via email"
     export.
   - Enable **Drive sync** during setup - see "Google Drive sync" below.
4. Config flow: backend `takeout`, target directory, watch directory,
   interval, optionally "delete archive after import" - the last one can
   also be changed later via Configure, no need to remove and re-add the
   integration for it. Both directories have to exist already; the dialog
   checks them.
5. The integration unpacks every new archive **into a temporary folder
   under the target directory itself**, in the hidden `.gpb_tmp/`
   subfolder (not the OS's default temp
   location - Home Assistant OS mounts `/tmp` as tmpfs, RAM-backed and
   usually far smaller than an archive; confirmed in practice 2026-09-24
   that this fails a 50 GB+ archive even with terabytes free on the
   target disk). If a run is interrupted mid-import (restart, reload),
   the leftover folder is removed at the start of the next run - the
   archive itself is still there and is imported again. The integration
   then files media chronologically into `YYYY/YYYY-MM/` based
   on the `<file>.json` sidecar (`photoTakenTime`; edited copies such as
   `IMG_1-edited.jpg` / `-bearbeitet.jpg` use the original's), and skips
   already-imported files (SHA-256 hash comparison, consistent across
   backends). Every file in the archive is imported except Takeout's own
   metadata (`.json` sidecars, `archive_browser.html`) - RAW, `.mkv`,
   `.webm`, `.tif`, motion-photo `.mp` and any other format included, not
   just common JPEG/MP4 types. **Target directory needs headroom for
   this:** roughly 1.2x the size of the largest single archive, on top
   of the final imported library, since extraction and import happen on
   the same disk.

#### cURL session

> **Credit:** this approach - capture one authenticated browser request as
> a cURL/PowerShell command, then walk Google's numbered filename pattern
> to fetch every other file in the export with that same session - is
> adapted from
> [clivewatts/takeout_downloader_script](https://github.com/clivewatts/takeout_downloader_script)
> (MIT licensed). That project is a full-featured *standalone* downloader
> (parallel downloads, a TUI/web UI, resumable byte-range downloads) if
> you'd rather not go through Home Assistant for this at all - what's here
> is a smaller, integration-native reimplementation of the same core idea
> (see `backends/curl_session.py`), not a copy of that code.

Google's one-time "send download link via email" export (see "Large
libraries" below) genuinely cannot be automated: each email link needs an
interactive, re-confirmed-per-download sign-in, and there is no session to
reuse (this was tried and confirmed broken in practice - see the removed
`takeout_download_links` feature in git history). The **"Manage exports"**
page on takeout.google.com is different: its Download button is
authenticated by your *browser's own session cookie*, and that cookie
stays valid for repeat use for roughly an hour - long enough to fetch
every split archive in an export automatically once you've captured it
once.

1. Go to [Google Takeout → Manage exports](https://takeout.google.com/settings/takeout),
   open DevTools (`F12`) → **Network** tab, and click **Download** on any
   one file of your export.
2. Right-click the resulting request → **Copy** → **Copy as cURL** (or
   **Copy as PowerShell** on Windows).
3. Paste the whole thing into `takeout_curl_session` (setup or later via
   Configure). It only needs the cookie and the URL - both are pulled out
   of whatever headers/format your browser produced.
4. The integration fetches every archive in the export (`..._001.zip`,
   `..._002.zip`, ...) using that captured session, stopping once it hits
   three consecutive "file not found" responses (the export is done) or a
   configurable safety cap (`takeout_curl_max_files`, default 100).
   Already-downloaded files are skipped on a later run.

**Treat the pasted command like a password.** It contains your Google
account's browser session cookies - whoever gets hold of it can act as you
on Google for as long as those cookies stay valid, which can be much
longer than the download itself keeps working. Home Assistant stores it
unencrypted in `.storage/core.config_entries`, so it is also part of every
Home Assistant backup. The integration only accepts commands whose URL is
`https://` on a Google host (`takeout.google.com`,
`*.usercontent.google.com`, ...), only ever sends the cookies there, and
strips the field from diagnostics exports. Clear the field again once an
export has been fully downloaded if you don't need it any more.

**When the session expires** (~1 hour, or if Google was never actually
signed in to that captured request): the run stops, reports a clear error
naming the file it got stuck on, and raises a **repair issue** under
Settings → System → Repairs (easy to miss on an unattended schedule if
the only signal were the error sensor). The repair's own fix flow lets
you paste a fresh cURL/PowerShell command directly - repeat steps 1-2
above and paste it there, no need to go through Configure. Already-
downloaded archives are left alone, only what's still missing gets
fetched on the next run. The issue clears itself automatically the next
time a download with the new session succeeds.

#### Google Drive sync

Continuous alternative to manually placing archives: enable **"Enable
Google Drive sync"** when choosing the `takeout` backend. This adds a
Google sign-in step (separate from `library_api`'s, but can reuse the
same Application Credentials/Google Cloud project - see step 0 below) and
then polls Google Drive on every sync for files named `takeout-*`
(Takeout's own naming, e.g. `takeout-20250801T000000Z-001.zip`),
optionally restricted to one Drive folder ID, and downloads new ones
straight into `takeout_watch_dir`. Only files **you own** are considered -
files other people shared with you are ignored even if their name matches,
so nobody can slip an archive into your library by sharing it with you.

0. In the same Google Cloud project as step 1 above, enable the **Google
   Drive API**, and add the `drive.readonly`, `drive.metadata` and `openid`
   scopes under **Google Auth Platform → Data access** - same
   place you added the Photos scopes for `library_api`, if you've set
   that up. If you're using `takeout` standalone, you still need a Google
   Cloud project + OAuth client (Application Credentials) for this,
   exactly like `library_api` step 1-4, just with these two Drive scopes
   instead of the Photos scopes. Both scopes are requested together as
   soon as Drive sync is enabled (regardless of whether you turn on the
   delete option below) - `drive.metadata` grants managing metadata
   (rename/trash/delete) for **every** file in your Drive, not just
   Takeout archives; this integration only ever touches files it
   downloaded itself, but the OAuth grant itself isn't scoped that
   narrowly (Google doesn't offer a "delete only files matching a
   pattern" scope). `drive.readonly` similarly grants read access to your
   whole Drive, needed to actually download archive contents.
1. Config flow: backend `takeout` → "Enable Google Drive sync" → sign in
   with your Google account → target directory, watch directory,
   interval, delete-after-import, Drive folder ID (optional, empty = all
   of My Drive), and the two Drive-cleanup options below.
2. Set up "Scheduled exports" (see step 2 above) with **Drive** as the
   destination - this backend then picks up every new export
   automatically, no external sync tool needed at all.

Drive sync is a setup-time choice - to add it to an existing plain
`takeout` instance, remove and re-add the integration with the toggle
checked (same limitation as changing backend type).

##### Cleaning up archives in Drive after import

"Scheduled exports" keep piling up in Drive every 2 months forever unless
something removes the old ones - which matters if you don't want a
recurring export saturating your Drive quota (or your connection, see
"Bandwidth limiting" above, re-downloading multi-GB archives on every
sync isn't what happens here since already-downloaded files are
remembered, but the *quota* problem is separate from that).

Two independent options, both off by default, only shown when Drive sync
is enabled:

- **Delete archive from Drive after successful import**: once an archive
  downloaded via Drive sync has been *successfully imported* (not just
  downloaded - a failed extraction leaves it in Drive so nothing is
  lost), it gets moved to Drive's trash.
- **Delete permanently instead of moving to trash**: skips the trash
  entirely. Trash still counts against your Drive quota until it's
  emptied (manually, or automatically after ~30 days) - if the whole
  point is freeing up quota immediately for the next scheduled export,
  you need this option on too. **This is not recoverable** - only enable
  it once you've confirmed a few sync runs actually produced correct,
  complete local backups.
  *Scope caveat (checked against the Drive API reference 2026-10-04):*
  `files.delete` only accepts the full `drive` scope, and this integration
  deliberately requests the narrower `drive.metadata` (enough to trash, not
  to delete). With that grant Google refuses the permanent delete; the
  archive is then moved to the trash instead and the error sensor says so.

#### Large libraries: first full export without Drive storage

"Scheduled exports" *always* deliver to Drive/Dropbox/OneDrive/Box - which
requires enough free space there for the **entire** library (e.g. ~1TB
free for 1TB of photos), since the first run exports everything. If your
quota isn't enough:

1. For the **first** export, choose a **one-time** Takeout export with
   delivery method **"Send download link via email"** instead (not "Add
   to Drive") - according to Google, this does **not** count against your
   storage quota, since the archives are only made available for direct
   download for a limited time (~7 days, max. 5 downloads per archive).
   Choose a 50GB archive size to keep the number of files small.
2. Get the archive(s) into `takeout_watch_dir`:
   - **Try the cURL session first** (see "cURL session" above): once the
     export is ready, check whether it also appears with its own Download
     button on the **Manage exports** page (not just in the email) - if
     it does, capturing that request lets the integration fetch every
     split archive automatically, same as any other export.
   - **If it doesn't appear there** (email-only delivery, no Manage
     Exports entry): download the archive(s) yourself in a real
     signed-in browser and place them into `takeout_watch_dir` by hand.
     Confirmed in practice (2026-09-24) that the emailed one-time links
     themselves are not fetchable by any automation - Google requires an
     interactive, re-confirmed-per-download sign-in (passkey or
     equivalent) for every single download of *those specific links*,
     not just once per session.
3. **Only then** switch to "Scheduled exports" (Drive), optionally with
   Drive sync enabled (see above). Since June 2026 Google Photos exports
   are **incremental**: the first run exports the whole library, every run
   after that contains only what was added or changed since the previous
   successful export - for most libraries a few GB per run instead of the
   full size. A schedule produces up to six exports, one every two months
   for a year, after which it has to be set up again. Incremental mode
   requires Google Photos to be the **only** product selected in the
   export; it does not apply to other Takeout data types.

Google Takeout doesn't allow selecting by album or time range for
Photos - a one-time export is always the complete library.

**Limitation:** no real-time sync - depends on how often exports are
generated (Drive sync still just reacts to what already exists; it
doesn't make Google generate exports faster). No automatic
rewriting of EXIF tags (only filesystem mtime/folder structure are
derived from the JSON).

## Configuration reference

### Setup fields

Settings → Devices & services → Add integration → Google Photos Backup.
Which fields the dialog shows depends on the backend.

| Field | Backend | Default | Notes |
|---|---|---|---|
| Backend | all | `takeout` | Fixed once the entry exists; another backend means another entry. |
| Target directory | all | `/media/google_photos` | Where the backup goes, as Home Assistant sees it. Has to exist and be writable. |
| Sync interval (minutes) | all | 60 | At least 5. |
| Bandwidth limit (KiB/s) | all | 0 (unlimited) | See "Bandwidth limiting". |
| Parallel downloads | `library_api` | 3 | 1 to 8; the bandwidth limit is shared by all of them. |
| rclone remote name | `rclone` | – | As in `rclone.conf`, without the colon. Checked with `rclone lsd <remote>:`. |
| rclone binary path/name | `rclone` | `rclone` | A name on the `PATH` or a full path. |
| Path to rclone.conf | `rclone` | empty | Empty uses rclone's own default location. |
| Source path in remote | `rclone` | `media/by-month` | Folder inside the remote that gets copied. |
| Enable Google Drive sync | `takeout` | off | Adds a Google sign-in, see "Google Drive sync". |
| Watch directory | `takeout` | `/media/google_takeout_incoming` | Where Takeout archives arrive. Has to exist. |
| Delete archive after successful import | `takeout` | off | Deletes the archive from the watch directory once all of it is imported. |
| Captured session (cURL/PowerShell) | `takeout` | empty | See "cURL session". Checked when you save. |
| Max archive number to try | `takeout` | 100 | Safety cap for the captured session. |
| Drive folder ID | `takeout` + Drive | empty | Empty searches all of My Drive. |
| Delete archive from Drive after successful import | `takeout` + Drive | off | Moves it to the Drive trash. |
| Delete permanently instead of moving to trash | `takeout` + Drive | off | Needs a scope this integration doesn't request, see "Cleaning up archives in Drive". |

### Options

Settings → Devices & services → Google Photos Backup → **Configure**
changes everything in the table above that is about *how* a backup runs:
sync interval, bandwidth limit, parallel downloads (`library_api`), and for
Takeout the delete option, the captured session, the archive cap and the
Drive options. Saving reloads the entry; a run that was going stops and
the next one carries on (files and archives that are already imported are
not fetched again).

### Reconfigure

The ⋮ menu of the entry → **Reconfigure** changes *where* a backup comes
from and goes to: the target directory, the watch directory (Takeout) and
the rclone remote, binary, config file and source path. They are checked
like during setup. Existing files are not moved: move them yourself.
Takeout and `library_api` remember what they already imported and don't
fetch it again; rclone compares against the new target directory and
copies whatever is missing there.

Backend and Drive sync can't be changed this way, since both decide the
Google sign-in. Remove the entry and add a new one for that.

## Data updates

- A backup run starts once per sync interval (default 60 minutes, at
  least 5) and once right after setup or a restart. That first run starts
  in the background, so Home Assistant doesn't wait for it.
- Runs never overlap. A run that takes longer than the interval (a large
  first import can take days) delays the next one.
- While a run is going, the activity and progress sensors update at most
  every 5 seconds. *Last sync* and *Files backed up* change when a run
  ends. *Free space* is read at setup, at the end of a run and every 5
  minutes during one.
- The `backup_now` action starts a run right away.

## Supported functions

### Entities

Each entry gets one service device (named like the entry, model = the
backend) with these entities:

| Entity | State | Attributes |
|---|---|---|
| Last sync | When the last run ended | – |
| Files backed up | Files imported in total | `last_run_downloaded`, `last_run_skipped`, `run_active` |
| Last error *(diagnostic)* | First error of the last run, unknown if there was none | `all_errors` |
| Free space *(diagnostic)* | GB free on the target disk | – |
| Download activity | `idle` / `downloading` | `archive` |
| Download progress | % of the current download, unknown when the server sends no size | `archive`, `bytes_done`, `bytes_total` |
| Download speed *(diagnostic, disabled by default)* | kB/s right now | – |
| Extract activity | `idle` / `extracting` / `moving` | `archive`, `archives_done`, `archives_total` |
| Extract progress | % of the current extract or move | `archive`, `extract_files_done`, `extract_files_total`, `move_files_done`, `move_files_total` |
| Pause download (switch) | On while downloads are paused | – |

Download and extract are separate on purpose: with Takeout, archive 2 can
download while archive 1 is being unpacked. *Pause download* holds
Takeout's downloads (captured session and Drive sync) after the current
chunk; imports keep going. It has no effect on `library_api` and `rclone`.

### Actions

- `google_photos_backup.backup_now` (`config_entry_id`) - starts a run now.
- `google_photos_backup.start_picker_session` (`config_entry_id`) -
  `library_api` only. Starts a Google Photos Picker session and posts a
  notification with the link; whatever you select there is downloaded by
  the next run.

Both fail with a message when the entry isn't loaded; the picker also when
the entry uses another backend or Google refuses the session.

## Examples

The entity IDs below belong to an entry titled "Google Photos Backup
(Takeout)"; check yours under Settings → Entities.

Get a notification when a run reports an error:

```yaml
automation:
  - alias: "Photo backup: report errors"
    triggers:
      - trigger: state
        entity_id: sensor.google_photos_backup_takeout_last_error
    conditions:
      - condition: template
        value_template: "{{ trigger.to_state.state not in ['unknown', 'unavailable'] }}"
    actions:
      - action: notify.notify
        data:
          title: Photo backup
          message: "{{ trigger.to_state.state }}"
```

Download only at night, so a large first backup doesn't slow down the
connection during the day:

```yaml
automation:
  - alias: "Photo backup: download only at night"
    triggers:
      - trigger: time
        at: "07:00:00"
        id: day
      - trigger: time
        at: "23:00:00"
        id: night
    actions:
      - action: "switch.turn_{{ 'on' if trigger.id == 'day' else 'off' }}"
        target:
          entity_id: switch.google_photos_backup_takeout_pause_download
```

Warn before the backup disk fills up:

```yaml
automation:
  - alias: "Photo backup: disk almost full"
    triggers:
      - trigger: numeric_state
        entity_id: sensor.google_photos_backup_takeout_free_space
        below: 50
    actions:
      - action: persistent_notification.create
        data:
          title: Photo backup
          message: "Less than 50 GB left on the backup disk."
```

## Troubleshooting

- **"The directory does not exist or Home Assistant cannot write to it".**
  The path has to exist as Home Assistant sees it, e.g. `/media/...` for a
  USB disk or a network share added under Settings → System → Storage.
  If the disk is simply not mounted yet after a restart, the entry retries
  its setup on its own and starts once the disk is there.
- **rclone not found / remote can't be listed.** rclone isn't part of Home
  Assistant OS - enter the full path to the program. If listing the remote
  fails, run `rclone lsd <remote>:` with the same config file yourself; the
  Home Assistant log has rclone's own message.
- **Home Assistant asks to re-authenticate every 7 days.** Google expires
  the refresh tokens of OAuth clients whose publishing status is
  *Testing* after 7 days. Re-authenticate from the notification or under
  Settings → Devices & services. Plain Takeout needs no sign-in at all.
- **"This is a different Google account".** A re-authentication has to
  use the account from the setup. To back up another account, add a
  new entry with its own target directory.
- **"Takeout session expired" repair.** The captured browser session is
  only good for about an hour; see "cURL session".
- **"Corrupt archive".** The *Last error* sensor names it. An archive from
  Drive sync or the captured session is downloaded again on the next run;
  one you placed yourself is renamed to `<name>.corrupt` - copy it again.
- **"Not enough free disk space to extract".** Unpacking needs about 1.2 times the largest
  archive free on the target disk, on top of the library itself.
- **`library_api` or `rclone` finds almost nothing.** That's Google's API
  restriction from March 2025, not a fault - see "Backend comparison".
- **Anything else.** Download the diagnostics from the device page (tokens,
  the account ID, the captured session and the Drive folder ID are
  removed) and turn on debug logging on the integration page before the
  next run.

## Removal

1. Settings → Devices & services → Google Photos Backup → ⋮ on the entry →
   **Delete**.
2. That removes the entry, its device and entities, its stored sync state
   (which files and archives were already imported) and its repair issue
   and notifications. **Backed-up files stay** in the target directory, and
   archives in the watch directory stay too - delete them yourself if you
   want.
3. Optional, when no entry is left: remove the integration in HACS, delete
   its client under Settings → Application Credentials, and revoke the
   access under [Google Account → Third-party connections](https://myaccount.google.com/connections).
   An rclone remote keeps its own token in `rclone.conf`.

A new entry starts with an empty sync state. If it uses the same target
directory, Takeout imports archives still in the watch directory again and
files that are already there end up a second time with a numbered name -
empty the watch directory or use a new target directory.

## Known limitations / open items

- No restore functionality, backup direction only.
- **The first backup run after setup (or after a restart while one is
  still catching up) runs in the background, not before entities appear.**
  A large first import can take hours; blocking entity setup on it used
  to collide with Home Assistant's own bootstrap timeout (confirmed in
  practice 2026-09-24: a restart mid-backup got the whole config entry
  cancelled and dumped into `setup_error`). Entities show no data for a
  moment after setup/restart instead, then fill in as the coordinator's
  first refresh reports progress - normal, not an error. The download and
  extract activity and progress sensors (see "Entities") exist to show
  movement *within* a single multi-hour archive - the other sensors only
  change once a whole archive has been imported.
- OAuth clients in publishing status *Testing* get refresh tokens that
  Google expires after 7 days, so `library_api` and Takeout with Drive sync
  ask for a new sign-in once a week. Plain Takeout and rclone don't.
- Backend and Drive sync are fixed per entry (see "Reconfigure").
- `library_api`/`rclone` are deliberately fully implemented (the spec
  calls for them), even though their practical value for a full backup is
  low under Google's current API policy - this could change if Google
  relaxes the restrictions again.
- Takeout doesn't rewrite EXIF back into the image file (only
  folder/mtime); usually irrelevant for camera originals, since the
  camera already sets EXIF correctly.
- No automated *triggering* of a Takeout export via browser automation -
  deliberately not implemented (fragile, potentially violates Google's
  terms of service for automated access to the web UI). Drive sync and
  the cURL session both only *fetch* exports that already exist (created
  by you manually, or by Takeout's own "Scheduled exports" feature) -
  neither scripts a Google login or the Takeout web UI itself; the cURL
  session needs one manual capture step (see "cURL session" above) to
  get that initial authenticated request.
- The *emailed one-time download links themselves* (not the "Manage
  exports" page) cannot be fetched by this (or any) integration -
  confirmed in practice (2026-09-24) that Google requires an
  interactive, re-confirmed-per-download sign-in for every single
  download of those specific links, with no session to reuse. If the
  export doesn't also show up with its own Download button on "Manage
  exports", download it yourself in a real browser and place it into
  `takeout_watch_dir` - see "Large libraries" above.

## Development

```bash
pip install -r requirements_test.txt
pytest tests/ -v
```

CI (`.github/workflows/ci.yml`) runs on every pull request: Python syntax +
JSON validity, `strings.json`/translations key-sync check,
[hassfest](https://developers.home-assistant.io/docs/creating_integration_manifest/#hassfest)
(the official HA integration validator), HACS validation, `ruff` lint,
`mypy --strict` against the oldest supported Home Assistant, and the pytest
suite against the oldest (2024.12) and the newest supported Home Assistant.
The tests fail below 95 % coverage, in total and for any single module
(`tests/check_coverage.py`). `quality_scale.yaml` rates every rule of
Home Assistant's
[integration quality scale](https://developers.home-assistant.io/docs/core/integration-quality-scale/);
hassfest skips that file for custom integrations, so
`tests/test_quality_scale.py` checks it instead.

### Releasing

Current version: see `manifest.json`. Released versions are tagged
`vX.Y.Z` and published as GitHub Releases — HACS discovers updates
through those, so a merged fix that never gets released never reaches
anyone.


HACS' update detection relies on `custom_components/google_photos_backup/
manifest.json`'s `"version"` field (and/or a git tag) changing - bump it
(SemVer) as part of any PR with a user-visible change, or in a dedicated
version-bump PR/commit before tagging a GitHub release. CI warns (doesn't
block) if a PR touches `custom_components/` without touching
`manifest.json`.

## License

[MIT](LICENSE)

## Support

If this saves you time, you can [buy me a coffee](https://buymeacoffee.com/skornehl).
