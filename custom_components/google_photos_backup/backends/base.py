"""Shared interface every backup backend implements."""
from __future__ import annotations

import asyncio
import builtins
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant


class BackendNotReady(Exception):
    """A check found something the user has to fix (or wait out).

    Carries a key that exists in both the `exceptions` and the
    `config.error` section of strings.json, plus the form field it belongs
    to: the coordinator turns it into a translated ConfigEntryNotReady at
    setup, the config flow into an error on that field.
    """

    def __init__(self, translation_key: str, field: str, **placeholders: str) -> None:
        super().__init__(translation_key)
        self.translation_key = translation_key
        self.field = field
        self.placeholders = placeholders


@dataclass
class BackupStats:
    """Result of a single backup run, surfaced on the sensors."""

    files_downloaded: int = 0
    files_skipped: int = 0
    bytes_downloaded: int = 0
    errors: list[str] = field(default_factory=list)

    #: Set while a run is in progress, cleared when it finishes. Lets the
    #: sensors say "still working" instead of looking stalled during a long
    #: initial import (issue #21).
    in_progress: bool = False

    #: What the backend is doing *right now*, for the current_activity
    #: sensor - a single huge archive download or extraction can otherwise
    #: sit for hours between the coarser files_downloaded/files_skipped
    #: updates above, which only change once a whole archive is imported.
    #:
    #: Download and extract/import run *concurrently* (a producer/
    #: consumer pair in async_run_backup - archive N+1 can be downloading
    #: while archive N is still being extracted/moved), so download
    #: progress and extract/import progress are two independent tracks
    #: with their own archive name, not one shared current_archive/
    #: current_action pair - sharing them used to mean the two sides
    #: raced to overwrite each other's fields, showing e.g. "downloading"
    #: as the activity while the progress percentage actually belonged to
    #: the extraction that was simultaneously running.
    #:
    #: download_archive is None when nothing is currently downloading.
    download_archive: str | None = None
    download_bytes_done: int = 0
    download_bytes_total: int | None = None
    #: extract_archive is None when nothing is currently being
    #: extracted/moved. extract_action is "extracting" | "moving" | None -
    #: two sub-phases of what used to be a single opaque "importing":
    #: unpacking a 50GB+ archive with tens of thousands of members and
    #: then moving each matched file into the target library are each
    #: slow enough on their own to need their own progress, not just
    #: "importing, no further detail".
    extract_archive: str | None = None
    extract_action: str | None = None
    #: Archives queued for import this run vs. already fully imported -
    #: only known once the watch_dir scan has run, so both start at 0.
    archives_total: int = 0
    archives_done: int = 0
    #: Members extracted from the archive currently being unpacked, vs.
    #: the total member count (known upfront from the archive's own
    #: index, unlike the download byte total which depends on the server
    #: sending Content-Length).
    extract_files_done: int = 0
    extract_files_total: int = 0
    #: Matched media files moved from the extraction temp dir into the
    #: target library for the archive currently being processed.
    import_files_done: int = 0
    import_files_total: int = 0

    def merge(self, other: BackupStats) -> None:
        self.files_downloaded += other.files_downloaded
        self.files_skipped += other.files_skipped
        self.bytes_downloaded += other.bytes_downloaded
        self.errors.extend(other.errors)


class SyncStateStore:
    """Thin wrapper around the persisted per-entry sync state.

    Kept intentionally dict-based (rather than a strict schema) because each
    backend persists different things (processed media IDs vs. file hashes
    vs. a pending picker session). The coordinator owns the actual
    homeassistant.helpers.storage.Store instance: it saves after every run
    and, via `request_save`, whenever a backend has finished a unit of work
    mid-run. Backends only ever touch the in-memory dict returned by
    `data`.
    """

    def __init__(
        self, data: dict[str, Any], request_save: Callable[[], None] | None = None
    ) -> None:
        self.data = data
        #: Asks the owner to persist `data` soon (debounced) - backends call
        #: it after each unit of work (an archive imported, an item
        #: downloaded) so an interrupted multi-hour run doesn't lose all of
        #: its progress. Event-loop only; a no-op when None (tests).
        self._request_save = request_save
        # Created up front, not lazily from the import's executor thread:
        # inserting a key there could race the event loop serializing this
        # dict for a save ("dictionary changed size during iteration").
        self._hash_list: list[str] = data.setdefault("processed_hashes", [])
        # Membership is checked once per imported file. Rebuilding a set
        # from the list on every check (or scanning the list) made a
        # library-sized import quadratic.
        self._hash_set: builtins.set[str] = builtins.set(self._hash_list)

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value

    def request_save(self) -> None:
        if self._request_save is not None:
            self._request_save()

    @property
    def processed_hashes(self) -> builtins.set[str]:
        # builtins.set, not set: this class defines a method named `set`,
        # which shadows the builtin inside the class body - a bare
        # `set[str]` annotation here resolves to SyncStateStore.set.
        return self._hash_set

    def add_processed_hash(self, digest: str) -> None:
        if digest not in self._hash_set:
            self._hash_set.add(digest)
            self._hash_list.append(digest)


