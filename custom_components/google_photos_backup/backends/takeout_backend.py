"""takeout backend: import Google Takeout export archives.

This is the only backend that can see a user's *entire* existing library
(see README.md) - because it never talks to a restricted photos API at
all. The trade-off is that it's not push-based by default: archive files
need to land in `takeout_watch_dir` somehow. Three ways to get them
there, combinable:

  1. Manual: place archives into takeout_watch_dir yourself (e.g. copied
     from Google Takeout's own "scheduled exports" feature, which can
     auto-generate a new export every 2 months for a year into linked
     Drive/Dropbox/OneDrive/Box storage) via a separate sync step outside
     this integration's scope (rclone, Nextcloud, manual copy, ...).
  2. `_download_via_curl_session` (see curl_session.py): paste a cURL/
     PowerShell command captured from the Download button on Takeout's
     "Manage exports" page. That request is authenticated by the
     browser's own session cookie (unlike a one-time emailed download
     link - confirmed in practice 2026-09-24 that those need a fresh
     interactive sign-in *every single download* and can't be automated
     at all, see the removed `takeout_download_links`/`_download_links`
     history in git log), and the cookie stays valid for repeat use for
     roughly an hour - long enough to fetch every split archive in an
     export by walking Google's numbered filename pattern. Credit:
     adapted from clivewatts/takeout_downloader_script, see
     curl_session.py.
  3. `_sync_drive_folder`: optional continuous alternative to (1) - polls
     Google Drive directly via the Drive API (OAuth, drive.readonly for
     listing/downloading + drive.metadata for the optional cleanup below)
     for new "takeout-*" archives and downloads them in automatically.
     Optionally, once an archive downloaded this way has been *imported*
     (not just downloaded), `_cleanup_drive_file` trashes or permanently
     deletes it from Drive to free up quota for the next scheduled
     export - see CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC.

Known Takeout quirks handled here:
  - Metadata lives in a sidecar `<file>.json` next to each media file, not
    embedded - `photoTakenTime.timestamp` is what we use to file the photo
    under the right `JJJJ/JJJJ-MM/` folder and to set its mtime.
  - For filenames Google considers "too long" the sidecar name gets
    truncated/suffixed inconsistently across Takeout export versions
    (`IMG_20240101.jpg.json`, `IMG_20240101.jpg.suppl.json`,
    `IMG_20240101.jpg.supplemental-metadata.json`, ...) - `_find_sidecar`
    tries several known patterns before falling back to a prefix match.
  - Split exports (`takeout-...-001.zip`, `-002.zip`, ...) are each
    independently valid archives covering part of the library tree; no
    reassembly is needed, they're simply processed one by one.
  - We do NOT rewrite embedded EXIF tags (would need Pillow/piexif, an
    extra dependency) - only the filesystem mtime and the JJJJ/JJJJ-MM
    folder placement are derived from the JSON sidecar. Camera-originated
    files already carry correct EXIF; this mainly matters for
    screenshots/downloads that never had EXIF to begin with.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
import threading
import zipfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from aiohttp import ClientSession
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from ..const import (
    CONF_BANDWIDTH_LIMIT_KBPS,
    CONF_TAKEOUT_CURL_MAX_FILES,
    CONF_TAKEOUT_CURL_SESSION,
    CONF_TAKEOUT_DELETE_AFTER_IMPORT,
    CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC,
    CONF_TAKEOUT_DRIVE_DELETE_PERMANENTLY,
    CONF_TAKEOUT_DRIVE_FOLDER_ID,
    CONF_TAKEOUT_WATCH_DIR,
    CONF_TARGET_DIR,
    DEFAULT_BANDWIDTH_LIMIT_KBPS,
    DEFAULT_TAKEOUT_CURL_MAX_FILES,
    DEFAULT_TAKEOUT_DELETE_AFTER_IMPORT,
    DEFAULT_TAKEOUT_DRIVE_DELETE_AFTER_SYNC,
    DEFAULT_TAKEOUT_DRIVE_DELETE_PERMANENTLY,
    DOMAIN,
    DOWNLOAD_TIMEOUT,
    DRIVE_API_BASE,
    OAUTH2_SCOPES_DRIVE,
    TAKEOUT_ARCHIVE_SUFFIXES,
)
from .base import BackupBackend, BackupStats, SyncStateStore
from .checks import async_check_target_dir, async_check_watch_dir
from .curl_session import CurlSession, parse_curl_session
from .fsutil import dest_dir_for_date, sha256_file, unique_destination
from .throttle import throttled_stream_to_file

_LOGGER = logging.getLogger(__name__)

# Repair issue raised when the captured browser session (see
# _download_via_curl_session below) stops working - expected to happen
# routinely (the cookie is only good for about an hour), not a bug, but
# easy to miss if the only signal is the last_error sensor. See repairs.py
# for the fix flow that lets a fresh cURL/PowerShell command be pasted
# directly from Settings -> System -> Repairs.
def _curl_session_issue_id(entry_id: str) -> str:
    return f"curl_session_expired_{entry_id}"


def curl_session_notification_id(entry_id: str) -> str:
    return f"{DOMAIN}_curl_{entry_id}"


def clear_curl_session_expired(hass: HomeAssistant, entry_id: str) -> None:
    """Withdraw the "session expired" repair issue and notification - after
    a successful download, or once the user has pasted a new session."""
    persistent_notification.async_dismiss(hass, curl_session_notification_id(entry_id))
    ir.async_delete_issue(hass, DOMAIN, _curl_session_issue_id(entry_id))

# Takeout's own non-media files: JSON sidecars (per item, per album
# `metadata.json`, `print-subscriptions.json`, ...) and the
# `archive_browser.html` index at the archive root. Everything else in a
# Google Photos export is user content and gets imported.
#
# Deliberately a blocklist, not a media allowlist: an allowlist silently
# drops every format nobody thought of (RAW like .dng/.cr2/.nef, .mkv,
# .webm, .tif, .avif, .heif, .mts, motion-photo .mp, ...), and because the
# archive is marked processed afterwards, a later run never picks those
# files up again. For a backup, importing one stray file too many is
# harmless; losing a file without a trace is not.
TAKEOUT_METADATA_SUFFIXES = frozenset({".json", ".html", ".htm"})
SIDECAR_PATTERNS = (
    "{name}.json",
    "{name}.suppl.json",
    "{name}.supplemental-metadata.json",
)
# "IMG_1(1).jpg" -> ("IMG_1", "1", ".jpg"), see _find_sidecar.
_DUPLICATE_NAME = re.compile(r"^(.*)\((\d+)\)(\.[^.]+)$")
# Suffix Google Photos appends to an edited copy, per export language. The
# edited copy has no sidecar of its own - it shares the original's.
_EDITED_NAME = re.compile(
    r"^(.*)-(?:edited|bearbeitet|bewerkt|modifié|modificato|editado|redigerad)(\.[^.]+)$",
    re.IGNORECASE,
)

# Extraction happens in a TemporaryDirectory under target_dir/EXTRACT_PARENT
# (see _import_archive). Older versions created EXTRACT_PREFIX dirs directly
# in target_dir; _cleanup_stale_extract_dirs removes leftovers from both.
EXTRACT_PARENT = ".gpb_tmp"
EXTRACT_PREFIX = "gpb_takeout_"

# How long unload/reload waits for an import running in the executor to
# notice the stop request (checked per archive member and per moved file).
IMPORT_STOP_TIMEOUT_SECONDS = 120


class ImportStopped(Exception):
    """The entry is being unloaded - the archive stays unprocessed and is
    imported again by the next run."""


class IncompleteImport(Exception):
    """Some files of an archive could not be imported. The archive is not
    marked processed (and so never deleted), so the next run retries it;
    files that did make it are skipped there via processed_hashes."""


class TakeoutBackend(BackupBackend):
    # Only relevant when Drive sync is enabled - the plain-takeout path
    # never goes through OAuth at all (see config_flow's
    # async_step_takeout_drive_choice, which decides that before any
    # authorize URL is built).
    oauth_scopes = OAUTH2_SCOPES_DRIVE

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        state: SyncStateStore,
        oauth_session: config_entry_oauth2_flow.OAuth2Session | None = None,
        on_progress: Callable[[BackupStats], None] | None = None,
    ) -> None:
        """`oauth_session` is only set when Drive sync is enabled - see
        backends/__init__.py::async_create_backend."""
        super().__init__(hass, entry, state, on_progress)
        self._oauth = oauth_session
        # Executor threads can't be cancelled: when the entry unloads while
        # an archive is being extracted/moved, the run task is cancelled but
        # the import thread would keep going - moving files the reloaded
        # entry imports a second time, out of a directory that entry's
        # stale-dir cleanup deletes underneath it. async_terminate sets
        # _stop_requested (checked by the import loops) and waits on
        # _import_idle until the thread has actually returned.
        self._stop_requested = threading.Event()
        self._import_idle = threading.Event()
        self._import_idle.set()

    async def async_terminate(self) -> None:
        """Stop an in-flight archive import and wait until its thread is done."""
        self._stop_requested.set()
        finished = await self.hass.async_add_executor_job(
            self._import_idle.wait, IMPORT_STOP_TIMEOUT_SECONDS
        )
        if not finished:
            _LOGGER.warning(
                "Archive import did not stop within %ss of unload",
                IMPORT_STOP_TIMEOUT_SECONDS,
            )

    async def async_validate(self) -> None:
        await async_check_target_dir(self.hass, self.entry.data[CONF_TARGET_DIR])
        await async_check_watch_dir(self.hass, self.entry.data[CONF_TAKEOUT_WATCH_DIR])
        if self._oauth is not None:
            await self._oauth.async_ensure_token_valid()

    async def async_run_backup(self) -> BackupStats:
        stats = BackupStats()
        watch_dir = Path(self.entry.data[CONF_TAKEOUT_WATCH_DIR])
        target_dir = self.entry.data[CONF_TARGET_DIR]
        delete_local_after = self._option(
            CONF_TAKEOUT_DELETE_AFTER_IMPORT, DEFAULT_TAKEOUT_DELETE_AFTER_IMPORT
        )
        delete_drive_after = self._option(
            CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC, DEFAULT_TAKEOUT_DRIVE_DELETE_AFTER_SYNC
        )

        # Download and import now run concurrently rather than as two
        # strictly separate phases (download everything, THEN import
        # everything) - a producer/consumer pair over `queue`, so archive 2
        # can start downloading while archive 1 is already being
        # extracted/moved, instead of import sitting idle until every
        # single archive has finished downloading first. Both download
        # sources only ever add files to watch_dir and then put the
        # resulting Path onto the queue - the consumer below treats an
        # archive exactly the same regardless of which source (or manual
        # drop, picked up as "pre-existing" just below) produced it, so
        # there's exactly one import code path.
        queue: asyncio.Queue[Path | None] = asyncio.Queue()

        pre_existing = await self.hass.async_add_executor_job(self._list_new_archives, watch_dir)
        for archive in pre_existing:
            queue.put_nowait(archive)
        stats.archives_total = len(pre_existing)
        # Runs are serialized per entry, so any extraction dir still on disk
        # at this point belongs to a run that was interrupted.
        await self.hass.async_add_executor_job(_cleanup_stale_extract_dirs, Path(target_dir))

        async def _produce() -> None:
            try:
                await self._download_via_curl_session(watch_dir, stats, queue)
                await self._sync_drive_folder(watch_dir, stats, queue)
            finally:
                # Sentinel: tells the consumer no more archives are coming,
                # so it stops once it has drained what's already queued.
                # In `finally` because a producer can raise (a revoked
                # Drive token, say) - without the sentinel the consumer
                # would wait on the queue forever as an orphaned task,
                # still importing in the background alongside the next run.
                queue.put_nowait(None)

        # Archives imported in an earlier run whose Drive copy was never
        # cleaned up: the first run used to look names up in a dict that
        # was never the one stored in state (see _forget_drive_file), so
        # every archive of a user's first - and biggest - export stayed
        # in Drive for good. Settle those before importing anything new.
        processed_before = set(self.state.get("processed_archives", []))
        for name in list(self.state.get("drive_file_id_by_name", {})):
            if name in processed_before:
                await self._forget_drive_file(name, stats, delete_drive_after)

        async def _consume() -> None:
            while True:
                archive = await queue.get()
                if archive is None:
                    return

                _LOGGER.info("Importing Takeout archive: %s", archive)
                stats.extract_archive = archive.name
                # extract_action itself is set by _extract/_import_archive's
                # move loop just below (they run in the executor thread and
                # know which of the two sub-phases they're actually in) -
                # reporting extract_archive alone here still lets the
                # activity sensor show "archive N of M" the instant this
                # archive starts, without waiting for that first threadsafe
                # report to land.
                self._report_progress(stats)
                try:
                    await self.hass.async_add_executor_job(
                        self._import_archive, archive, target_dir, stats
                    )
                except (zipfile.BadZipFile, tarfile.ReadError) as err:
                    # A truncated/corrupted download, not a transient
                    # problem retrying the same bytes would fix - left in
                    # place, every future run finds this exact file again
                    # via _list_new_archives and fails identically forever.
                    # Get it out of the way (still absent from
                    # processed_archives), so the next run's download
                    # loops treat it as never-downloaded and fetch a fresh
                    # copy - see _discard_corrupt_archive.
                    where = await self._discard_corrupt_archive(archive, delete_local_after)
                    stats.errors.append(
                        f"{archive.name}: corrupt archive ({err}) - {where}. If it "
                        "came from Drive sync or the captured session, it is "
                        "downloaded again on the next run."
                    )
                    _reset_extract_progress(stats)
                    continue
                except Exception as err:  # noqa: BLE001
                    stats.errors.append(f"{archive.name}: {err}")
                    _reset_extract_progress(stats)
                    if self._stop_requested.is_set():
                        return
                    continue

                processed_archives: list[str] = self.state.get("processed_archives", [])
                processed_archives.append(archive.name)
                self.state.set("processed_archives", processed_archives)
                # Persist now, not only at the end of the run: a multi-day
                # first import is exactly when HA restarts or the entry
                # reloads, and a lost processed_hashes/processed_archives
                # means the next run imports everything again as `_1`
                # duplicates (the files themselves were already moved).
                self.state.request_save()
                stats.archives_done += 1
                _reset_extract_progress(stats)
                self._report_progress(stats)

                # Only clean up from Drive *after* a successful import,
                # never right after download - an archive that downloaded
                # fine but failed to extract/import must stay in Drive so
                # it isn't lost.
                await self._forget_drive_file(archive.name, stats, delete_drive_after)

                if delete_local_after:
                    await self.hass.async_add_executor_job(archive.unlink, True)

        # return_exceptions so a failing producer doesn't return early and
        # leave the consumer running detached: wait for both, then surface
        # the first failure (e.g. a revoked token, for the reauth flow).
        results = await asyncio.gather(_produce(), _consume(), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return stats

    # -- cURL/PowerShell captured session (cookie-authenticated, no OAuth) ---

    async def _download_via_curl_session(
        self, watch_dir: Path, stats: BackupStats, queue: asyncio.Queue[Path | None]
    ) -> None:
        """Fetch every archive in a Takeout export using a session cookie
        captured from the browser (see curl_session.py). Credit:
        clivewatts/takeout_downloader_script - see the module docstring
        above and curl_session.py.

        Each archive is put on `queue` the moment its own download
        completes, so async_run_backup's consumer can start
        extracting/importing it right away, concurrently with this method
        moving on to download the next one - see async_run_backup."""
        raw = self._option(CONF_TAKEOUT_CURL_SESSION, "") or ""
        if not raw.strip():
            return

        session_info = parse_curl_session(raw)
        if session_info is None:
            stats.errors.append(
                "Could not parse takeout_curl_session - it needs a cookie and "
                "an https:// download URL on a Google host. Paste the full "
                "cURL or PowerShell command exactly as copied from DevTools "
                "(Network tab, right-click the Download request, "
                "Copy as cURL/Copy as PowerShell). See README."
            )
            return

        # A session of its own rather than Home Assistant's shared one: these
        # requests carry the Google account's cookies, and a Set-Cookie from
        # Google or a redirect target would otherwise land in the cookie jar
        # every integration shares. Its jar lives for this one run.
        # detach(), not close(): Home Assistant's sessions share one
        # connector, which close() would shut for everybody.
        http_session = async_create_clientsession(self.hass, auto_cleanup=False)
        try:
            await self._download_curl_archives(
                session_info, http_session, watch_dir, stats, queue
            )
        finally:
            http_session.detach()

    async def _download_curl_archives(
        self,
        session_info: CurlSession,
        http_session: ClientSession,
        watch_dir: Path,
        stats: BackupStats,
        queue: asyncio.Queue[Path | None],
    ) -> None:
        """The download loop of _download_via_curl_session."""
        max_files = int(
            self._option(CONF_TAKEOUT_CURL_MAX_FILES, DEFAULT_TAKEOUT_CURL_MAX_FILES)
        )
        limit_kbps = self._option(CONF_BANDWIDTH_LIMIT_KBPS, DEFAULT_BANDWIDTH_LIMIT_KBPS)
        headers = {
            "Cookie": session_info.cookie,
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            ),
        }
        # Archives already fully imported (and, since takeout_delete_after_import,
        # already deleted from watch_dir) are no longer caught by dest.exists()
        # below - without this they'd be re-downloaded from Google on every run.
        processed = set(self.state.get("processed_archives", []))

        consecutive_404 = 0
        seq = 1
        while seq <= max_files and consecutive_404 < 3:
            await self._wait_if_paused()
            name = session_info.filename(seq)
            dest = watch_dir / name
            if name in processed or await self.hass.async_add_executor_job(dest.exists):
                # Already downloaded (this run or a previous one) -
                # throttled_stream_to_file only ever leaves a complete
                # file at this path, never a partial one, see throttle.py.
                seq += 1
                consecutive_404 = 0
                continue

            url = session_info.url(seq)
            try:
                async with http_session.get(
                    url, headers=headers, allow_redirects=True, timeout=DOWNLOAD_TIMEOUT
                ) as resp:
                    if resp.status == 404:
                        consecutive_404 += 1
                        seq += 1
                        continue
                    if resp.status in (401, 403) or "accounts.google" in str(resp.url):
                        stats.errors.append(
                            f"Google session expired while downloading {name} - "
                            "capture a fresh cURL/PowerShell command (click "
                            "Download again in Manage exports, DevTools -> "
                            "Network -> Copy as cURL) and paste it into "
                            "takeout_curl_session. Already-downloaded files "
                            "are kept, the next run resumes from here."
                        )
                        self._raise_curl_session_expired_issue()
                        return
                    resp.raise_for_status()
                    if "html" in resp.headers.get("Content-Type", "").lower():
                        stats.errors.append(
                            f"{name}: response is an HTML page rather than an "
                            "archive - the session has likely expired, see "
                            "above."
                        )
                        self._raise_curl_session_expired_issue()
                        return
                    _LOGGER.info(
                        "Downloading Takeout archive via captured session: %s", name
                    )
                    stats.download_archive = name
                    stats.download_bytes_done = 0
                    try:
                        stats.download_bytes_total = int(
                            resp.headers["Content-Length"]
                        )
                    except (KeyError, ValueError):
                        # Chunked/compressed responses may not carry one -
                        # the activity sensor just shows bytes done with no
                        # percentage then, rather than failing the download.
                        stats.download_bytes_total = None
                    self._report_progress(stats)

                    def _on_chunk(done: int) -> None:
                        stats.download_bytes_done = done
                        self._report_progress(stats)

                    await throttled_stream_to_file(
                        resp,
                        dest,
                        self.hass,
                        limit_kbps,
                        on_progress=_on_chunk,
                        pause_event=self.download_resume,
                    )
                    # A chunk just downloaded successfully with this
                    # cookie - any previously-raised "session expired"
                    # repair issue and persistent notification no longer apply.
                    clear_curl_session_expired(self.hass, self.entry.entry_id)
            except Exception as err:  # noqa: BLE001 - surfaced via sensor
                stats.errors.append(f"{name}: {err}")
                stats.download_archive = None
                return

            stats.archives_total += 1
            await queue.put(dest)
            consecutive_404 = 0
            seq += 1

        stats.download_archive = None

    def _raise_curl_session_expired_issue(self) -> None:
        issue_id = _curl_session_issue_id(self.entry.entry_id)
        # Notify once per expiry, not on every scheduled run while the
        # (persistent) repair issue is still open. The notification is
        # dismissed again by the repair flow, the options flow and the next
        # successful download, see dismiss_curl_session_notification.
        already_raised = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id) is not None
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            _curl_session_issue_id(self.entry.entry_id),
            is_fixable=True,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="curl_session_expired",
            translation_placeholders={"title": self.entry.title},
            data={"entry_id": self.entry.entry_id},
        )
        if already_raised:
            return
        persistent_notification.async_create(
            self.hass,
            f"Google Takeout browser session expired for '{self.entry.title}'. "
            "Please copy a fresh cURL or PowerShell command from DevTools on takeout.google.com "
            "and update it under System -> Repairs or in the integration options.",
            title="Google Photos Backup: session expired",
            notification_id=curl_session_notification_id(self.entry.entry_id),
        )

    def _list_new_archives(self, watch_dir: Path) -> list[Path]:
        processed = set(self.state.get("processed_archives", []))
        found = [
            p
            for p in sorted(watch_dir.iterdir())
            if p.is_file()
            and p.name not in processed
            and any(p.name.lower().endswith(suf) for suf in TAKEOUT_ARCHIVE_SUFFIXES)
        ]
        return found

    # -- Google Drive folder sync (OAuth, drive.readonly + drive.metadata) ---

    async def _sync_drive_folder(
        self, watch_dir: Path, stats: BackupStats, queue: asyncio.Queue[Path | None]
    ) -> None:
        """Puts each newly-downloaded archive on `queue` as soon as it
        finishes, same as _download_via_curl_session - see there and
        async_run_backup for why."""
        if self._oauth is None:
            return
        await self._oauth.async_ensure_token_valid()

        folder_id = self._option(CONF_TAKEOUT_DRIVE_FOLDER_ID, "") or None
        limit_kbps = self._option(CONF_BANDWIDTH_LIMIT_KBPS, DEFAULT_BANDWIDTH_LIMIT_KBPS)
        downloaded_ids: list[str] = self.state.get("downloaded_drive_file_ids", [])

        # 'me' in owners: without it, files.list also returns everything
        # *shared with* the user - anyone could share a "takeout-x.zip"
        # with them and have it downloaded and imported into the library.
        # Takeout's scheduled exports always land in the user's own Drive.
        query = "name contains 'takeout-' and trashed = false and 'me' in owners"
        if folder_id:
            query += f" and {_drive_query_literal(folder_id)} in parents"

        files: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            params = {
                "q": query,
                "fields": "nextPageToken, files(id, name, size)",
                "pageSize": 100,
                "spaces": "drive",
            }
            if page_token:
                params["pageToken"] = page_token
            try:
                resp = await self._oauth.async_request("GET", f"{DRIVE_API_BASE}/files", params=params)
                resp.raise_for_status()
                payload = await resp.json()
            except Exception as err:  # noqa: BLE001
                stats.errors.append(f"Drive query failed: {err}")
                return
            files.extend(payload.get("files", []))
            page_token = payload.get("nextPageToken")
            if not page_token:
                break

        for drive_file in files:
            file_id = drive_file.get("id")
            name = drive_file.get("name", "")
            drive_size = drive_file.get("size")
            if not file_id or file_id in downloaded_ids:
                continue
            if not any(name.lower().endswith(suf) for suf in TAKEOUT_ARCHIVE_SUFFIXES):
                continue
            if not _is_plain_filename(name):
                # Drive allows "/" in names - joined onto watch_dir as-is,
                # "../../x/takeout-1.zip" or "/abs/takeout-1.zip" would be
                # written (and a mismatching file there deleted) outside it.
                stats.errors.append(
                    f"Skipped Drive file {name!r}: not a plain file name"
                )
                continue

            await self._wait_if_paused()
            dest = watch_dir / name
            if await self.hass.async_add_executor_job(dest.exists):
                if await self.hass.async_add_executor_job(
                    self._local_file_matches_drive_size, dest, drive_size
                ):
                    # Already on disk from a previous run that crashed/
                    # restarted before recording state, and the size on
                    # disk matches what Drive reports - trust the existing
                    # file over re-downloading a potentially huge archive.
                    downloaded_ids.append(file_id)
                    self.state.set("downloaded_drive_file_ids", downloaded_ids)
                    self._remember_drive_file(name, file_id)
                    continue
                # Exists but doesn't match Drive's reported size - most
                # likely a truncated download from a crash mid-write.
                # Trusting it would silently and permanently skip backing
                # up this archive (see issue #2): discard and re-download.
                _LOGGER.warning(
                    "Existing file %s does not match the file size reported by "
                    "Drive (most likely an aborted download) - downloading it again.",
                    name,
                )
                await self.hass.async_add_executor_job(dest.unlink)

            _LOGGER.info("Downloading Takeout archive from Google Drive: %s", name)
            try:
                resp = await self._oauth.async_request(
                    "GET",
                    f"{DRIVE_API_BASE}/files/{file_id}",
                    params={"alt": "media"},
                    timeout=DOWNLOAD_TIMEOUT,
                )
                resp.raise_for_status()
                await throttled_stream_to_file(
                    resp, dest, self.hass, limit_kbps, pause_event=self.download_resume
                )
            except Exception as err:  # noqa: BLE001
                stats.errors.append(f"Drive download of {name} failed: {err}")
                await self.hass.async_add_executor_job(dest.unlink, True)
                continue

            downloaded_ids.append(file_id)
            self.state.set("downloaded_drive_file_ids", downloaded_ids)
            self._remember_drive_file(name, file_id)
            stats.archives_total += 1
            await queue.put(dest)

    @staticmethod
    def _local_file_matches_drive_size(dest: Path, drive_size: str | int | None) -> bool:
        """Compare an existing local file's size against what Drive
        reported for it, to distinguish "fully downloaded, only the state
        write was missed" from "crashed mid-download, file is truncated".

        `drive_size` is whatever `files.list`'s `size` field returned -
        normally a numeric string, but treated defensively since it's
        external API data. If Drive didn't report a size at all, falls
        back to trusting existence (the pre-fix behavior), rather than
        being stricter than the API itself.
        """
        if drive_size is None:
            return True
        try:
            return dest.stat().st_size == int(drive_size)
        except (OSError, TypeError, ValueError):
            return False

    def _remember_drive_file(self, name: str, file_id: str) -> None:
        """Record which Drive file a watch_dir archive came from, so
        _cleanup_drive_file can find it again once the archive has been
        successfully imported (see async_run_backup)."""
        name_map: dict[str, str] = self.state.get("drive_file_id_by_name", {})
        name_map[name] = file_id
        self.state.set("drive_file_id_by_name", name_map)

    async def _forget_drive_file(self, name: str, stats: BackupStats, cleanup: bool) -> None:
        """Drop a successfully imported archive from drive_file_id_by_name
        and, if `cleanup`, trash/delete its Drive copy.

        Reads the map from state on every call rather than holding on to
        one dict for the whole run: when the key doesn't exist yet,
        state.get() returns a fresh default each time, so a dict captured
        at the start of the first run never saw what _remember_drive_file
        stored during it."""
        name_map: dict[str, str] = self.state.get("drive_file_id_by_name", {})
        file_id = name_map.pop(name, None)
        if file_id is None:
            return
        self.state.set("drive_file_id_by_name", name_map)
        if cleanup:
            await self._cleanup_drive_file(file_id, name, stats)

    async def _discard_corrupt_archive(self, archive: Path, delete: bool) -> str:
        """Move a corrupt archive out of the way so it gets downloaded again,
        and return a short description of what happened to it.

        Deleted only when the user opted into takeout_delete_after_import -
        a manually placed archive can't be re-fetched by us, so by default
        it's renamed to `<name>.corrupt` (no longer matched by
        _list_new_archives) for the user to inspect or remove.

        A Drive-synced archive is also dropped from downloaded_drive_file_ids:
        _sync_drive_folder skips every ID in there, so without this the
        archive would never be downloaded again despite the error saying
        so."""
        if delete:
            await self.hass.async_add_executor_job(archive.unlink, True)
            where = "deleted"
        else:
            quarantine = archive.with_name(archive.name + ".corrupt")
            await self.hass.async_add_executor_job(os.replace, archive, quarantine)
            where = f"moved to {quarantine.name}"

        file_id = self.state.get("drive_file_id_by_name", {}).get(archive.name)
        downloaded_ids: list[str] = self.state.get("downloaded_drive_file_ids", [])
        if file_id is not None and file_id in downloaded_ids:
            downloaded_ids.remove(file_id)
            self.state.set("downloaded_drive_file_ids", downloaded_ids)
        return where

    async def _cleanup_drive_file(self, file_id: str, name: str, stats: BackupStats) -> None:
        """Trash (default) or permanently delete an archive from Drive
        after it has been successfully imported. Only called when
        CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC is on - see async_run_backup.
        """
        if self._oauth is None:
            # Only reachable if an archive was recorded in
            # drive_file_id_by_name while Drive sync was on and the entry
            # was later reconfigured without it. Nothing to clean up
            # against, and definitely not worth raising over.
            return

        permanently = self._option(
            CONF_TAKEOUT_DRIVE_DELETE_PERMANENTLY, DEFAULT_TAKEOUT_DRIVE_DELETE_PERMANENTLY
        )
        try:
            if permanently:
                resp = await self._oauth.async_request("DELETE", f"{DRIVE_API_BASE}/files/{file_id}")
                if resp.status == 403:
                    # files.delete only accepts the full `drive` scope (or
                    # drive.file/drive.appdata, which don't cover files
                    # Takeout created) - this integration deliberately
                    # requests drive.metadata instead, which is enough to
                    # trash but not to delete. Trash is the next best thing.
                    stats.errors.append(
                        f"{name}: Google refused permanent deletion (it needs the "
                        "full 'drive' scope, which this integration does not "
                        "request) - moved to Drive's trash instead."
                    )
                    permanently = False
            if not permanently:
                resp = await self._oauth.async_request(
                    "PATCH", f"{DRIVE_API_BASE}/files/{file_id}", json={"trashed": True}
                )
            if resp.status != 404:  # 404 = already gone, nothing to do
                resp.raise_for_status()
            _LOGGER.info(
                "Takeout archive in Google Drive %s: %s",
                "permanently deleted" if permanently else "moved to trash",
                name,
            )
        except Exception as err:  # noqa: BLE001 - surfaced via sensor, file just stays in Drive
            stats.errors.append(f"Cleaning up {name} in Drive failed: {err}")

    # -- archive import (blocking, runs in executor) -------------------------

    def _import_archive(self, archive: Path, target_dir: str, stats: BackupStats) -> None:
        if self._stop_requested.is_set():
            raise ImportStopped("unload requested, import skipped")
        self._import_idle.clear()
        try:
            self._import_archive_unguarded(archive, target_dir, stats)
        finally:
            self._import_idle.set()

    def _raise_if_stopped(self) -> None:
        if self._stop_requested.is_set():
            raise ImportStopped("unload requested - imported again on the next run")

    def _import_archive_unguarded(
        self, archive: Path, target_dir: str, stats: BackupStats
    ) -> None:
        # Extracted under target_dir deliberately, NOT the OS default tmp
        # location: Home Assistant OS mounts /tmp as tmpfs (RAM-backed),
        # which is nowhere near big enough for a 50 GB+ Takeout archive
        # regardless of how much space the actual target disk has
        # (confirmed 2026-09-24: extraction failed with "only 3918 MiB
        # available" while the target disk had 1.6+ TB free). Extracting
        # on target_dir's filesystem also means the final shutil.move()
        # below is a same-filesystem rename instead of a slow
        # cross-filesystem copy when target_dir is a network mount.
        # Inside the hidden EXTRACT_PARENT rather than directly in
        # target_dir, so a half-extracted archive never shows up as an
        # album in photo viewers - see _cleanup_stale_extract_dirs.
        parent = Path(target_dir) / EXTRACT_PARENT
        parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=EXTRACT_PREFIX, dir=parent) as tmp:
            tmp_path = Path(tmp)
            self._check_free_space(archive, tmp_path)
            self._extract(archive, tmp_path, stats)
            media_files: list[Path] = []
            json_by_dir: dict[Path, list[Path]] = {}
            for p in tmp_path.rglob("*"):
                if not p.is_file():
                    continue
                if _is_takeout_content(p):
                    media_files.append(p)
                elif p.suffix.lower() == ".json":
                    json_by_dir.setdefault(p.parent, []).append(p)
            stats.extract_action = "moving"
            stats.import_files_total = len(media_files)
            stats.import_files_done = 0
            self._report_progress_threadsafe(stats)
            failed = 0
            for i, media_file in enumerate(media_files, 1):
                self._raise_if_stopped()
                # One bad file must not abort the rest of the archive - but
                # it must not be lost either: see IncompleteImport below.
                try:
                    self._import_media_file(
                        media_file, target_dir, stats, json_by_dir.get(media_file.parent, [])
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.error("Failed to import media file %s: %s", media_file, err)
                    stats.errors.append(f"{media_file.name}: import failed ({err})")
                    failed += 1
                stats.import_files_done = i
                # See _extract's identical throttle for why every-50th
                # rather than every file.
                if i % 50 == 0 or i == len(media_files):
                    self._report_progress_threadsafe(stats)
            if failed:
                raise IncompleteImport(
                    f"{failed} of {len(media_files)} files could not be imported - "
                    "the archive is kept and retried on the next run"
                )

    @staticmethod
    def _check_free_space(archive: Path, extract_dir: Path) -> None:
        """Fail fast with a clear message if the extraction target is
        obviously too small for this archive.

        Without this the extraction still fails safely (the
        TemporaryDirectory context manager cleans up, and the archive
        isn't marked processed, so it's retried next run) - but only
        with a bare OSError: [Errno 28] surfaced on the last_error
        sensor, which reads like a bug rather than "your disk is full".

        Uses the compressed archive size as the estimate, times a
        modest safety factor. Takeout archives are overwhelmingly
        already-compressed JPEG/MP4 payloads, so uncompressed size is
        close to compressed size - deliberately not trying to read the
        real uncompressed size from the archive headers, which would
        mean opening every archive twice. This is a cheap sanity check
        for the obvious case, not a guarantee.
        """
        try:
            archive_size = archive.stat().st_size
        except OSError:
            return  # Can't tell - let the extraction itself decide.
        TakeoutBackend._require_free_space(archive.name, int(archive_size * 1.2), extract_dir)

    @staticmethod
    def _require_free_space(name: str, required: int, extract_dir: Path) -> None:
        try:
            free = shutil.disk_usage(extract_dir).free
        except OSError:
            return  # Can't tell - let the extraction itself decide.
        if free < required:
            raise ValueError(
                f"Not enough free disk space to extract: {name} needs "
                f"about {required // (1024 * 1024)} MiB, but only "
                f"{free // (1024 * 1024)} MiB are available under {extract_dir}. The "
                "archive is left in place and retried on the next run."
            )

    def _extract(self, archive: Path, dest: Path, stats: BackupStats) -> None:
        """Unpack `archive` into `dest`, reporting member-count progress
        along the way (extract_files_done/extract_files_total) - the
        member count is known upfront from the archive's own index,
        unlike the download's byte total which depends on the server
        sending Content-Length. Reported every 50th member rather than
        every single one: a 20k+-member archive would otherwise mean
        20k+ thread hops onto the event loop for no visible UI benefit,
        since PROGRESS_MIN_INTERVAL_SECONDS already throttles what
        actually gets written to the sensors."""
        stats.extract_action = "extracting"
        name = archive.name.lower()
        if name.endswith(".zip"):
            # zipfile has sanitized member paths (strips '..'/absolute
            # components) in the stdlib for a long time - no extra check
            # needed here, unlike tarfile below.
            with zipfile.ZipFile(archive) as zf:
                members = zf.infolist()
                # The real uncompressed total from the central directory
                # (zipfile enforces each member's declared size while
                # extracting) - catches a zip bomb, which the compressed-
                # size estimate in _check_free_space can't.
                self._require_free_space(
                    archive.name, sum(m.file_size for m in members), dest
                )
                stats.extract_files_total = len(members)
                stats.extract_files_done = 0
                self._report_progress_threadsafe(stats)
                for i, member in enumerate(members, 1):
                    self._raise_if_stopped()
                    zf.extract(member, dest)
                    stats.extract_files_done = i
                    if i % 50 == 0 or i == len(members):
                        self._report_progress_threadsafe(stats)
        elif name.endswith(".tgz") or name.endswith(".tar.gz"):
            # tarfile has no per-member extraction loop worth exposing
            # here (_safe_tar_extractall hands the whole archive to
            # extractall(filter="data")), so only a before/after report
            # rather than the zip path's granular one.
            with tarfile.open(archive, "r:gz") as tf:
                tar_members = tf.getmembers()
                # getmembers() already had to read the whole stream; the
                # declared sizes are enforced by tarfile on extraction.
                self._require_free_space(
                    archive.name, sum(m.size for m in tar_members), dest
                )
                stats.extract_files_total = len(tar_members)
                stats.extract_files_done = 0
                self._report_progress_threadsafe(stats)
                _safe_tar_extractall(tf, dest)
                stats.extract_files_done = stats.extract_files_total
                self._report_progress_threadsafe(stats)
        else:
            raise ValueError(f"Unknown archive format: {archive.name}")

    def _import_media_file(
        self,
        media_file: Path,
        target_dir: str,
        stats: BackupStats,
        json_candidates: list[Path] | None = None,
    ) -> None:
        digest = sha256_file(media_file)
        if digest in self.state.processed_hashes:
            stats.files_skipped += 1
            return

        taken_at = self._resolve_taken_at(media_file, json_candidates)
        dest_dir = dest_dir_for_date(target_dir, taken_at)
        dest = unique_destination(dest_dir, media_file.name)
        shutil.move(str(media_file), str(dest))
        ts = taken_at.timestamp()
        os.utime(dest, (ts, ts))

        self.state.add_processed_hash(digest)
        stats.files_downloaded += 1
        stats.bytes_downloaded += dest.stat().st_size

    def _resolve_taken_at(
        self, media_file: Path, json_candidates: list[Path] | None = None
    ) -> datetime:
        sidecar = self._find_sidecar(media_file, json_candidates)
        if sidecar is not None:
            try:
                payload = json.loads(sidecar.read_text(encoding="utf-8"))
                ts = int(payload["photoTakenTime"]["timestamp"])
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            # TypeError (not a dict), OverflowError/OSError (timestamp out of
            # range): one odd sidecar must not fail - and on every later run
            # re-fail - the import of the whole archive.
            except (KeyError, ValueError, TypeError, OverflowError, OSError):
                _LOGGER.debug("Sidecar %s has no usable timestamp", sidecar)

        # Fall back to whatever mtime the archive gave the extracted file
        # (usually the archive creation time, not the photo date - better
        # than nothing, and logged so the misfiled date can be traced).
        _LOGGER.warning(
            "%s: no sidecar timestamp found, falling back to file mtime", media_file.name
        )
        return datetime.fromtimestamp(media_file.stat().st_mtime, tz=timezone.utc)

    @staticmethod
    def _find_sidecar(
        media_file: Path, json_candidates: list[Path] | None = None
    ) -> Path | None:
        """`json_candidates`: the *.json files in media_file's directory, if
        the caller already has them (see _import_archive) - globbing the
        directory again for every single file made large album folders
        quadratic."""
        directory = media_file.parent
        for pattern in SIDECAR_PATTERNS:
            candidate = directory / pattern.replace("{name}", media_file.name)
            if candidate.is_file():
                return candidate

        # Duplicate names: Takeout stores a second "IMG_1.jpg" as
        # "IMG_1(1).jpg", but puts the counter at the *end* of the sidecar
        # name ("IMG_1.jpg(1).json", "IMG_1.jpg.supplemental-metadata(1).json").
        # The prefix fallback below can't tell those apart and would give
        # the duplicate the original's date.
        dup = _DUPLICATE_NAME.match(media_file.name)
        if dup is not None:
            stem, counter, suffix = dup.groups()
            for pattern in SIDECAR_PATTERNS:
                sidecar = pattern.replace("{name}", f"{stem}{suffix}")
                candidate = directory / f"{sidecar[: -len('.json')]}({counter}).json"
                if candidate.is_file():
                    return candidate

        # Edited copies ("IMG_1-edited.jpg", "-bearbeitet" in German
        # exports) have no sidecar of their own; they share the original's.
        # The prefix fallback below only finds it when the original's name
        # shares 8+ characters, so e.g. "EFFECTS-bearbeitet.jpg" missed it.
        # (It can't help when Takeout put the sidecar into a different
        # split archive than the media file - nothing here can.)
        edited = _EDITED_NAME.match(media_file.name)
        if edited is not None:
            original = Path(media_file.parent, "".join(edited.groups()))
            return TakeoutBackend._find_sidecar(original, json_candidates)

        # Truncated-filename fallback: Takeout sometimes shortens the
        # sidecar's stem so it no longer matches the media filename
        # exactly. Pick the *.json in the same directory whose name shares
        # the longest prefix with the media filename, if any share at
        # least 8 characters (avoids matching an unrelated sidecar).
        if json_candidates is None:
            json_candidates = list(directory.glob("*.json"))
        best: Path | None = None
        best_len = 7
        for candidate in json_candidates:
            prefix_len = _common_prefix_len(candidate.stem, media_file.name)
            if prefix_len > best_len:
                best_len = prefix_len
                best = candidate
        return best


def _is_plain_filename(name: str) -> bool:
    """True for a bare file name: no directory part, no traversal, nothing
    that Path joining could turn into a different location."""
    return (
        bool(name)
        and name not in (".", "..")
        and "\\" not in name
        and "\x00" not in name
        and PurePosixPath(name).name == name
    )


def _drive_query_literal(value: str) -> str:
    """Quote a value as a Drive API query string literal - backslash and
    single quote have to be escaped, otherwise a folder ID containing them
    breaks out of the literal and changes the query."""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _cleanup_stale_extract_dirs(target_dir: Path) -> None:
    """Remove extraction dirs left behind by an interrupted run (HA restart
    or reload mid-import: TemporaryDirectory's cleanup never ran).

    Safe to delete: an archive is only marked processed - and only then
    deleted with takeout_delete_after_import - once its import completed,
    so whatever an interrupted extraction held is still in its archive and
    gets imported again from there. Its contents can also be partial (the
    member being written when the run died is truncated), so importing
    from these dirs instead would be wrong.
    """
    candidates = [*target_dir.glob(f"{EXTRACT_PREFIX}*")]
    parent = target_dir / EXTRACT_PARENT
    if parent.is_dir():
        candidates += parent.glob(f"{EXTRACT_PREFIX}*")
    for path in candidates:
        if not path.is_dir() or path.is_symlink():
            continue
        _LOGGER.warning("Removing leftover extraction directory from an interrupted run: %s", path)
        shutil.rmtree(path, ignore_errors=True)


def _is_takeout_content(path: Path) -> bool:
    """True for anything in an extracted archive that should be backed up -
    i.e. everything except Takeout's own metadata files, see
    TAKEOUT_METADATA_SUFFIXES."""
    return path.suffix.lower() not in TAKEOUT_METADATA_SUFFIXES


def _common_prefix_len(a: str, b: str) -> int:
    n = 0
    for ca, cb in zip(a, b):
        if ca != cb:
            break
        n += 1
    return n


def _reset_extract_progress(stats: BackupStats) -> None:
    """Back to "idle" on the extract track once an archive is done (or failed)."""
    stats.extract_archive = None
    stats.extract_action = None
    stats.extract_files_done = stats.extract_files_total = 0
    stats.import_files_done = stats.import_files_total = 0


def _safe_tar_extractall(tf: tarfile.TarFile, dest: Path) -> None:
    """Extract a tar archive without letting any member land outside `dest`
    (path traversal / "Zip Slip" for tar, CVE-2007-4559).

    Takeout .tgz archives can reach this code via Drive sync, not just
    manually placed files, so this can't rely on "Google is trusted".
    `filter="data"` (PEP 706) rejects traversal, absolute paths, links
    pointing outside `dest`, device files and dangerous permission bits.
    Passed explicitly rather than relying on Python 3.14 making it the
    default; every Python Home Assistant supports has it.
    """
    tf.extractall(dest, filter="data")
