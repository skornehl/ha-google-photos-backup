"""Config flow: pick a backend, then collect backend-specific options.

library_api always needs OAuth2 (via
config_entry_oauth2_flow.AbstractOAuth2FlowHandler / Application
Credentials). rclone never does. takeout normally doesn't either - unless
the user opts into Drive sync, in which case it needs its own OAuth2 round
trip too, requesting the Drive scopes instead of the Photos scopes (see
`extra_authorize_data` below).

What a form collects is split on the way into the entry: the settings in
const.OPTION_KEYS go to entry.options (the options dialog changes them),
everything that decides what is backed up from where to where goes to
entry.data (the reconfigure dialog changes those).
"""
from __future__ import annotations

import base64
import json
import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_entry_oauth2_flow, selector

from .backends import BackendNotReady, scopes_for_backend
from .backends.checks import (
    async_check_rclone,
    async_check_target_dir,
    async_check_watch_dir,
    async_probe_rclone_remote,
)
from .backends.curl_session import parse_curl_session
from .backends.takeout_backend import clear_curl_session_expired
from .const import (
    BACKEND_LIBRARY_API,
    BACKEND_RCLONE,
    BACKEND_TAKEOUT,
    BACKENDS,
    CONF_ACCOUNT_ID,
    CONF_BACKEND,
    CONF_BANDWIDTH_LIMIT_KBPS,
    CONF_DOWNLOAD_CONCURRENCY,
    CONF_RCLONE_BINARY,
    CONF_RCLONE_CONFIG_PATH,
    CONF_RCLONE_REMOTE_NAME,
    CONF_RCLONE_SOURCE_PATH,
    CONF_SYNC_INTERVAL_MINUTES,
    CONF_TAKEOUT_CURL_MAX_FILES,
    CONF_TAKEOUT_CURL_SESSION,
    CONF_TAKEOUT_DELETE_AFTER_IMPORT,
    CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC,
    CONF_TAKEOUT_DRIVE_DELETE_PERMANENTLY,
    CONF_TAKEOUT_DRIVE_FOLDER_ID,
    CONF_TAKEOUT_DRIVE_SYNC,
    CONF_TAKEOUT_WATCH_DIR,
    CONF_TARGET_DIR,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DEFAULT_BANDWIDTH_LIMIT_KBPS,
    DEFAULT_DOWNLOAD_CONCURRENCY,
    DEFAULT_RCLONE_BINARY,
    DEFAULT_RCLONE_SOURCE_PATH,
    DEFAULT_SYNC_INTERVAL_MINUTES,
    DEFAULT_TAKEOUT_CURL_MAX_FILES,
    DEFAULT_TAKEOUT_DELETE_AFTER_IMPORT,
    DEFAULT_TAKEOUT_DRIVE_DELETE_AFTER_SYNC,
    DEFAULT_TAKEOUT_DRIVE_DELETE_PERMANENTLY,
    DEFAULT_TAKEOUT_DRIVE_FOLDER_ID,
    DEFAULT_TAKEOUT_DRIVE_SYNC,
    DOMAIN,
    MAX_DOWNLOAD_CONCURRENCY,
    MIN_SYNC_INTERVAL_MINUTES,
    OAUTH2_SCOPES,
    OPTION_KEYS,
)

_LOGGER = logging.getLogger(__name__)

_MULTILINE_TEXT = selector.TextSelector(selector.TextSelectorConfig(multiline=True))

DEFAULT_TARGET_DIR = "/media/google_photos"
DEFAULT_TAKEOUT_WATCH_DIR = "/media/google_takeout_incoming"

TITLE_LIBRARY_API = "Google Photos Backup (Picker/Library API)"
TITLE_RCLONE = "Google Photos Backup (rclone)"
TITLE_TAKEOUT = "Google Photos Backup (Takeout)"
TITLE_TAKEOUT_DRIVE = "Google Photos Backup (Takeout + Drive sync)"


def _unique_id(backend: str, target_dir: str) -> str:
    """See _async_finalize_entry for why the target directory, not the
    Google account, makes an entry unique."""
    return f"{backend}:{target_dir}"