class BackupBackend(ABC):
    """Common interface for library_api / rclone / takeout backends."""

    #: OAuth2 scopes this backend needs, or None if it doesn't use OAuth
    #: at all. Declared here (rather than as an `if backend == ...` chain
    #: inside config_flow's extra_authorize_data) so a new OAuth-using
    #: backend only has to state its own scopes on its own class - see
    #: config_flow.GooglePhotosBackupFlowHandler.extra_authorize_data,
    #: which reads this via `scopes_for_backend()` below.
    oauth_scopes: list[str] | None = None

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        state: SyncStateStore,
        on_progress: Callable[[BackupStats], None] | None = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.state = state
        #: Invoked by a backend to publish intermediate BackupStats while a
        #: run is still going. The coordinator passes a callback that pushes
        #: them to the sensors; when it's None (tests, direct use) reporting
        #: is simply a no-op, so backends never have to check.
        self._on_progress = on_progress
        #: Live download pause/resume control (issue: user wants to pause
        #: an in-progress download without cancelling the whole run).
        #: .set() = running, .clear() = paused. Starts set (not paused).
        #: Lives on the backend instance, which the coordinator creates
        #: once in async_setup and reuses for every scheduled run (see
        #: coordinator.py) - so a pause toggled between runs, or mid-run,
        #: is respected by whichever download loop checks it next, and
        #: survives across scheduled runs until explicitly un-paused.
        #: Only meaningful for backends that actually stream downloads
        #: (currently takeout_backend, via throttled_stream_to_file) -
        #: backends that don't check it (e.g. rclone, which shells out to
        #: its own process) simply ignore it.
        self.download_resume = asyncio.Event()
        self.download_resume.set()

    @property
    def download_paused(self) -> bool:
        return not self.download_resume.is_set()

    def pause_downloads(self) -> None:
        self.download_resume.clear()

    def resume_downloads(self) -> None:
        self.download_resume.set()

    async def _wait_if_paused(self) -> None:
        """Block here until resumed. A no-op when not paused."""
        await self.download_resume.wait()

    def _report_progress(self, stats: BackupStats) -> None:
        """Publish intermediate stats. Cheap and safe to call often.

        Deliberately one-directional: the backend hands data outward and
        never reads coordinator state, so the dependency arrow this
        architecture avoids stays pointing the right way.

        Must be called from the event loop thread - the coordinator's
        on_progress callback ends up at DataUpdateCoordinator's
        @callback-decorated async_set_updated_data(), which is
        event-loop-only. Code that runs in an executor thread (anything
        wrapped in hass.async_add_executor_job, e.g. takeout_backend's
        archive extraction/import) must use _report_progress_threadsafe
        instead.
        """
        if self._on_progress is not None:
            self._on_progress(stats)

    def _report_progress_threadsafe(self, stats: BackupStats) -> None:
        """Like _report_progress, but callable from a worker thread -
        marshals onto the event loop via call_soon_threadsafe rather than
        calling straight through. See _report_progress's docstring for
        why this distinction matters."""
        if self._on_progress is not None:
            self.hass.loop.call_soon_threadsafe(self._on_progress, stats)

    def _option(self, key: str, default: Any = None) -> Any:
        """Read a config value, preferring an options-flow override (set
        after initial setup, e.g. via the "..." menu on the integration)
        over the value collected during the original config flow."""
        return self.entry.options.get(key, self.entry.data.get(key, default))

    @abstractmethod
    async def async_validate(self) -> None:
        """Raise BackendNotReady if the backend can't work right now.

        Called once during async_setup_entry. Must check everything needed
        for the backend to function (binary present, directories writable,
        credentials valid, ...). Token problems surface as the aiohttp
        errors OAuth2Session raises; the coordinator maps both.
        """

    @abstractmethod
    async def async_run_backup(self) -> BackupStats:
        """Perform one backup pass and return stats for the sensors."""

    async def async_terminate(self) -> None:
        """Stop whatever this backend might currently have in flight
        (e.g. a subprocess) - called on unload/reload so nothing is left
        running detached from HA. No-op by default; only RcloneBackend
        currently has something to actually terminate."""
