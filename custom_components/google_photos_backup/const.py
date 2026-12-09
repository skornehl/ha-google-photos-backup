"""Constants for the Google Photos Backup integration."""
from __future__ import annotations

from typing import Final

from aiohttp import ClientTimeout
from homeassistant.const import Platform

DOMAIN: Final = "google_photos_backup"

# --- Backend selection -----------------------------------------------------
CONF_BACKEND: Final = "backend"
BACKEND_LIBRARY_API: Final = "library_api"
BACKEND_RCLONE: Final = "rclone"
BACKEND_TAKEOUT: Final = "takeout"
BACKENDS: Final = (BACKEND_LIBRARY_API, BACKEND_RCLONE, BACKEND_TAKEOUT)

# --- Common options ----------------------------------------------------------
CONF_TARGET_DIR: Final = "target_dir"
CONF_SYNC_INTERVAL_MINUTES: Final = "sync_interval_minutes"
DEFAULT_SYNC_INTERVAL_MINUTES: Final = 60
MIN_SYNC_INTERVAL_MINUTES: Final = 5

# --- Bandwidth throttling ------------------------------------------------------
# Applies to every backend that can transfer bytes itself: library_api
# always can, takeout can when Drive sync is enabled (see below); rclone
# passes it straight through as its own --bwlimit flag.
CONF_BANDWIDTH_LIMIT_KBPS: Final = "bandwidth_limit_kbps"
DEFAULT_BANDWIDTH_LIMIT_KBPS: Final = 0  # 0 = unlimited
# Concurrent item downloads within one run (issue #20). Modest on purpose:
# Google's per-user rate limits for the Picker API aren't documented in a
# form we can tune against, and the win from more parallelism flattens out
# quickly once the connection - not latency - is the bottleneck. The
# bandwidth limit stays a *total* across workers via a shared
# BandwidthPacer, so raising this never multiplies the configured cap.
CONF_DOWNLOAD_CONCURRENCY: Final = "download_concurrency"
DEFAULT_DOWNLOAD_CONCURRENCY: Final = 3
MAX_DOWNLOAD_CONCURRENCY: Final = 8

DOWNLOAD_CHUNK_SIZE: Final = 65536  # 64 KiB per network read while streaming
DRIVE_DOWNLOAD_FLUSH_SIZE: Final = 8 * 1024 * 1024  # buffered writes for large archives

# Explicit per-request timeout for the actual byte-content downloads
# (library_api items, Drive archive downloads) - NOT applied to small
# JSON/listing calls, which are fine with whatever default the
# underlying aiohttp session already has.
#
# total=None deliberately leaves the *overall* duration unbounded: with a
# low bandwidth_limit_kbps, a single large archive can legitimately take
# many hours, and a finite `total` here would silently defeat that
# feature by aborting the download partway through every time. sock_read
# instead catches a genuinely stalled connection (no bytes arriving at
# all for this long) - it does not fire because of our own deliberate
# pacing sleeps between chunk reads (those don't block a socket read;
# the server keeps sending into aiohttp's buffer in the background
# regardless of when we choose to consume it).
DOWNLOAD_TIMEOUT: Final = ClientTimeout(total=None, sock_connect=30, sock_read=300)

# --- library_api backend ------------------------------------------------------
# Removed 2025-03-31 by Google: photoslibrary, photoslibrary.readonly,
# photoslibrary.sharing. Only these three scopes still exist:
OAUTH2_SCOPE_APPCREATED_READONLY: Final = (
    "https://www.googleapis.com/auth/photoslibrary.readonly.appcreateddata"
)
# Picker API scope - the only way left to let a user select from their
# *entire*, pre-existing library. Verify against
# https://developers.google.com/photos/picker at setup time; Google has
# changed scope names before.
OAUTH2_SCOPE_PICKER: Final = (
    "https://www.googleapis.com/auth/photospicker.mediaitems.readonly"
)
# OpenID Connect: makes Google's token response carry an ID token whose
# `sub` claim is the account's stable ID - and nothing else (no name, no
# email). Requested by every backend that signs in, so a reauth can check
# it is the same Google account (see config_flow.async_oauth_create_entry).
# Non-sensitive scope category.
OAUTH2_SCOPE_OPENID: Final = "openid"
OAUTH2_SCOPES: Final = [
    OAUTH2_SCOPE_APPCREATED_READONLY,
    OAUTH2_SCOPE_PICKER,
    OAUTH2_SCOPE_OPENID,
]
# entry.data key holding that `sub` - absent on entries created before it
# was requested; the next reauth records it.
CONF_ACCOUNT_ID: Final = "account_id"

OAUTH2_AUTHORIZE: Final = "https://accounts.google.com/o/oauth2/v2/auth"
OAUTH2_TOKEN: Final = "https://oauth2.googleapis.com/token"

LIBRARY_API_BASE: Final = "https://photoslibrary.googleapis.com/v1"
PICKER_API_BASE: Final = "https://photospicker.googleapis.com/v1"