def _account_id_from_token(token: object) -> str | None:
    """The `sub` claim of the ID token Google adds for the openid scope: the
    Google account's stable ID, nothing else.

    Not verifying the signature is fine here: the token came straight from
    Google's token endpoint over TLS (OpenID Connect Core 1.0, 3.1.3.7).
    None when there is no (usable) ID token - entries set up before the
    openid scope was requested have none.
    """
    if not isinstance(token, Mapping):
        return None
    id_token = token.get("id_token")
    if not isinstance(id_token, str):
        return None
    try:
        payload_b64 = id_token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
    except (IndexError, ValueError):
        return None
    sub = payload.get("sub") if isinstance(payload, dict) else None
    return sub if isinstance(sub, str) and sub else None


def _common_schema() -> vol.Schema:
    """Fields every backend collects: target dir, sync interval, and a
    bandwidth limit (a no-op for whichever backend/path doesn't happen to
    transfer bytes at all, harmless to always offer).

    download_concurrency is deliberately NOT here - only library_api.py
    reads it (TakeoutBackend downloads one archive at a time, see its
    producer/consumer docstring; rclone manages its own transfer
    parallelism via its own flags). It used to be offered to every
    backend here regardless, which let a takeout/rclone user set a value
    that silently did nothing - see async_step_library_api_options for
    where it now actually belongs.

    The schemas here carry only the built-in defaults. A form shown again
    after an error gets the user's input as suggested values (see
    _show_with_input), never as defaults: a default comes back whenever a
    field is left empty, so a cleared optional field could not be cleared.
    """
    return vol.Schema(
        {
            vol.Required(CONF_TARGET_DIR, default=DEFAULT_TARGET_DIR): str,
            vol.Required(
                CONF_SYNC_INTERVAL_MINUTES, default=DEFAULT_SYNC_INTERVAL_MINUTES
            ): vol.All(vol.Coerce(int), vol.Range(min=MIN_SYNC_INTERVAL_MINUTES)),
            vol.Optional(
                CONF_BANDWIDTH_LIMIT_KBPS, default=DEFAULT_BANDWIDTH_LIMIT_KBPS
            ): vol.All(vol.Coerce(int), vol.Range(min=0)),
        }
    )


def _rclone_fields() -> dict[Any, Any]:
    return {
        vol.Required(CONF_RCLONE_REMOTE_NAME): str,
        vol.Optional(CONF_RCLONE_BINARY, default=DEFAULT_RCLONE_BINARY): str,
        vol.Optional(CONF_RCLONE_CONFIG_PATH, default=""): str,
        vol.Optional(CONF_RCLONE_SOURCE_PATH, default=DEFAULT_RCLONE_SOURCE_PATH): str,
    }


def _validate_curl_session(user_input: Mapping[str, Any]) -> dict[str, str]:
    """Form errors for an optional pasted cURL/PowerShell command: empty is
    fine (the feature is off), anything else has to parse - catching it
    here instead of at the next scheduled run, where it would only show up
    as a line on the last_error sensor."""
    raw = (user_input.get(CONF_TAKEOUT_CURL_SESSION) or "").strip()
    if raw and parse_curl_session(raw) is None:
        return {CONF_TAKEOUT_CURL_SESSION: "invalid_curl_session"}
    return {}


async def _async_validate_dirs(
    hass: HomeAssistant, user_input: Mapping[str, Any], *, watch_dir: bool
) -> dict[str, str]:
    """Form errors for the target (and, for Takeout, watch) directory."""
    try:
        await async_check_target_dir(hass, user_input[CONF_TARGET_DIR])
        if watch_dir:
            await async_check_watch_dir(hass, user_input[CONF_TAKEOUT_WATCH_DIR])
    except BackendNotReady as err:
        return {err.field: err.translation_key}
    return {}


async def _async_validate_rclone(
    hass: HomeAssistant, user_input: Mapping[str, Any]
) -> dict[str, str]:
    """Form errors for the rclone step: target directory, binary, config
    file, and one `rclone lsd` against the remote."""
    binary = user_input.get(CONF_RCLONE_BINARY) or DEFAULT_RCLONE_BINARY
    config_path = user_input.get(CONF_RCLONE_CONFIG_PATH) or None
    remote = user_input[CONF_RCLONE_REMOTE_NAME]
    try:
        await async_check_target_dir(hass, user_input[CONF_TARGET_DIR])
        await async_check_rclone(hass, binary, config_path, remote)
        await async_probe_rclone_remote(binary, config_path, remote)
    except BackendNotReady as err:
        return {err.field: err.translation_key}
    return {}


