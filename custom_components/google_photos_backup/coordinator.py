"""DataUpdateCoordinator driving the periodic backup runs."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from aiohttp import ClientError, ClientResponseError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .backends import (
    BackendNotReady,
    BackupBackend,
    BackupStats,
    SyncStateStore,
    async_create_backend,
)
from .backends.fsutil import free_bytes
from .const import (
    CONF_SYNC_INTERVAL_MINUTES,
    CONF_TARGET_DIR,
    DEFAULT_SYNC_INTERVAL_MINUTES,
    DOMAIN,
    FREE_SPACE_REFRESH_SECONDS,
    MAX_REPORTED_ERRORS,
    PROGRESS_MIN_INTERVAL_SECONDS,
    STATE_SAVE_DELAY_SECONDS,
    STORAGE_KEY_TEMPLATE,
    STORAGE_VERSION,
)

_LOGGER = logging.getLogger(__name__)

# Status codes from a failed OAuth token refresh (see
# config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid(), which
# raises the aiohttp response's own ClientResponseError via
# raise_for_status() on a non-2xx token endpoint response) that mean "the
# grant itself is bad" - revoked/expired refresh token, wrong scope, etc. -
# rather than a transient network/server problem. Distinguishing this
# matters: only these should trigger HA's reauth flow via
# ConfigEntryAuthFailed; anything else (5xx, timeouts, ...) should just be
# a normal, retried UpdateFailed.
AUTH_FAILURE_STATUS_CODES = {400, 401, 403}

type GooglePhotosBackupConfigEntry = ConfigEntry[GooglePhotosBackupCoordinator]

# Error strings often embed a request URL (aiohttp's ClientResponseError
# includes it verbatim), and the query string of a Takeout download URL
# carries per-user tokens. Errors end up in sensor attributes, the
# recorder database and diagnostics exports - keep the URL, drop the query.
_URL_QUERY = re.compile(r"(https?://[^\s'\"?#]+)\?[^\s'\"]*")


def sanitize_errors(errors: list[str]) -> list[str]:
    """Strip URL query strings and cap the list at MAX_REPORTED_ERRORS."""
    cleaned = [_URL_QUERY.sub(r"\1?<redacted>", err) for err in errors[:MAX_REPORTED_ERRORS]]
    if len(errors) > MAX_REPORTED_ERRORS:
        cleaned.append(f"... and {len(errors) - MAX_REPORTED_ERRORS} more errors")
    return cleaned


@dataclass
class BackupData:
    last_sync: datetime | None
    files_backed_up_total: int
    last_run_files_downloaded: int
    last_run_files_skipped: int
    last_run_errors: list[str]
    free_space_bytes: int | None
    in_progress: bool = False
    #: What the backend is doing right now - see BackupStats in
    #: backends/base.py for the field-by-field meaning (in particular why
    #: download and extract/import are two independent tracks, not one
    #: shared current_archive/current_action pair). All reset to their
    #: idle defaults once a run finishes (see _async_update_data).
    download_archive: str | None = None
    download_bytes_done: int = 0
    download_bytes_total: int | None = None
    download_speed_bps: float = 0.0
    extract_archive: str | None = None
    extract_action: str | None = None
    archives_total: int = 0
    archives_done: int = 0
    extract_files_done: int = 0
    extract_files_total: int = 0
    import_files_done: int = 0
    import_files_total: int = 0


class GooglePhotosBackupCoordinator(DataUpdateCoordinator[BackupData]):
    """Owns the persisted sync state and the active backend instance.

    files_backed_up_total and friends still only update once per
    completed run (see issue #21): a long initial import can sit "quiet"
    on those for a while before the numbers jump. download_archive/
    download_bytes_*/extract_archive/extract_action/extract_files_*/
    import_files_* are the exception - the backend reports those via
    _handle_progress
    *during* a run (per archive, per chunk within a download, and per
    ~50 members within an extraction or file-move pass), specifically to
    cover the gap the above leaves: a single 50 GB+ archive can otherwise
    show no movement at all for hours, whether it's still downloading,
    being unpacked, or having its files moved into the target library.
    """

    def __init__(self, hass: HomeAssistant, entry: GooglePhotosBackupConfigEntry) -> None:
        interval_minutes = entry.options.get(
            CONF_SYNC_INTERVAL_MINUTES,
            entry.data.get(CONF_SYNC_INTERVAL_MINUTES, DEFAULT_SYNC_INTERVAL_MINUTES),
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(minutes=interval_minutes),
        )
        self.entry = entry
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY_TEMPLATE.format(entry_id=entry.entry_id)
        )
        self._state_data: dict[str, Any] = {}
        self.backend: BackupBackend | None = None
        self._files_backed_up_total = 0
        self._last_progress_at = 0.0
        # Speed tracking (bytes/sec), derived from the byte delta between
        # progress ticks - see _update_download_speed.
        self._speed_tracker_archive: str | None = None
        self._speed_tracker_bytes = 0
        self._speed_tracker_at = 0.0
        self._download_speed_bps = 0.0
        # Free space is refreshed at setup, at the end of every run and -
        # throttled - while a run is going: a large first import runs for
        # days, and "unknown" all that time is exactly when the number
        # matters most.
        self._free_space_bytes: int | None = None
        self._free_space_checked_at: float | None = None
        self._free_space_refreshing = False
        # Set on unload, see async_save_state.
        self._state_closed = False

    @property
    def state_data(self) -> dict[str, Any]:
        """Read-only view of the persisted sync state.

        Exists so diagnostics.py doesn't have to reach into _state_data
        from another module. Callers must treat it as read-only - the
        coordinator owns writing and persisting it.
        """
        return self._state_data

    async def async_setup(self) -> None:
        self._state_data = await self._store.async_load() or {}
        self._files_backed_up_total = self._state_data.get("files_backed_up_total", 0)
        state = SyncStateStore(self._state_data, request_save=self._request_state_save)
        self.backend = await async_create_backend(
            self.hass, self.entry, state, on_progress=self._handle_progress
        )
        try:
            await self.backend.async_validate()
        except BackendNotReady as err:
            # Missing directory, missing rclone, ...: often a network mount
            # or USB disk that isn't there yet at boot, so retry with backoff.
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key=err.translation_key,
                translation_placeholders=err.placeholders,
            ) from err
        except ClientResponseError as err:
            if err.status in AUTH_FAILURE_STATUS_CODES:
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN, translation_key="auth_failed"
                ) from err
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err
        except (ClientError, TimeoutError) as err:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err) or type(err).__name__},
            ) from err
        await self._async_refresh_free_space()

    async def _async_refresh_free_space(self) -> None:
        """Blocking statvfs on a possibly network-mounted target, so always
        in the executor. A failure keeps the last known value."""
        self._free_space_refreshing = True
        try:
            target_dir = self.entry.data.get(CONF_TARGET_DIR)
            if not target_dir:
                return
            self._free_space_bytes = await self.hass.async_add_executor_job(
                free_bytes, target_dir
            )
        except OSError as err:
            _LOGGER.debug("Could not determine free disk space: %s", err)
        finally:
            self._free_space_checked_at = self.hass.loop.time()
            self._free_space_refreshing = False

    def _maybe_refresh_free_space(self, now: float) -> None:
        """Kick off a background refresh if the last one is old enough. Runs
        detached so a slow mount never delays the progress update itself;
        the new value shows up with the next tick."""
        if self._free_space_refreshing:
            return
        if (
            self._free_space_checked_at is not None
            and now - self._free_space_checked_at < FREE_SPACE_REFRESH_SECONDS
        ):
            return
        self._free_space_refreshing = True
        self.hass.async_create_background_task(
            self._async_refresh_free_space(), f"{DOMAIN}_{self.entry.entry_id}_free_space"
        )

    async def async_save_state(self) -> None:
        """Final save on unload. Replaces a pending delayed save and stops
        accepting new ones: the run being cancelled could otherwise still
        request one that lands after the reloaded entry loaded the store."""
        self._state_closed = True
        await self._store.async_save(self._state_data)

    def _request_state_save(self) -> None:
        """Debounced mid-run save, see SyncStateStore.request_save. The delay
        coalesces a burst of finished items into one write; HA's Store also
        flushes pending delayed saves on shutdown."""
        if self._state_closed:
            return
        self._store.async_delay_save(lambda: self._state_data, STATE_SAVE_DELAY_SECONDS)

    def _handle_progress(self, stats: BackupStats) -> None:
        """Push intermediate stats from a running backup to the sensors.

        Rate-limited: a large import calls this once per file, and every
        call fans out to a state write per entity. PROGRESS_MIN_INTERVAL
        keeps that from turning a backup run into a recorder flood.
        """
        now = self.hass.loop.time()
        if now - self._last_progress_at < PROGRESS_MIN_INTERVAL_SECONDS:
            return
        self._update_download_speed(stats, now)
        self._maybe_refresh_free_space(now)
        self._last_progress_at = now
        self.async_set_updated_data(self._build_data(stats, in_progress=True))

    def _update_download_speed(self, stats: BackupStats, now: float) -> None:
        """Bytes/sec since the last progress tick for the archive currently
        downloading. Reset to 0 whenever the active archive changes (a new
        download starting from 0 bytes against the previous archive's
        tracked byte count would otherwise read as a huge negative delta)
        or bytes_done goes backwards (a retry of the same archive name)."""
        changed = (
            stats.download_archive != self._speed_tracker_archive
            or stats.download_bytes_done < self._speed_tracker_bytes
        )
        if changed:
            self._speed_tracker_archive = stats.download_archive
            self._speed_tracker_bytes = stats.download_bytes_done
            self._speed_tracker_at = now
            self._download_speed_bps = 0.0
            return
        elapsed = now - self._speed_tracker_at
        if stats.download_archive is None or elapsed <= 0:
            self._download_speed_bps = 0.0
        else:
            delta = stats.download_bytes_done - self._speed_tracker_bytes
            self._download_speed_bps = max(0.0, delta / elapsed)
        self._speed_tracker_bytes = stats.download_bytes_done
        self._speed_tracker_at = now

    def _build_data(self, stats: BackupStats, *, in_progress: bool) -> BackupData:
        """Snapshot for the sensors. free_space comes from the last
        (throttled) refresh, see _maybe_refresh_free_space."""
        last_sync_raw = self._state_data.get("last_sync")
        return BackupData(
            last_sync=datetime.fromisoformat(last_sync_raw) if last_sync_raw else None,
            files_backed_up_total=self._files_backed_up_total + stats.files_downloaded,
            last_run_files_downloaded=stats.files_downloaded,
            last_run_files_skipped=stats.files_skipped,
            last_run_errors=sanitize_errors(stats.errors),
            free_space_bytes=self._free_space_bytes,
            in_progress=in_progress,
            download_archive=stats.download_archive,
            download_bytes_done=stats.download_bytes_done,
            download_bytes_total=stats.download_bytes_total,
            download_speed_bps=self._download_speed_bps,
            extract_archive=stats.extract_archive,
            extract_action=stats.extract_action,
            archives_total=stats.archives_total,
            archives_done=stats.archives_done,
            extract_files_done=stats.extract_files_done,
            extract_files_total=stats.extract_files_total,
            import_files_done=stats.import_files_done,
            import_files_total=stats.import_files_total,
        )

    async def _async_update_data(self) -> BackupData:
        assert self.backend is not None
        try:
            stats = await self.backend.async_run_backup()
        except ConfigEntryAuthFailed:
            raise
        except ClientResponseError as err:
            if err.status in AUTH_FAILURE_STATUS_CODES:
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN, translation_key="auth_failed"
                ) from err
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="backup_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except Exception as err:  # noqa: BLE001
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="backup_failed",
                translation_placeholders={"error": str(err) or type(err).__name__},
            ) from err

        self._files_backed_up_total += stats.files_downloaded
        self._state_data["files_backed_up_total"] = self._files_backed_up_total
        self._state_data["last_sync"] = datetime.now(timezone.utc).isoformat()
        errors = sanitize_errors(stats.errors)
        self._state_data["last_errors"] = errors
        if not self._state_closed:
            await self._store.async_save(self._state_data)
        await self._async_refresh_free_space()

        return BackupData(
            last_sync=datetime.fromisoformat(self._state_data["last_sync"]),
            files_backed_up_total=self._files_backed_up_total,
            last_run_files_downloaded=stats.files_downloaded,
            last_run_files_skipped=stats.files_skipped,
            last_run_errors=errors,
            free_space_bytes=self._free_space_bytes,
            in_progress=False,
        )
