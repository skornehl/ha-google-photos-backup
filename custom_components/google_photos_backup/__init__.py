"""The Google Photos Backup integration."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .backends.takeout_backend import clear_curl_session_expired
from .const import (
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    OPTION_KEYS,
    PLATFORMS,
    STORAGE_KEY_TEMPLATE,
    STORAGE_VERSION,
)
from .coordinator import GooglePhotosBackupConfigEntry, GooglePhotosBackupCoordinator
from .services import async_setup_services, picker_notification_id

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions once, independent of any entry being loaded, so
    an automation calling one gets a clear error instead of "unknown
    action" while an entry is still starting or has failed."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: GooglePhotosBackupConfigEntry) -> bool:
    coordinator = GooglePhotosBackupCoordinator(hass, entry)
    # Raises ConfigEntryNotReady (retried with backoff - right for a network
    # mount or USB disk that isn't there yet at boot) or ConfigEntryAuthFailed.
    await coordinator.async_setup()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Reload when the options change, and only then. The listener fires on
    # every entry update, and OAuth2Session writes each refreshed access
    # token into entry.data - roughly once an hour for Google. Reloading on
    # that cancelled whatever backup or import was running at the time.
    # Reauth and reconfigure reload the entry themselves.
    options_at_setup = dict(entry.options)

    async def _async_reload_on_new_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
        if dict(entry.options) != options_at_setup:
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_async_reload_on_new_options))

    # Deliberately NOT coordinator.async_config_entry_first_refresh() (the
    # usual pattern, which awaits the refresh before returning from this
    # function): a backup run can take hours for a large first import, and
    # Home Assistant's own bootstrap has a hard timeout on how long it
    # waits for integrations to finish setting up. Confirmed in practice
    # (2026-09-24) that reloading/restarting mid-backup gets the whole
    # config entry cancelled with "Bootstrap stage 2 timeout" and dumped
    # into setup_error - even though the backup itself was still making
    # progress and didn't need to be interrupted at all. Every sensor here
    # already handles `coordinator.data is None` gracefully (see
    # sensor.py), and the coordinator reports live progress via
    # on_progress/_handle_progress *during* a run (see coordinator.py) -
    # so entities showing briefly-empty state until the first refresh
    # completes in the background isn't a behavior regression, only a
    # change in *when* that first refresh is allowed to start relative to
    # Home Assistant's own startup. The checks a first refresh would add
    # already ran in coordinator.async_setup() above.
    entry.async_create_background_task(
        hass,
        coordinator.async_refresh(),
        f"{DOMAIN}_{entry.entry_id}_first_refresh",
    )
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Bring an existing config entry up to the current schema.

    1.1 -> 1.2: the settings in OPTION_KEYS move from entry.data to
    entry.options. A value already set through the options dialog wins over
    the one from the original setup, exactly as it did when it was read.
    Nothing else changes - no unique ID, no entity, no stored sync state.

    Returning False on a newer major version is deliberate: that happens
    when a user downgrades the integration, and refusing to load is far
    safer than letting old code write a schema it doesn't understand. A
    broken entry would also lose the persisted sync state (processed_ids /
    processed_hashes / processed_archives), which means re-downloading the
    entire library.
    """
    if entry.version > CONFIG_ENTRY_VERSION:
        _LOGGER.error(
            "Config entry is at version %s, but this version of the integration "
            "only knows up to %s - the integration was most likely downgraded. "
            "Not loading the entry, so the stored data does not get corrupted.",
            entry.version,
            CONFIG_ENTRY_VERSION,
        )
        return False

    if entry.minor_version < 2:
        data = dict(entry.data)
        options = dict(entry.options)
        for key in OPTION_KEYS & data.keys():
            value = data.pop(key)
            options.setdefault(key, value)
        hass.config_entries.async_update_entry(
            entry, data=data, options=options, minor_version=CONFIG_ENTRY_MINOR_VERSION
        )
        _LOGGER.debug("Moved the settings of %s from data to options", entry.title)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: GooglePhotosBackupConfigEntry) -> bool:
    coordinator = entry.runtime_data
    if coordinator.backend is not None:
        # Stop anything the backend might have in flight (e.g. rclone's
        # subprocess) before tearing down the entry, so unload/reload
        # never leaves it running detached from HA - see issue #6.
        await coordinator.backend.async_terminate()
    # Write the state now instead of leaving a delayed save pending: a
    # reload creates a new coordinator that loads the store right away,
    # and an old delayed save landing after that would overwrite it.
    await coordinator.async_save_state()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete what the entry kept outside its own config entry.

    The sync state (processed hashes and archives, Drive file IDs, a
    pending picker session) is stored per entry ID, so a later entry never
    reads it - it only took up space. The "session expired" repair issue
    and the notifications would otherwise outlive the entry they point to.
    The backed-up files themselves are never touched.
    """
    store: Store[dict[str, Any]] = Store(
        hass, STORAGE_VERSION, STORAGE_KEY_TEMPLATE.format(entry_id=entry.entry_id)
    )
    await store.async_remove()
    clear_curl_session_expired(hass, entry.entry_id)
    persistent_notification.async_dismiss(hass, picker_notification_id(entry.entry_id))
