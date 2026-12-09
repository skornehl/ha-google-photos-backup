"""Config entry lifecycle: setup, unload, retry and reauth at setup, the
options-only reload, the 1.1 -> 1.2 migration and removal.

Most tests run a real plain-Takeout entry (no OAuth, no network) on
temporary directories; only the error mappings use a stand-in backend.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientError, ClientResponseError
from homeassistant import config_entries
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.google_photos_backup.backends import BackendNotReady
from custom_components.google_photos_backup.backends.takeout_backend import (
    TakeoutBackend,
    curl_session_notification_id,
)
from custom_components.google_photos_backup.const import (
    BACKEND_TAKEOUT,
    CONF_BACKEND,
    CONF_BANDWIDTH_LIMIT_KBPS,
    CONF_SYNC_INTERVAL_MINUTES,
    CONF_TAKEOUT_CURL_SESSION,
    CONF_TAKEOUT_DELETE_AFTER_IMPORT,
    CONF_TAKEOUT_DRIVE_SYNC,
    CONF_TAKEOUT_WATCH_DIR,
    CONF_TARGET_DIR,
    CONFIG_ENTRY_MINOR_VERSION,
    DOMAIN,
    SERVICE_BACKUP_NOW,
    SERVICE_START_PICKER_SESSION,
    STORAGE_KEY_TEMPLATE,
)
from custom_components.google_photos_backup.coordinator import (
    GooglePhotosBackupCoordinator,
)
from custom_components.google_photos_backup.services import picker_notification_id

_CREATE_BACKEND = "custom_components.google_photos_backup.coordinator.async_create_backend"


@pytest.fixture
def dirs(tmp_path) -> dict[str, str]:
    target = tmp_path / "photos"
    watch = tmp_path / "incoming"
    target.mkdir()
    watch.mkdir()
    return {"target": str(target), "watch": str(watch)}


def _takeout_entry(hass, dirs, **kwargs) -> MockConfigEntry:
    defaults = {
        "minor_version": CONFIG_ENTRY_MINOR_VERSION,
        "title": "Google Photos Backup (Takeout)",
        "unique_id": f"{BACKEND_TAKEOUT}:{dirs['target']}",
        "data": {
            CONF_BACKEND: BACKEND_TAKEOUT,
            CONF_TAKEOUT_DRIVE_SYNC: False,
            CONF_TARGET_DIR: dirs["target"],
            CONF_TAKEOUT_WATCH_DIR: dirs["watch"],
        },
        "options": {CONF_SYNC_INTERVAL_MINUTES: 60},
    }
    entry = MockConfigEntry(domain=DOMAIN, **{**defaults, **kwargs})
    entry.add_to_hass(hass)
    return entry


def _backend(validate_error: Exception | None = None) -> MagicMock:
    backend = MagicMock()
    backend.async_validate = AsyncMock(side_effect=validate_error)
    backend.async_terminate = AsyncMock()
    backend.async_run_backup = AsyncMock(
        return_value=MagicMock(files_downloaded=0, files_skipped=0, errors=[])
    )
    return backend


def _response_error(status: int) -> ClientResponseError:
    return ClientResponseError(
        request_info=SimpleNamespace(real_url="https://example.invalid"),
        history=(),
        status=status,
        message="boom",
    )


async def test_setup_and_unload(hass, dirs):
    entry = _takeout_entry(hass, dirs)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    assert isinstance(coordinator, GooglePhotosBackupCoordinator)
    assert isinstance(coordinator.backend, TakeoutBackend)
    # The first run went through in the background.
    assert coordinator.data is not None
    assert coordinator.last_update_success

    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    # Unique IDs stay `<entry_id>_<key>`, so existing entities keep their
    # history and customisations.
    assert {e.unique_id for e in entities} >= {
        f"{entry.entry_id}_last_sync",
        f"{entry.entry_id}_download_activity",
        f"{entry.entry_id}_pause_download",
    }
    assert hass.services.has_service(DOMAIN, SERVICE_BACKUP_NOW)
    assert hass.services.has_service(DOMAIN, SERVICE_START_PICKER_SESSION)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    # The actions stay: they belong to the integration, not to an entry.
    assert hass.services.has_service(DOMAIN, SERVICE_BACKUP_NOW)


async def test_unload_terminates_the_backend(hass, dirs):
    """Unload must stop whatever the backend runs (e.g. an rclone
    subprocess) instead of leaving it detached from Home Assistant."""
    entry = _takeout_entry(hass, dirs)
    backend = _backend()
    with patch(_CREATE_BACKEND, AsyncMock(return_value=backend)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

    backend.async_terminate.assert_awaited_once()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_unload_without_backend(hass, dirs):
    """A coordinator without a backend (never created) unloads cleanly."""
    entry = _takeout_entry(hass, dirs)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    entry.runtime_data.backend = None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_missing_target_dir_retries(hass, dirs, tmp_path):
    entry = _takeout_entry(
        hass,
        dirs,
        data={
            CONF_BACKEND: BACKEND_TAKEOUT,
            CONF_TARGET_DIR: str(tmp_path / "not-mounted"),
            CONF_TAKEOUT_WATCH_DIR: dirs["watch"],
        },
    )
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize(
    "error",
    [
        BackendNotReady("rclone_not_found", "rclone_binary", binary="rclone"),
        _response_error(500),
        ClientError("connection reset"),
        TimeoutError(),
    ],
)
async def test_validation_errors_retry(hass, dirs, error):
    entry = _takeout_entry(hass, dirs)
    with patch(_CREATE_BACKEND, AsyncMock(return_value=_backend(error))):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize("status", [400, 401, 403])
async def test_rejected_token_at_setup_starts_reauth(hass, dirs, status):
    entry = _takeout_entry(hass, dirs)
    with patch(_CREATE_BACKEND, AsyncMock(return_value=_backend(_response_error(status)))):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [config_entries.SOURCE_REAUTH]


async def test_only_new_options_reload_the_entry(hass, dirs):
    """OAuth2Session stores every refreshed access token in entry.data. That
    must not reload the entry (and cancel a running import) - new options
    must."""
    entry = _takeout_entry(hass, dirs)
    create_backend = AsyncMock(side_effect=lambda *args, **kwargs: _backend())
    with patch(_CREATE_BACKEND, create_backend):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert create_backend.await_count == 1

        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "token": {"access_token": "refreshed"}}
        )
        await hass.async_block_till_done()
        assert create_backend.await_count == 1

        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_SYNC_INTERVAL_MINUTES: 120}
        )
        await hass.async_block_till_done()
        assert create_backend.await_count == 2
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.update_interval.total_seconds() == 120 * 60


async def test_migration_moves_settings_to_options(hass, dirs):
    """An entry from 1.1 keeps every setting; the ones the options dialog
    changes move to options. A value already set in the options dialog
    wins over the one from the original setup."""
    entry = _takeout_entry(
        hass,
        dirs,
        minor_version=1,
        data={
            CONF_BACKEND: BACKEND_TAKEOUT,
            CONF_TAKEOUT_DRIVE_SYNC: False,
            CONF_TARGET_DIR: dirs["target"],
            CONF_TAKEOUT_WATCH_DIR: dirs["watch"],
            CONF_SYNC_INTERVAL_MINUTES: 60,
            CONF_BANDWIDTH_LIMIT_KBPS: 0,
            CONF_TAKEOUT_DELETE_AFTER_IMPORT: True,
            CONF_TAKEOUT_CURL_SESSION: "",
        },
        options={CONF_SYNC_INTERVAL_MINUTES: 240},
    )
    unique_id = entry.unique_id

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.version == 1
    assert entry.minor_version == CONFIG_ENTRY_MINOR_VERSION
    assert entry.unique_id == unique_id
    assert entry.data == {
        CONF_BACKEND: BACKEND_TAKEOUT,
        CONF_TAKEOUT_DRIVE_SYNC: False,
        CONF_TARGET_DIR: dirs["target"],
        CONF_TAKEOUT_WATCH_DIR: dirs["watch"],
    }
    assert entry.options == {
        CONF_SYNC_INTERVAL_MINUTES: 240,
        CONF_BANDWIDTH_LIMIT_KBPS: 0,
        CONF_TAKEOUT_DELETE_AFTER_IMPORT: True,
        CONF_TAKEOUT_CURL_SESSION: "",
    }
    assert entry.runtime_data.update_interval.total_seconds() == 240 * 60


async def test_newer_major_version_is_not_loaded(hass, dirs):
    entry = _takeout_entry(hass, dirs, version=2, minor_version=1)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


async def test_remove_entry_cleans_up(hass, dirs, hass_storage):
    entry = _takeout_entry(hass, dirs)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.async_save_state()
    storage_key = STORAGE_KEY_TEMPLATE.format(entry_id=entry.entry_id)
    assert storage_key in hass_storage

    entry.runtime_data.backend._raise_curl_session_expired_issue()
    persistent_notification.async_create(
        hass, "pick", notification_id=picker_notification_id(entry.entry_id)
    )
    issue_id = f"curl_session_expired_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert storage_key not in hass_storage
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    notifications = persistent_notification._async_get_or_create_notifications(hass)
    assert picker_notification_id(entry.entry_id) not in notifications
    assert curl_session_notification_id(entry.entry_id) not in notifications
    # The backed-up files are the user's: removal never touches them.
    assert Path(dirs["target"]).is_dir()
