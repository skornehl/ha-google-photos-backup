"""Backend abstraction: pick the right BackupBackend for a config entry."""
from __future__ import annotations

from collections.abc import Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_entry_oauth2_flow

from ..const import (
    BACKEND_LIBRARY_API,
    BACKEND_RCLONE,
    BACKEND_TAKEOUT,
    CONF_BACKEND,
    CONF_TAKEOUT_DRIVE_SYNC,
    DOMAIN,
)
from .base import BackendNotReady, BackupBackend, BackupStats, SyncStateStore
from .library_api import LibraryApiBackend
from .rclone_backend import RcloneBackend
from .takeout_backend import TakeoutBackend

__all__ = [
    "BackendNotReady",
    "BackupBackend",
    "BackupStats",
    "SyncStateStore",
    "async_create_backend",
    "scopes_for_backend",
]

BACKEND_CLASSES: dict[str, type[BackupBackend]] = {
    BACKEND_LIBRARY_API: LibraryApiBackend,
    BACKEND_RCLONE: RcloneBackend,
    BACKEND_TAKEOUT: TakeoutBackend,
}


def scopes_for_backend(backend_type: str | None) -> list[str] | None:
    """OAuth2 scopes the given backend needs, or None if it needs none
    (or the backend type isn't known yet - the config flow asks before
    CONF_BACKEND is necessarily set).

    Lives here rather than as an if/elif chain in config_flow so adding
    an OAuth-using backend means declaring `oauth_scopes` on that one
    class and nothing else - see BackupBackend.oauth_scopes.
    """
    backend_class = BACKEND_CLASSES.get(backend_type or "")
    if backend_class is None:
        return None
    return backend_class.oauth_scopes


async def _async_oauth_session(
    hass: HomeAssistant, entry: ConfigEntry
) -> config_entry_oauth2_flow.OAuth2Session:
    try:
        implementation = await config_entry_oauth2_flow.async_get_config_entry_implementation(
            hass, entry
        )
    except ValueError as err:
        # Newer Home Assistant raises its own ValueError subclasses that
        # already say what to do (retry, or reauth when the credentials are
        # gone) - leave those alone. Older ones raise a bare ValueError
        # when the Application Credentials aren't there (yet).
        if isinstance(err, HomeAssistantError):
            raise
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="oauth_implementation_unavailable"
        ) from err
    return config_entry_oauth2_flow.OAuth2Session(hass, entry, implementation)


async def async_create_backend(
    hass: HomeAssistant,
    entry: ConfigEntry,
    state: SyncStateStore,
    on_progress: Callable[[BackupStats], None] | None = None,
) -> BackupBackend:
    backend_type = entry.data[CONF_BACKEND]

    if backend_type == BACKEND_LIBRARY_API:
        oauth_session = await _async_oauth_session(hass, entry)
        return LibraryApiBackend(hass, entry, state, oauth_session, on_progress=on_progress)

    if backend_type == BACKEND_RCLONE:
        return RcloneBackend(hass, entry, state, on_progress=on_progress)

    if backend_type == BACKEND_TAKEOUT:
        # Plain Takeout never signs in; only Drive sync does.
        takeout_oauth = (
            await _async_oauth_session(hass, entry)
            if entry.data.get(CONF_TAKEOUT_DRIVE_SYNC)
            else None
        )
        return TakeoutBackend(
            hass, entry, state, oauth_session=takeout_oauth, on_progress=on_progress
        )

    raise ConfigEntryError(
        translation_domain=DOMAIN,
        translation_key="unknown_backend",
        translation_placeholders={"backend": str(backend_type)},
    )
