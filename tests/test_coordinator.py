"""Coordinator details not covered by the backend and lifecycle tests:
free space, the debounced state save, progress rate limiting and error
mapping of a run."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.google_photos_backup.backends.base import BackupStats
from custom_components.google_photos_backup.const import (
    CONF_TARGET_DIR,
    DOMAIN,
    FREE_SPACE_REFRESH_SECONDS,
    PROGRESS_MIN_INTERVAL_SECONDS,
    STATE_SAVE_DELAY_SECONDS,
    STORAGE_KEY_TEMPLATE,
)
from custom_components.google_photos_backup.coordinator import GooglePhotosBackupCoordinator


@pytest.fixture
def coordinator(hass, tmp_path) -> GooglePhotosBackupCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_TARGET_DIR: str(tmp_path)})
    entry.add_to_hass(hass)
    return GooglePhotosBackupCoordinator(hass, entry)


async def test_free_space_keeps_the_last_value_on_error(coordinator):
    await coordinator._async_refresh_free_space()
    known = coordinator._free_space_bytes
    assert known is not None

    with patch(
        "custom_components.google_photos_backup.coordinator.free_bytes",
        side_effect=OSError("stale NFS handle"),
    ):
        await coordinator._async_refresh_free_space()
    assert coordinator._free_space_bytes == known
    assert coordinator._free_space_refreshing is False


async def test_free_space_without_target_dir(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = GooglePhotosBackupCoordinator(hass, entry)
    await coordinator._async_refresh_free_space()
    assert coordinator._free_space_bytes is None


async def test_free_space_refresh_is_throttled(hass, coordinator):
    with patch.object(coordinator, "_async_refresh_free_space", AsyncMock()) as refresh:
        now = hass.loop.time()
        coordinator._free_space_checked_at = now
        coordinator._maybe_refresh_free_space(now + 1)
        assert not coordinator._free_space_refreshing

        coordinator._maybe_refresh_free_space(now + FREE_SPACE_REFRESH_SECONDS + 1)
        assert coordinator._free_space_refreshing
        # One refresh at a time.
        coordinator._maybe_refresh_free_space(now + 2 * FREE_SPACE_REFRESH_SECONDS)
        await hass.async_block_till_done()
    refresh.assert_awaited_once()


async def test_state_save_is_debounced_and_stops_after_the_final_save(
    hass, coordinator, hass_storage, freezer
):
    key = STORAGE_KEY_TEMPLATE.format(entry_id=coordinator.entry.entry_id)
    coordinator._state_data["processed_archives"] = ["a.zip"]
    coordinator._request_state_save()
    assert key not in hass_storage

    freezer.tick(STATE_SAVE_DELAY_SECONDS + 1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass_storage[key]["data"]["processed_archives"] == ["a.zip"]

    await coordinator.async_save_state()
    coordinator._state_data["processed_archives"].append("b.zip")
    with patch.object(coordinator._store, "async_delay_save") as delay_save:
        coordinator._request_state_save()
    delay_save.assert_not_called()


async def test_progress_updates_are_rate_limited(hass, coordinator):
    listener = MagicMock()
    unsubscribe = coordinator.async_add_listener(listener)
    stats = BackupStats(download_archive="takeout-1.zip", download_bytes_done=10)

    coordinator._handle_progress(stats)
    coordinator._handle_progress(stats)
    assert listener.call_count == 1
    assert coordinator.data.in_progress

    coordinator._last_progress_at -= PROGRESS_MIN_INTERVAL_SECONDS
    coordinator._handle_progress(stats)
    assert listener.call_count == 2
    unsubscribe()
    await hass.async_block_till_done()


async def test_auth_failure_from_the_backend_passes_through(coordinator):
    coordinator.backend = MagicMock()
    coordinator.backend.async_run_backup = AsyncMock(side_effect=ConfigEntryAuthFailed("x"))
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_state_data_is_the_persisted_state(coordinator):
    coordinator._state_data["processed_archives"] = ["a.zip"]
    assert coordinator.state_data == {"processed_archives": ["a.zip"]}
