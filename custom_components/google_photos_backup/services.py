"""Actions (services) of the Google Photos Backup integration.

Registered once in async_setup, not per entry: an action that disappears
while its entry reloads, or never appears because setup failed, gives an
automation "unknown action" instead of a reason.
"""
from __future__ import annotations

import voluptuous as vol
from aiohttp import ClientError
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .backends.library_api import LibraryApiBackend
from .const import (
    ATTR_CONFIG_ENTRY_ID,
    DOMAIN,
    SERVICE_BACKUP_NOW,
    SERVICE_START_PICKER_SESSION,
)
from .coordinator import GooglePhotosBackupConfigEntry

SERVICE_ENTRY_SCHEMA = vol.Schema({vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string})


def picker_notification_id(entry_id: str) -> str:
    return f"{DOMAIN}_picker_{entry_id}"


def _loaded_entry(hass: HomeAssistant, call: ServiceCall) -> GooglePhotosBackupConfigEntry:
    entry_id: str = call.data[ATTR_CONFIG_ENTRY_ID]
    entry: GooglePhotosBackupConfigEntry | None = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_not_found",
            translation_placeholders={"entry_id": entry_id},
        )
    if entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_not_loaded",
            translation_placeholders={"title": entry.title},
        )
    return entry


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    async def _async_backup_now(call: ServiceCall) -> None:
        entry = _loaded_entry(hass, call)
        coordinator = entry.runtime_data
        # As an entry background task, like the scheduled runs: a run can
        # take hours, and only entry-bound tasks are cancelled when the
        # entry unloads - a run started from the service call itself would
        # keep downloading alongside the reloaded entry's own run.
        entry.async_create_background_task(
            hass,
            coordinator.async_request_refresh(),
            f"{DOMAIN}_{entry.entry_id}_backup_now",
        )

    async def _async_start_picker_session(call: ServiceCall) -> None:
        entry = _loaded_entry(hass, call)
        # isinstance rather than comparing entry.data[CONF_BACKEND] to a
        # string: async_start_picker_session() only exists on this one
        # backend class, so checking the class itself is both the honest
        # precondition and something the type checker can narrow on.
        backend = entry.runtime_data.backend
        if not isinstance(backend, LibraryApiBackend):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="picker_needs_library_api",
                translation_placeholders={"title": entry.title},
            )
        try:
            picker_uri = await backend.async_start_picker_session()
        except (ClientError, TimeoutError, ValueError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="picker_session_failed",
                translation_placeholders={"error": str(err) or type(err).__name__},
            ) from err
        persistent_notification.async_create(
            hass,
            f"Open this link and select the photos to back up:\n\n{picker_uri}",
            title="Google Photos Backup: selection required",
            notification_id=picker_notification_id(entry.entry_id),
        )

    hass.services.async_register(
        DOMAIN, SERVICE_BACKUP_NOW, _async_backup_now, schema=SERVICE_ENTRY_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_START_PICKER_SESSION,
        _async_start_picker_session,
        schema=SERVICE_ENTRY_SCHEMA,
    )