def _takeout_schema(*, drive_enabled: bool) -> vol.Schema:
    schema = _common_schema().extend(
        {
            vol.Required(CONF_TAKEOUT_WATCH_DIR, default=DEFAULT_TAKEOUT_WATCH_DIR): str,
            vol.Optional(
                CONF_TAKEOUT_DELETE_AFTER_IMPORT, default=DEFAULT_TAKEOUT_DELETE_AFTER_IMPORT
            ): bool,
            vol.Optional(CONF_TAKEOUT_CURL_SESSION, default=""): _MULTILINE_TEXT,
            vol.Optional(
                CONF_TAKEOUT_CURL_MAX_FILES, default=DEFAULT_TAKEOUT_CURL_MAX_FILES
            ): vol.All(vol.Coerce(int), vol.Range(min=1)),
        }
    )
    if drive_enabled:
        schema = schema.extend(
            {
                vol.Optional(
                    CONF_TAKEOUT_DRIVE_FOLDER_ID, default=DEFAULT_TAKEOUT_DRIVE_FOLDER_ID
                ): str,
                vol.Optional(
                    CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC,
                    default=DEFAULT_TAKEOUT_DRIVE_DELETE_AFTER_SYNC,
                ): bool,
                vol.Optional(
                    CONF_TAKEOUT_DRIVE_DELETE_PERMANENTLY,
                    default=DEFAULT_TAKEOUT_DRIVE_DELETE_PERMANENTLY,
                ): bool,
            }
        )
    return schema


def _reconfigure_schema(backend: str) -> vol.Schema:
    """The entry.data fields of a backend - what decides where backups come
    from and go to. Backend and Drive sync stay fixed: changing those means
    a different sign-in, so a new entry. The current values come in as
    suggested values."""
    fields: dict[Any, Any] = {vol.Required(CONF_TARGET_DIR): str}
    if backend == BACKEND_TAKEOUT:
        fields[vol.Required(CONF_TAKEOUT_WATCH_DIR)] = str
    elif backend == BACKEND_RCLONE:
        fields.update(_rclone_fields())
    return vol.Schema(fields)