CONF_PICKER_SESSION_ID: Final = "picker_session_id"
CONF_PICKER_SESSION_URI: Final = "picker_session_uri"
CONF_PICKER_SESSION_EXPIRES: Final = "picker_session_expires"

# Google Photos baseUrls expire roughly 60 minutes after they are issued.
# Listing and downloading are interleaved per page (see library_api's
# _finish_pending_picker_session), so run length isn't the problem - but a
# single page is 100 items, and with a low bandwidth_limit_kbps those can
# outlive their URLs. Re-request the page once it reaches this age. Set
# well below 60 min so an in-flight download can't tip over the edge.
BASEURL_MAX_AGE_SECONDS: Final = 45 * 60

# --- rclone backend ------------------------------------------------------------
CONF_RCLONE_BINARY: Final = "rclone_binary"
DEFAULT_RCLONE_BINARY: Final = "rclone"
CONF_RCLONE_CONFIG_PATH: Final = "rclone_config_path"
CONF_RCLONE_REMOTE_NAME: Final = "rclone_remote_name"
CONF_RCLONE_SOURCE_PATH: Final = "rclone_source_path"
DEFAULT_RCLONE_SOURCE_PATH: Final = "media/by-month"
# Deliberately generous rather than short: with a low bandwidth_limit_kbps
# (see throttle.py) a single large, legitimate sync can take many hours -
# this is only meant to catch a genuinely hung rclone process (stuck auth
# prompt, dead connection that never errors out), not to cap normal
# large/slow transfers.
RCLONE_TIMEOUT_SECONDS: Final = 24 * 60 * 60

# --- takeout backend -------------------------------------------------------
CONF_TAKEOUT_WATCH_DIR: Final = "takeout_watch_dir"
CONF_TAKEOUT_DELETE_AFTER_IMPORT: Final = "takeout_delete_after_import"
DEFAULT_TAKEOUT_DELETE_AFTER_IMPORT: Final = False
TAKEOUT_ARCHIVE_SUFFIXES: Final = (".zip", ".tgz", ".tar.gz")

# Optional: a pasted cURL/PowerShell "copy as" command captured from the
# Download button on takeout.google.com's "Manage exports" page. Unlike
# a one-time emailed download link, that request is authenticated by the
# browser's own session cookie, which stays valid for repeat use for
# about an hour - long enough to fetch every split archive in an export
# with the one captured cookie. See backends/curl_session.py, and its
# credit to clivewatts/takeout_downloader_script, for how this differs
# from the removed takeout_download_links feature.
CONF_TAKEOUT_CURL_SESSION: Final = "takeout_curl_session"
# Safety cap on how many sequential archive numbers to try after the
# captured one, in case cookie/pattern parsing goes wrong in some way
# that doesn't trigger the normal "3 consecutive 404s" stop condition -
# matches the reference project's default FILE_COUNT.
CONF_TAKEOUT_CURL_MAX_FILES: Final = "takeout_curl_max_files"
DEFAULT_TAKEOUT_CURL_MAX_FILES: Final = 100

# Optional: continuous alternative to manually placing archives in
# takeout_watch_dir - polls a Google Drive location (My Drive root, or one
# folder) for new "takeout-*" archives (as delivered by Takeout's own
# "Scheduled exports" feature) and downloads them in automatically. Needs
# its own OAuth consent (Drive API enabled + the scopes below added to the
# same Google Cloud project/consent screen used for library_api) -
# requested only when this is enabled, see config_flow.py.
CONF_TAKEOUT_DRIVE_SYNC: Final = "takeout_drive_sync"
DEFAULT_TAKEOUT_DRIVE_SYNC: Final = False
CONF_TAKEOUT_DRIVE_FOLDER_ID: Final = "takeout_drive_folder_id"
DEFAULT_TAKEOUT_DRIVE_FOLDER_ID: Final = ""  # empty = search all of My Drive
OAUTH2_SCOPE_DRIVE_READONLY: Final = "https://www.googleapis.com/auth/drive.readonly"
# .../drive.metadata (not .readonly) covers listing *and* mutating metadata
# (trashing/deleting a file is a metadata-level change, no content access
# needed for it) - narrower than the full .../auth/drive scope, which would
# also grant editing/replacing file *content* anywhere in the user's Drive.
# Always requested together with drive.readonly (whether or not "delete
# after sync" is on), so enabling the cleanup later needs no reauth. It is
# enough to *trash* a file (files.update) but not to delete it outright:
# files.delete only accepts the full drive scope - see
# takeout_backend._cleanup_drive_file for the fallback.
OAUTH2_SCOPE_DRIVE_METADATA: Final = "https://www.googleapis.com/auth/drive.metadata"
OAUTH2_SCOPES_DRIVE: Final = [
    OAUTH2_SCOPE_DRIVE_READONLY,
    OAUTH2_SCOPE_DRIVE_METADATA,
    OAUTH2_SCOPE_OPENID,
]
DRIVE_API_BASE: Final = "https://www.googleapis.com/drive/v3"

