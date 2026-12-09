"""Creating a backend for an entry, Application Credentials, and small
helpers of the backend base and parsers."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import config_entry_oauth2_flow
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.google_photos_backup import application_credentials
from custom_components.google_photos_backup.backends import async_create_backend
from custom_components.google_photos_backup.backends.base import BackupStats, SyncStateStore
from custom_components.google_photos_backup.backends.curl_session import parse_curl_session
from custom_components.google_photos_backup.backends.library_api import LibraryApiBackend
from custom_components.google_photos_backup.backends.rclone_backend import RcloneBackend
from custom_components.google_photos_backup.backends.takeout_backend import TakeoutBackend
from custom_components.google_photos_backup.backends.throttle import throttled_stream_to_file
from custom_components.google_photos_backup.const import (
    BACKEND_LIBRARY_API,
    BACKEND_RCLONE,
    BACKEND_TAKEOUT,
    CONF_BACKEND,
    CONF_TAKEOUT_DRIVE_SYNC,
    DOMAIN,
    OAUTH2_AUTHORIZE,
    OAUTH2_TOKEN,
)

_GET_IMPLEMENTATION = (
    "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation"
)


def _entry(hass, **data) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    return entry


async def test_backend_per_entry_type(hass):
    implementation = MagicMock(spec=config_entry_oauth2_flow.AbstractOAuth2Implementation)
    with patch(_GET_IMPLEMENTATION, return_value=implementation):
        library = await async_create_backend(
            hass, _entry(hass, **{CONF_BACKEND: BACKEND_LIBRARY_API}), SyncStateStore({})
        )
        rclone = await async_create_backend(
            hass, _entry(hass, **{CONF_BACKEND: BACKEND_RCLONE}), SyncStateStore({})
        )
        takeout = await async_create_backend(
            hass, _entry(hass, **{CONF_BACKEND: BACKEND_TAKEOUT}), SyncStateStore({})
        )
        drive = await async_create_backend(
            hass,
            _entry(hass, **{CONF_BACKEND: BACKEND_TAKEOUT, CONF_TAKEOUT_DRIVE_SYNC: True}),
            SyncStateStore({}),
        )

    assert isinstance(library, LibraryApiBackend)
    assert isinstance(library._oauth, config_entry_oauth2_flow.OAuth2Session)
    assert isinstance(rclone, RcloneBackend)
    assert isinstance(takeout, TakeoutBackend)
    assert takeout._oauth is None
    assert isinstance(drive._oauth, config_entry_oauth2_flow.OAuth2Session)


async def test_unknown_backend(hass):
    with pytest.raises(ConfigEntryError) as err:
        await async_create_backend(
            hass, _entry(hass, **{CONF_BACKEND: "carrier_pigeon"}), SyncStateStore({})
        )
    assert err.value.translation_key == "unknown_backend"


async def test_missing_application_credentials_retry(hass):
    """Older Home Assistant raises a bare ValueError when the credentials
    the entry was set up with aren't there (yet)."""
    with (
        patch(_GET_IMPLEMENTATION, side_effect=ValueError("Implementation not available")),
        pytest.raises(ConfigEntryNotReady) as err,
    ):
        await async_create_backend(
            hass, _entry(hass, **{CONF_BACKEND: BACKEND_LIBRARY_API}), SyncStateStore({})
        )
    assert err.value.translation_key == "oauth_implementation_unavailable"


async def test_home_assistants_own_oauth_errors_pass_through(hass):
    """Newer Home Assistant raises ValueError subclasses that already carry
    the right reaction - they are not turned into a plain retry."""

    class ImplementationUnavailable(HomeAssistantError, ValueError):
        pass

    with (
        patch(_GET_IMPLEMENTATION, side_effect=ImplementationUnavailable()),
        pytest.raises(ImplementationUnavailable),
    ):
        await async_create_backend(
            hass, _entry(hass, **{CONF_BACKEND: BACKEND_LIBRARY_API}), SyncStateStore({})
        )


@pytest.mark.usefixtures("current_request_with_host")
async def test_application_credentials(hass, monkeypatch):
    server = await application_credentials.async_get_authorization_server(hass)
    assert server.authorize_url == OAUTH2_AUTHORIZE
    assert server.token_url == OAUTH2_TOKEN

    placeholders = await application_credentials.async_get_description_placeholders(hass)
    assert placeholders["oauth_consent_url"].startswith("https://console.cloud.google.com/")
    assert placeholders["redirect_url"]

    # Before HA 2025.2 there is no async_get_redirect_uri: My Home Assistant.
    monkeypatch.delattr(config_entry_oauth2_flow, "async_get_redirect_uri", raising=False)
    placeholders = await application_credentials.async_get_description_placeholders(hass)
    assert placeholders["redirect_url"] == "https://my.home-assistant.io/redirect/oauth"


async def test_auth_implementation_asks_for_a_refresh_token(hass):
    implementation = await application_credentials.async_get_auth_implementation(
        hass, DOMAIN, SimpleNamespace(client_id="id", client_secret="secret")
    )
    assert implementation.extra_authorize_data["access_type"] == "offline"
    assert implementation.extra_authorize_data["prompt"] == "consent"


def test_stats_merge():
    total = BackupStats(files_downloaded=1, errors=["a"])
    total.merge(BackupStats(files_downloaded=2, files_skipped=3, bytes_downloaded=4, errors=["b"]))
    assert (total.files_downloaded, total.files_skipped, total.bytes_downloaded) == (3, 3, 4)
    assert total.errors == ["a", "b"]


@pytest.mark.parametrize(
    "text",
    [
        # `-b`/`--cookie` instead of a Cookie header.
        "curl 'https://takeout-download.usercontent.google.com/download/"
        "takeout-20260101T000000Z-1-001.zip?j=x&i=0' -b 'SID=test'",
        # No `curl 'URL'` at the start: the Takeout URL is found anywhere.
        "curl -H 'cookie: SID=test' --url "
        "https://takeout-download.usercontent.google.com/download/"
        "takeout-20260101T000000Z-1-001.zip?j=x",
    ],
)
def test_curl_variants(text):
    session = parse_curl_session(text)
    assert session is not None
    assert session.cookie == "SID=test"
    assert session.first_seq == 1


@pytest.mark.parametrize(
    "text",
    [
        # Not a numbered Takeout archive.
        "curl 'https://takeout-download.usercontent.google.com/download/x.zip' -b 'SID=test'",
        # No Takeout URL at all.
        "curl -H 'cookie: SID=test' --url https://example.com/file.zip",
    ],
)
def test_curl_without_a_takeout_archive(text):
    assert parse_curl_session(text) is None


async def test_stream_reports_progress(hass, tmp_path: Path):
    async def _chunks(_size):
        for chunk in (b"ab", b"cde"):
            yield chunk

    resp = SimpleNamespace(content=SimpleNamespace(iter_chunked=_chunks))
    seen: list[int] = []
    # A limit high enough that pacing never has to wait.
    size = await throttled_stream_to_file(
        resp, tmp_path / "file.bin", hass, 1_000_000, on_progress=seen.append
    )
    assert size == 5
    assert seen == [2, 5]
    assert (tmp_path / "file.bin").read_bytes() == b"abcde"
