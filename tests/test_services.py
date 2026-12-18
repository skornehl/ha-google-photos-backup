"""The backup_now and start_picker_session actions."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientError
from homeassistant.components import persistent_notification
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.google_photos_backup.backends.library_api import LibraryApiBackend
from custom_components.google_photos_backup.const import (
    BACKEND_TAKEOUT,
    CONF_BACKEND,
    CONF_TAKEOUT_DRIVE_SYNC,
    CONF_TAKEOUT_WATCH_DIR,
    CONF_TARGET_DIR,
    CONFIG_ENTRY_MINOR_VERSION,
    DOMAIN,
    SERVICE_BACKUP_NOW,
    SERVICE_START_PICKER_SESSION,
)
from custom_components.google_photos_backup.services import picker_notification_id


@pytest.fixture
async def entry(hass, tmp_path) -> MockConfigEntry:
    """A loaded plain-Takeout entry on temporary directories."""
    (tmp_path / "photos").mkdir()
    (tmp_path / "incoming").mkdir()
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Backup",
        minor_version=CONFIG_ENTRY_MINOR_VERSION,
        data={
            CONF_BACKEND: BACKEND_TAKEOUT,
            CONF_TAKEOUT_DRIVE_SYNC: False,
            CONF_TARGET_DIR: str(tmp_path / "photos"),
            CONF_TAKEOUT_WATCH_DIR: str(tmp_path / "incoming"),
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    # The first refresh runs as a background task; let it finish first.
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def _call(hass, service: str, entry_id: str) -> None:
    await hass.services.async_call(
        DOMAIN, service, {"config_entry_id": entry_id}, blocking=True
    )


async def test_backup_now_starts_a_run(hass, entry):
    backend = entry.runtime_data.backend
    runs_before = entry.runtime_data.data

    backend.async_run_backup = AsyncMock(wraps=backend.async_run_backup)
    await _call(hass, SERVICE_BACKUP_NOW, entry.entry_id)
    # backup_now starts the run as a background task of the entry.
    await hass.async_block_till_done(wait_background_tasks=True)

    backend.async_run_backup.assert_awaited_once()
    assert entry.runtime_data.data is not runs_before


@pytest.mark.parametrize("service", [SERVICE_BACKUP_NOW, SERVICE_START_PICKER_SESSION])
async def test_unknown_entry(hass, service):
    assert await async_setup_component(hass, DOMAIN, {})
    other = MockConfigEntry(domain="other_domain")
    other.add_to_hass(hass)

    for entry_id in ("does-not-exist", other.entry_id):
        with pytest.raises(ServiceValidationError) as err:
            await _call(hass, service, entry_id)
        assert err.value.translation_key == "entry_not_found"
        assert err.value.translation_placeholders == {"entry_id": entry_id}


@pytest.mark.parametrize("service", [SERVICE_BACKUP_NOW, SERVICE_START_PICKER_SESSION])
async def test_entry_not_loaded(hass, entry, service):
    assert await hass.config_entries.async_unload(entry.entry_id)

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, service, entry.entry_id)
    assert err.value.translation_key == "entry_not_loaded"
    assert err.value.translation_placeholders == {"title": "Backup"}


async def test_picker_needs_library_api(hass, entry):
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, SERVICE_START_PICKER_SESSION, entry.entry_id)
    assert err.value.translation_key == "picker_needs_library_api"


async def test_picker_session_notification(hass, entry):
    backend = MagicMock(spec=LibraryApiBackend)
    backend.async_start_picker_session = AsyncMock(return_value="https://picker.example/abc")
    backend.async_terminate = AsyncMock()
    entry.runtime_data.backend = backend

    await _call(hass, SERVICE_START_PICKER_SESSION, entry.entry_id)

    notifications = persistent_notification._async_get_or_create_notifications(hass)
    notification = notifications[picker_notification_id(entry.entry_id)]
    assert "https://picker.example/abc" in notification["message"]


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (ClientError("connection reset"), "connection reset"),
        (TimeoutError(), "TimeoutError"),
        (ValueError("Picker API returned an unexpected response"), "unexpected response"),
    ],
)
async def test_picker_session_failure(hass, entry, error, message):
    backend = MagicMock(spec=LibraryApiBackend)
    backend.async_start_picker_session = AsyncMock(side_effect=error)
    backend.async_terminate = AsyncMock()
    entry.runtime_data.backend = backend

    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, SERVICE_START_PICKER_SESSION, entry.entry_id)
    assert err.value.translation_key == "picker_session_failed"
    assert message in err.value.translation_placeholders["error"]
