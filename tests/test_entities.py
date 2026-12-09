"""Sensors and the pause switch of a loaded entry."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.google_photos_backup import sensor as sensor_module
from custom_components.google_photos_backup.const import (
    BACKEND_TAKEOUT,
    CONF_BACKEND,
    CONF_TAKEOUT_DRIVE_SYNC,
    CONF_TAKEOUT_WATCH_DIR,
    CONF_TARGET_DIR,
    CONFIG_ENTRY_MINOR_VERSION,
    DOMAIN,
)
from custom_components.google_photos_backup.coordinator import BackupData
from custom_components.google_photos_backup.switch import PauseDownloadSwitch

_SENSOR_KEYS = [
    "last_sync",
    "files_backed_up",
    "last_error",
    "free_space",
    "download_activity",
    "download_progress_percent",
    "download_speed",
    "extract_activity",
    "extract_progress_percent",
]


@pytest.fixture
async def entry(hass, tmp_path) -> MockConfigEntry:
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
    # The speed sensor is disabled by default; enable it up front so its
    # state can be checked too.
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_download_speed", config_entry=entry
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


def _entity_id(hass, entry, platform: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{entry.entry_id}_{key}"
    )
    assert entity_id is not None, key
    return entity_id


def _data(**kwargs) -> BackupData:
    defaults = {
        "last_sync": datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc),
        "files_backed_up_total": 1200,
        "last_run_files_downloaded": 5,
        "last_run_files_skipped": 7,
        "last_run_errors": [],
        "free_space_bytes": 123_456_789_000,
    }
    return BackupData(**{**defaults, **kwargs})


async def test_registry_entries(hass, entry):
    registry = er.async_get(hass)
    entries = {
        e.unique_id.removeprefix(f"{entry.entry_id}_"): e
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert set(entries) == {*_SENSOR_KEYS, "pause_download"}

    diagnostic = {key for key, e in entries.items() if e.entity_category is EntityCategory.DIAGNOSTIC}
    assert diagnostic == {"last_error", "free_space", "download_speed"}
    assert entries["download_activity"].capabilities == {"options": ["idle", "downloading"]}
    assert entries["extract_activity"].capabilities == {
        "options": ["idle", "extracting", "moving"]
    }
    for e in entries.values():
        assert e.translation_key == e.unique_id.removeprefix(f"{entry.entry_id}_")
        assert e.has_entity_name


async def test_download_speed_is_disabled_for_new_entries(hass, tmp_path):
    (tmp_path / "p").mkdir()
    (tmp_path / "i").mkdir()
    entry = MockConfigEntry(
        domain=DOMAIN,
        minor_version=CONFIG_ENTRY_MINOR_VERSION,
        data={
            CONF_BACKEND: BACKEND_TAKEOUT,
            CONF_TARGET_DIR: str(tmp_path / "p"),
            CONF_TAKEOUT_WATCH_DIR: str(tmp_path / "i"),
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    entity_id = _entity_id(hass, entry, "sensor", "download_speed")
    assert er.async_get(hass).async_get(entity_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(entity_id) is None


async def test_idle_states(hass, entry):
    coordinator = entry.runtime_data
    coordinator.async_set_updated_data(
        _data(last_run_errors=["takeout-1.zip: broken", "takeout-2.zip: broken"])
    )
    await hass.async_block_till_done()

    def state(key: str):
        return hass.states.get(_entity_id(hass, entry, "sensor", key))

    assert state("last_sync").state == "2026-12-01T03:00:00+00:00"
    assert state("files_backed_up").state == "1200"
    assert state("files_backed_up").attributes["last_run_downloaded"] == 5
    assert state("files_backed_up").attributes["run_active"] is False
    assert state("last_error").state == "takeout-1.zip: broken"
    assert state("last_error").attributes["all_errors"] == [
        "takeout-1.zip: broken",
        "takeout-2.zip: broken",
    ]
    assert state("free_space").state == "123.46"
    assert state("download_activity").state == "idle"
    assert state("download_progress_percent").state == "unknown"
    assert state("download_speed").state == "0.0"
    assert state("extract_activity").state == "idle"
    assert state("extract_progress_percent").state == "unknown"


async def test_states_while_a_run_is_going(hass, entry):
    coordinator = entry.runtime_data

    def state(key: str):
        return hass.states.get(_entity_id(hass, entry, "sensor", key))

    coordinator.async_set_updated_data(
        _data(
            in_progress=True,
            download_archive="takeout-3.zip",
            download_bytes_done=250,
            download_bytes_total=1000,
            download_speed_bps=2048.0,
            extract_archive="takeout-2.zip",
            extract_action="extracting",
            archives_total=4,
            archives_done=1,
            extract_files_done=30,
            extract_files_total=120,
        )
    )
    await hass.async_block_till_done()
    assert state("download_activity").state == "downloading"
    assert state("download_activity").attributes["archive"] == "takeout-3.zip"
    assert state("download_progress_percent").state == "25.0"
    assert state("download_progress_percent").attributes["bytes_total"] == 1000
    assert state("download_speed").state == "2.0"
    assert state("extract_activity").state == "extracting"
    assert state("extract_activity").attributes["archives_done"] == 1
    assert state("extract_progress_percent").state == "25.0"
    assert state("extract_progress_percent").attributes["extract_files_total"] == 120

    coordinator.async_set_updated_data(
        _data(extract_action="moving", import_files_done=3, import_files_total=4)
    )
    await hass.async_block_till_done()
    assert state("extract_activity").state == "moving"
    assert state("extract_progress_percent").state == "75.0"

    # Totals not known yet: no percentage rather than a wrong one.
    coordinator.async_set_updated_data(_data(extract_action="moving"))
    await hass.async_block_till_done()
    assert state("extract_progress_percent").state == "unknown"
    coordinator.async_set_updated_data(_data(extract_action="extracting"))
    await hass.async_block_till_done()
    assert state("extract_progress_percent").state == "unknown"


async def test_sensors_without_data(hass, entry):
    """Before the first run finishes there is no data yet."""
    coordinator = entry.runtime_data
    coordinator.data = None
    sensors = [
        cls(coordinator, entry)
        for cls in (
            sensor_module.LastSyncSensor,
            sensor_module.FilesBackedUpSensor,
            sensor_module.LastErrorSensor,
            sensor_module.FreeSpaceSensor,
            sensor_module.DownloadActivitySensor,
            sensor_module.DownloadProgressSensor,
            sensor_module.DownloadSpeedSensor,
            sensor_module.ExtractActivitySensor,
            sensor_module.ExtractProgressSensor,
        )
    ]
    assert [s.native_value for s in sensors] == [
        None, None, None, None, "idle", None, 0.0, "idle", None
    ]
    assert all(s.extra_state_attributes in ({}, None) for s in sensors)


async def test_pause_switch(hass, entry):
    entity_id = _entity_id(hass, entry, "switch", "pause_download")
    backend = entry.runtime_data.backend
    assert hass.states.get(entity_id).state == STATE_OFF

    await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
    assert hass.states.get(entity_id).state == STATE_ON
    assert backend.download_paused

    await hass.services.async_call("switch", "turn_off", {"entity_id": entity_id}, blocking=True)
    assert hass.states.get(entity_id).state == STATE_OFF
    assert not backend.download_paused

    entry.runtime_data.backend = None
    entry.runtime_data.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE


async def test_pause_switch_without_backend_raises(hass, entry):
    entry.runtime_data.backend = None
    switch = PauseDownloadSwitch(entry.runtime_data, entry)
    assert switch.is_on is False
    for action in (switch.async_turn_on, switch.async_turn_off):
        with pytest.raises(HomeAssistantError) as err:
            await action()
        assert err.value.translation_key == "backend_not_ready"