class GooglePhotosBackupFlowHandler(
    config_entry_oauth2_flow.AbstractOAuth2FlowHandler, domain=DOMAIN
):
    """Handles the whole `google_photos_backup` config flow.

    Subclasses AbstractOAuth2FlowHandler (which already is a ConfigFlow)
    unconditionally, even though the rclone branch and the plain-takeout
    branch never touch OAuth - that's fine, those branches just never call
    into the inherited pick_implementation/auth steps.
    """

    VERSION = CONFIG_ENTRY_VERSION
    MINOR_VERSION = CONFIG_ENTRY_MINOR_VERSION
    DOMAIN = DOMAIN

    def __init__(self) -> None:
        super().__init__()
        self._data: dict[str, Any] = {}

    @property
    def logger(self) -> logging.Logger:
        return _LOGGER

    @property
    def extra_authorize_data(self) -> dict[str, Any]:
        # Which scopes to request is the backend's own business - each
        # backend class declares them via BackupBackend.oauth_scopes, so
        # adding an OAuth-using backend doesn't mean editing an if/elif
        # chain here. Falls back to the Photos scopes when the backend
        # isn't known yet (or doesn't declare any): the OAuth steps are
        # only ever reached from a branch that has already set
        # CONF_BACKEND, so this is a belt-and-braces default rather than
        # a real code path.
        scopes = scopes_for_backend(self._data.get(CONF_BACKEND)) or OAUTH2_SCOPES
        return {"scope": " ".join(scopes), "access_type": "offline", "prompt": "consent"}

    # -- step 1: backend selection -------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._data[CONF_BACKEND] = user_input[CONF_BACKEND]
            if user_input[CONF_BACKEND] == BACKEND_LIBRARY_API:
                return await self.async_step_pick_implementation()
            if user_input[CONF_BACKEND] == BACKEND_RCLONE:
                return await self.async_step_rclone()
            return await self.async_step_takeout_drive_choice()

        schema = vol.Schema(
            {
                vol.Required(CONF_BACKEND, default=BACKEND_TAKEOUT): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(BACKENDS), translation_key=CONF_BACKEND
                    )
                )
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    # -- reauth: token refresh failed (revoked/expired grant), see
    # coordinator.py's ConfigEntryAuthFailed handling ------------------------

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        # Carry forward CONF_BACKEND (and CONF_TAKEOUT_DRIVE_SYNC) so
        # extra_authorize_data requests the same scopes as originally,
        # then re-run the normal OAuth dance; async_oauth_create_entry()
        # sees the reauth source and updates the existing entry.
        self._data[CONF_BACKEND] = entry_data.get(CONF_BACKEND)
        self._data[CONF_TAKEOUT_DRIVE_SYNC] = entry_data.get(CONF_TAKEOUT_DRIVE_SYNC, False)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm",
                description_placeholders={"title": self._get_reauth_entry().title},
            )
        return await self.async_step_pick_implementation()

    # -- OAuth2 dispatch: library_api options, takeout+Drive options, or
    # reauth completion -------------------------------------------------------

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        # Called by AbstractOAuth2FlowHandler once the OAuth dance succeeds.
        # `data` holds {"auth_implementation": ..., "token": {...}} - stash
        # it and ask for the remaining fields before finalizing. Which
        # fields depends on which backend sent us through OAuth.
        account_id = _account_id_from_token(data.get("token"))
        if account_id is not None:
            data = {**data, CONF_ACCOUNT_ID: account_id}

        if self.source == SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            # A different Google account would back up a different library
            # into the same directory, on top of the old account's sync
            # state. Entries from before the openid scope have no stored
            # account; the first reauth records it.
            known = entry.data.get(CONF_ACCOUNT_ID)
            if known is not None and account_id is not None and known != account_id:
                return self.async_abort(
                    reason="wrong_account", description_placeholders={"title": entry.title}
                )
            # Merge, never replace: the reauth only collected the token -
            # target_dir, watch_dir and every other field stay as they are.
            return self.async_update_reload_and_abort(entry, data_updates=data)

        self._data.update(data)
        if self._data.get(CONF_BACKEND) == BACKEND_TAKEOUT:
            return await self.async_step_takeout_drive_options()
        return await self.async_step_library_api_options()

    async def async_step_library_api_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await _async_validate_dirs(self.hass, user_input, watch_dir=False)
            if not errors:
                self._data.update(user_input)
                return await self._async_finalize_entry(TITLE_LIBRARY_API)
        schema = _common_schema().extend(
            {
                vol.Optional(
                    CONF_DOWNLOAD_CONCURRENCY, default=DEFAULT_DOWNLOAD_CONCURRENCY
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_DOWNLOAD_CONCURRENCY)),
            }
        )
        return self.async_show_form(
            step_id="library_api_options",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    # -- rclone ---------------------------------------------------------------

    async def async_step_rclone(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await _async_validate_rclone(self.hass, user_input)
            if not errors:
                self._data.update(user_input)
                return await self._async_finalize_entry(TITLE_RCLONE)

        schema = _common_schema().extend(_rclone_fields())
        return self.async_show_form(
            step_id="rclone",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    # -- takeout ----------------------------------------------------------------

    async def async_step_takeout_drive_choice(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask up front whether to enable Drive sync, since that decides
        whether we route through OAuth at all - can't be decided later
        inside a plain form step."""
        if user_input is not None:
            self._data[CONF_TAKEOUT_DRIVE_SYNC] = user_input[CONF_TAKEOUT_DRIVE_SYNC]
            if user_input[CONF_TAKEOUT_DRIVE_SYNC]:
                return await self.async_step_pick_implementation()
            return await self.async_step_takeout()

        schema = vol.Schema(
            {vol.Required(CONF_TAKEOUT_DRIVE_SYNC, default=DEFAULT_TAKEOUT_DRIVE_SYNC): bool}
        )
        return self.async_show_form(step_id="takeout_drive_choice", data_schema=schema)

    async def async_step_takeout(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Plain-takeout path: no Drive sync, so no OAuth needed."""
        return await self._async_takeout_form("takeout", user_input, drive_enabled=False)

    async def async_step_takeout_drive_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Takeout-with-Drive-sync path: reached after OAuth succeeds."""
        return await self._async_takeout_form(
            "takeout_drive_options", user_input, drive_enabled=True
        )

    async def _async_takeout_form(
        self, step_id: str, user_input: dict[str, Any] | None, *, drive_enabled: bool
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = {
                **await _async_validate_dirs(self.hass, user_input, watch_dir=True),
                **_validate_curl_session(user_input),
            }
            if not errors:
                self._data.update(user_input)
                return await self._async_finalize_entry(
                    TITLE_TAKEOUT_DRIVE if drive_enabled else TITLE_TAKEOUT
                )
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(
                _takeout_schema(drive_enabled=drive_enabled), user_input
            ),
            errors=errors,
        )

    async def _async_finalize_entry(self, title: str) -> ConfigFlowResult:
        """Guard against configuring the same backend + target directory
        twice (see issue #4) before actually creating the entry - called
        from every async_create_entry() call site above.

        `target_dir` is what we dedupe on: two entries writing into the
        same local directory is the actually harmful case (concurrent,
        uncoordinated writers), not "same Google account twice" (a user may
        legitimately want two entries against the same account with
        different targets/backends). The account ID from the openid scope
        is only used to keep a reauth on the same account.
        """
        await self.async_set_unique_id(
            _unique_id(self._data[CONF_BACKEND], self._data[CONF_TARGET_DIR])
        )
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=title,
            data={key: value for key, value in self._data.items() if key not in OPTION_KEYS},
            options={key: value for key, value in self._data.items() if key in OPTION_KEYS},
        )

    # -- reconfigure: directories and the rclone remote ------------------------

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        backend: str = entry.data[CONF_BACKEND]
        errors: dict[str, str] = {}
        if user_input is not None:
            if backend == BACKEND_RCLONE:
                errors = await _async_validate_rclone(self.hass, user_input)
            else:
                errors = await _async_validate_dirs(
                    self.hass, user_input, watch_dir=backend == BACKEND_TAKEOUT
                )
            if not errors:
                unique_id = _unique_id(backend, user_input[CONF_TARGET_DIR])
                if unique_id != entry.unique_id and any(
                    other.unique_id == unique_id for other in self._async_current_entries()
                ):
                    return self.async_abort(reason="already_configured")
                return self.async_update_reload_and_abort(
                    entry, unique_id=unique_id, data_updates=user_input
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                _reconfigure_schema(backend), {**entry.data, **(user_input or {})}
            ),
            errors=errors,
            description_placeholders={"title": entry.title},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> GooglePhotosBackupOptionsFlow:
        return GooglePhotosBackupOptionsFlow()


class GooglePhotosBackupOptionsFlow(OptionsFlow):
    """Lets the user change sync interval, bandwidth limit, delete-after-
    import (takeout), and (for takeout with Drive sync) the Drive folder
    without re-running setup.

    Whether Drive sync itself is enabled is NOT editable here - toggling it
    on needs a fresh OAuth round trip, which an options flow can't do; to
    add Drive sync to an existing takeout instance, remove and re-add the
    integration with the toggle checked during setup instead.

    No custom __init__/self.config_entry assignment - Home Assistant
    (2024.12 and later) populates `self.config_entry` itself; doing it
    manually is deprecated.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self.config_entry
        is_takeout = entry.data.get(CONF_BACKEND) == BACKEND_TAKEOUT
        drive_sync = bool(entry.data.get(CONF_TAKEOUT_DRIVE_SYNC))
        if user_input is not None:
            errors = _validate_curl_session(user_input)
            if not errors:
                # A cleared optional text field is simply missing from
                # user_input. Store it as "" explicitly - otherwise
                # BackupBackend._option would fall back to the value from
                # the initial setup in entry.data (entries from before 1.2),
                # and the field could never be emptied.
                if is_takeout:
                    user_input.setdefault(CONF_TAKEOUT_CURL_SESSION, "")
                    if drive_sync:
                        user_input.setdefault(CONF_TAKEOUT_DRIVE_FOLDER_ID, "")
                    old_session = entry.options.get(
                        CONF_TAKEOUT_CURL_SESSION,
                        entry.data.get(CONF_TAKEOUT_CURL_SESSION, ""),
                    )
                    if user_input[CONF_TAKEOUT_CURL_SESSION] != old_session:
                        # New (or no) session: the "expired" warnings refer
                        # to the old one. A new one that doesn't work raises
                        # them again on the next run.
                        clear_curl_session_expired(self.hass, entry.entry_id)
                return self.async_create_entry(title="", data=user_input)

        def _current(key: str, default: Any) -> Any:
            return entry.options.get(key, entry.data.get(key, default))

        schema_dict: dict[Any, Any] = {
            vol.Required(
                CONF_SYNC_INTERVAL_MINUTES,
                default=_current(CONF_SYNC_INTERVAL_MINUTES, DEFAULT_SYNC_INTERVAL_MINUTES),
            ): vol.All(vol.Coerce(int), vol.Range(min=MIN_SYNC_INTERVAL_MINUTES)),
            vol.Optional(
                CONF_BANDWIDTH_LIMIT_KBPS,
                default=_current(CONF_BANDWIDTH_LIMIT_KBPS, DEFAULT_BANDWIDTH_LIMIT_KBPS),
            ): vol.All(vol.Coerce(int), vol.Range(min=0)),
        }
        # Only library_api.py's downloader actually reads this - TakeoutBackend
        # downloads one archive at a time, rclone manages its own transfer
        # parallelism. Showing it for those backends let a value be set that
        # silently did nothing (found 2026-10-01: a takeout entry had
        # download_concurrency: 4 with no effect whatsoever).
        if entry.data.get(CONF_BACKEND) == BACKEND_LIBRARY_API:
            schema_dict[
                vol.Optional(
                    CONF_DOWNLOAD_CONCURRENCY,
                    default=_current(CONF_DOWNLOAD_CONCURRENCY, DEFAULT_DOWNLOAD_CONCURRENCY),
                )
            ] = vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_DOWNLOAD_CONCURRENCY))
        if is_takeout:
            schema_dict[
                vol.Optional(
                    CONF_TAKEOUT_DELETE_AFTER_IMPORT,
                    default=_current(
                        CONF_TAKEOUT_DELETE_AFTER_IMPORT, DEFAULT_TAKEOUT_DELETE_AFTER_IMPORT
                    ),
                )
            ] = bool
            # Text fields get a suggested_value instead of a default: with a
            # default, clearing the field brings the old value back.
            schema_dict[
                vol.Optional(
                    CONF_TAKEOUT_CURL_SESSION,
                    description={"suggested_value": _current(CONF_TAKEOUT_CURL_SESSION, "")},
                )
            ] = _MULTILINE_TEXT
            schema_dict[
                vol.Optional(
                    CONF_TAKEOUT_CURL_MAX_FILES,
                    default=_current(CONF_TAKEOUT_CURL_MAX_FILES, DEFAULT_TAKEOUT_CURL_MAX_FILES),
                )
            ] = vol.All(vol.Coerce(int), vol.Range(min=1))
            if drive_sync:
                schema_dict[
                    vol.Optional(
                        CONF_TAKEOUT_DRIVE_FOLDER_ID,
                        description={
                            "suggested_value": _current(
                                CONF_TAKEOUT_DRIVE_FOLDER_ID, DEFAULT_TAKEOUT_DRIVE_FOLDER_ID
                            )
                        },
                    )
                ] = str
                schema_dict[
                    vol.Optional(
                        CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC,
                        default=_current(
                            CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC, DEFAULT_TAKEOUT_DRIVE_DELETE_AFTER_SYNC
                        ),
                    )
                ] = bool
                schema_dict[
                    vol.Optional(
                        CONF_TAKEOUT_DRIVE_DELETE_PERMANENTLY,
                        default=_current(
                            CONF_TAKEOUT_DRIVE_DELETE_PERMANENTLY, DEFAULT_TAKEOUT_DRIVE_DELETE_PERMANENTLY
                        ),
                    )
                ] = bool

        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(schema_dict), errors=errors
        )