# Optional: clean up a Drive archive once it has been successfully
# downloaded AND imported (not just downloaded - see takeout_backend.py).
# Off by default - trash, not full scope, is what's actually requested
# above regardless of this setting, so enabling it later needs no reauth.
CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC: Final = "takeout_drive_delete_after_sync"
DEFAULT_TAKEOUT_DRIVE_DELETE_AFTER_SYNC: Final = False
# False (default) = move to trash (recoverable for ~30 days, but keeps
# counting against Drive quota until emptied). True = permanently delete
# immediately (frees quota right away, NOT recoverable) - see README. Only
# takes effect if the grant includes the full drive scope; with the scopes
# this integration requests, Google refuses and the file is trashed instead.
CONF_TAKEOUT_DRIVE_DELETE_PERMANENTLY: Final = "takeout_drive_delete_permanently"
DEFAULT_TAKEOUT_DRIVE_DELETE_PERMANENTLY: Final = False

# --- config entry schema ------------------------------------------------------
# Single source of truth for both config_flow.VERSION and
# __init__.async_migrate_entry, so the two can't drift apart.
CONFIG_ENTRY_VERSION: Final = 1
# 1.2 moved the settings below from entry.data to entry.options. A minor
# version on purpose: older releases still load a 1.2 entry, because they
# read every one of these keys options-first anyway.
CONFIG_ENTRY_MINOR_VERSION: Final = 2

# Settings that don't change *what* gets backed up or *where* - only how
# often and how. They live in entry.options; everything else (backend,
# directories, rclone remote, OAuth token) stays in entry.data.
OPTION_KEYS: Final = frozenset(
    {
        CONF_SYNC_INTERVAL_MINUTES,
        CONF_BANDWIDTH_LIMIT_KBPS,
        CONF_DOWNLOAD_CONCURRENCY,
        CONF_TAKEOUT_DELETE_AFTER_IMPORT,
        CONF_TAKEOUT_CURL_SESSION,
        CONF_TAKEOUT_CURL_MAX_FILES,
        CONF_TAKEOUT_DRIVE_FOLDER_ID,
        CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC,
        CONF_TAKEOUT_DRIVE_DELETE_PERMANENTLY,
    }
)

# --- persisted sync state (Store) ------------------------------------------
STORAGE_VERSION: Final = 1
STORAGE_KEY_TEMPLATE: Final = f"{DOMAIN}_{{entry_id}}"
# How long a mid-run state save (SyncStateStore.request_save) waits for
# further changes before writing - coalesces a burst of finished items.
STATE_SAVE_DELAY_SECONDS: Final = 10

# --- misc --------------------------------------------------------------------
PLATFORMS: Final = [Platform.SENSOR, Platform.SWITCH]
SERVICE_BACKUP_NOW: Final = "backup_now"
SERVICE_START_PICKER_SESSION: Final = "start_picker_session"
ATTR_CONFIG_ENTRY_ID: Final = "config_entry_id"

# States of the download_activity / extract_activity enum sensors.
DOWNLOAD_ACTIVITY_STATES: Final = ["idle", "downloading"]
EXTRACT_ACTIVITY_STATES: Final = ["idle", "extracting", "moving"]

# Sensor keys - also used as translation_key / unique_id suffix, see
# sensor.py. Kept as constants rather than repeated string literals so a
# typo in one place can't silently desync from the other.
# Sensors are updated while a run is still going (issue #21), but a big
# import reports once per file and each report writes state for every
# entity. Throttle so a backup run doesn't flood the recorder.
PROGRESS_MIN_INTERVAL_SECONDS: Final = 5.0

# Errors kept per run on the last_error sensor's attributes and in the
# persisted state. A run where every file fails would otherwise produce
# thousands of entries - HA's recorder refuses to store state attributes
# above 16 KiB, and nobody reads past the first few dozen anyway.
MAX_REPORTED_ERRORS: Final = 50

# Minimum gap between free-space refreshes while a run is in progress (the
# target is often a network mount, so not on every progress tick).
FREE_SPACE_REFRESH_SECONDS: Final = 300

ATTR_LAST_SYNC: Final = "last_sync"
ATTR_FILES_BACKED_UP: Final = "files_backed_up"
ATTR_LAST_ERROR: Final = "last_error"
ATTR_FREE_SPACE: Final = "free_space"
#: Split into separate download/extract tracks (was one shared
#: current_activity/progress_percent pair) - see BackupStats in
#: backends/base.py for why: download and extract/import now run
#: concurrently, so one shared "current archive/action" pair meant the
#: two sides raced to overwrite each other's fields.
ATTR_DOWNLOAD_ACTIVITY: Final = "download_activity"
ATTR_DOWNLOAD_PROGRESS_PERCENT: Final = "download_progress_percent"
ATTR_DOWNLOAD_SPEED: Final = "download_speed"
ATTR_EXTRACT_ACTIVITY: Final = "extract_activity"
ATTR_EXTRACT_PROGRESS_PERCENT: Final = "extract_progress_percent"
