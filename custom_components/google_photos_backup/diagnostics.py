"""Diagnostics support - redacted state dump for support requests.

Deliberately conservative about what leaves the user's machine. `token`
(and `auth_implementation`) is an outright credential: the OAuth
access/refresh token. So is `takeout_curl_session`: the pasted command
contains the Google account's browser session cookies.

And the persisted sync state is dumped as *counts*, never as the raw
lists: `processed_hashes` alone holds one SHA-256 per backed-up file, so
a real library would produce a multi-megabyte diagnostics file full of
media identifiers - useless for support and needlessly revealing.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .const import (
    CONF_ACCOUNT_ID,
    CONF_TAKEOUT_CURL_SESSION,
    CONF_TAKEOUT_DRIVE_FOLDER_ID,
)
from .coordinator import GooglePhotosBackupConfigEntry

TO_REDACT = {
    "token",
    "auth_implementation",
    # Google's stable ID of the signed-in account.
    CONF_ACCOUNT_ID,
    # The pasted cURL/PowerShell command - it carries the user's Google
    # account session cookies, which are as good as a signed-in browser.
    CONF_TAKEOUT_CURL_SESSION,
    # Not a credential, but it identifies a specific Drive location.
    # Presence/absence is what matters for support, not the value.
    CONF_TAKEOUT_DRIVE_FOLDER_ID,
}


def _state_summary(state_data: dict[str, Any]) -> dict[str, Any]:
    """Counts instead of contents - see module docstring."""
    summary: dict[str, Any] = {}
    for key in (
        "processed_ids",
        "processed_hashes",
        "processed_archives",
        "downloaded_drive_file_ids",
    ):
        value = state_data.get(key)
        summary[f"{key}_count"] = len(value) if isinstance(value, (list, dict)) else 0

    summary["files_backed_up_total"] = state_data.get("files_backed_up_total", 0)
    summary["last_sync"] = state_data.get("last_sync")
    # Error strings can contain filenames; they're the single most useful
    # thing in a support request, so keep them - but cap the volume.
    errors = state_data.get("last_errors") or []
    summary["last_errors"] = errors[:10] if isinstance(errors, list) else []
    summary["last_errors_truncated"] = isinstance(errors, list) and len(errors) > 10
    summary["has_pending_picker_session"] = bool(state_data.get("picker_session_id"))
    return summary


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: GooglePhotosBackupConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for a config entry."""
    # runtime_data only exists once setup got that far; diagnostics of an
    # entry that failed to start are the ones most often asked for.
    coordinator = entry.runtime_data if entry.state is ConfigEntryState.LOADED else None

    diagnostics: dict[str, Any] = {
        "entry": {
            "version": entry.version,
            "minor_version": entry.minor_version,
            "title": entry.title,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "coordinator_loaded": coordinator is not None,
    }

    if coordinator is not None:
        diagnostics["backend_class"] = type(coordinator.backend).__name__
        diagnostics["update_interval_seconds"] = (
            coordinator.update_interval.total_seconds() if coordinator.update_interval else None
        )
        diagnostics["last_update_success"] = coordinator.last_update_success
        diagnostics["sync_state"] = _state_summary(coordinator.state_data)

    return diagnostics
