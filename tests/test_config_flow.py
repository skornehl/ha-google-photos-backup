"""Config flow tests: every path through setup, reauth, reconfigure and
options.

OAuth runs end to end against Home Assistant's own Application
Credentials and OAuth callback view; only Google's token endpoint is
mocked. rclone is a small shell script in tmp_path, so the `rclone lsd`
probe really runs. Nothing here uses a real account, cookie or folder.
"""
from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from homeassistant import config_entries
from homeassistant.components.application_credentials import (
    ClientCredential,
    async_import_client_credential,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.google_photos_backup.backends import checks
from custom_components.google_photos_backup.config_flow import (
    GooglePhotosBackupFlowHandler,
    _account_id_from_token,
)
from custom_components.google_photos_backup.const import (
    BACKEND_LIBRARY_API,
    BACKEND_RCLONE,
    BACKEND_TAKEOUT,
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
    DOMAIN,
    OAUTH2_AUTHORIZE,
    OAUTH2_SCOPE_DRIVE_READONLY,
    OAUTH2_SCOPE_OPENID,
    OAUTH2_SCOPE_PICKER,
    OAUTH2_SCOPES,
    OAUTH2_TOKEN,
)

CLIENT_ID = "test-client-id"
CLIENT_SECRET = "test-client-secret"
REDIRECT_URI = "https://example.com/auth/external/callback"

_CURL = (
    "curl 'https://takeout-download.usercontent.google.com/download/"
    "takeout-20260101T000000Z-1-001.zip?j=test&i=0&user=0' -H 'cookie: SID=test-cookie'"
)
_OTHER_CURL = _CURL.replace("-001.zip", "-002.zip")


def _id_token(sub: str) -> str:
    def _part(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{_part({'alg': 'RS256'})}.{_part({'sub': sub})}.not-a-signature"


@pytest.fixture(autouse=True)
def mock_setup_entry() -> Iterator[AsyncMock]:
    """A created or reloaded entry must not start a real backend."""
    with (
        patch(
            "custom_components.google_photos_backup.async_setup_entry", return_value=True
        ) as mock,
        patch("custom_components.google_photos_backup.async_unload_entry", return_value=True),
    ):
        yield mock


@pytest.fixture
async def setup_credentials(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "application_credentials", {})
    await async_import_client_credential(
        hass, DOMAIN, ClientCredential(CLIENT_ID, CLIENT_SECRET), DOMAIN
    )


@pytest.fixture
def dirs(tmp_path) -> dict[str, str]:
    target = tmp_path / "photos"
    watch = tmp_path / "incoming"
    target.mkdir()
    watch.mkdir()
    return {"target": str(target), "watch": str(watch), "missing": str(tmp_path / "missing")}


@pytest.fixture
def fake_rclone(tmp_path) -> Callable[[str], str]:
    """An executable stand-in for rclone that runs `body` as /bin/sh."""

    def _make(body: str = "exit 0") -> str:
        path = tmp_path / "bin" / "rclone"
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
        return str(path)

    return _make


async def _start(hass: HomeAssistant, backend: str) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BACKEND: backend}
    )


async def _finish_oauth(
    hass: HomeAssistant,
    hass_client_no_auth,
    aioclient_mock,
    result: dict[str, Any],
    *,
    id_token: str | None = None,
) -> dict[str, Any]:
    """Follow the external step through HA's callback view and the
    (mocked) token endpoint. Returns the flow's next result."""
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    state = config_entry_oauth2_flow._encode_jwt(
        hass, {"flow_id": result["flow_id"], "redirect_uri": REDIRECT_URI}
    )
    client = await hass_client_no_auth()
    resp = await client.get(f"/auth/external/callback?code=abcd&state={state}")
    assert resp.status == 200

    token: dict[str, Any] = {
        "access_token": "mock-access-token",
        "refresh_token": "mock-refresh-token",
        "token_type": "Bearer",
        "expires_in": 3599,
    }
    if id_token is not None:
        token["id_token"] = id_token
    aioclient_mock.clear_requests()
    aioclient_mock.post(OAUTH2_TOKEN, json=token)
    return await hass.config_entries.flow.async_configure(result["flow_id"])


def _scopes(result: dict[str, Any]) -> list[str]:
    url = urlparse(result["url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == OAUTH2_AUTHORIZE
    query = parse_qs(url.query)
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    return query["scope"][0].split(" ")


# -- user step and library_api ------------------------------------------------


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_library_api_full_flow(hass, hass_client_no_auth, aioclient_mock, dirs):
    result = await _start(hass, BACKEND_LIBRARY_API)
    scopes = _scopes(result)
    assert OAUTH2_SCOPE_PICKER in scopes
    assert OAUTH2_SCOPE_OPENID in scopes
    assert OAUTH2_SCOPE_DRIVE_READONLY not in scopes

    result = await _finish_oauth(
        hass, hass_client_no_auth, aioclient_mock, result, id_token=_id_token("1001")
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "library_api_options"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TARGET_DIR: dirs["missing"],
            CONF_SYNC_INTERVAL_MINUTES: 30,
            CONF_BANDWIDTH_LIMIT_KBPS: 0,
            CONF_DOWNLOAD_CONCURRENCY: 2,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_TARGET_DIR: "target_dir_unavailable"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TARGET_DIR: dirs["target"],
            CONF_SYNC_INTERVAL_MINUTES: 30,
            CONF_BANDWIDTH_LIMIT_KBPS: 0,
            CONF_DOWNLOAD_CONCURRENCY: 2,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Google Photos Backup (Picker/Library API)"

    entry = result["result"]
    assert entry.unique_id == f"{BACKEND_LIBRARY_API}:{dirs['target']}"
    assert entry.minor_version == CONFIG_ENTRY_MINOR_VERSION
    assert entry.data[CONF_BACKEND] == BACKEND_LIBRARY_API
    assert entry.data[CONF_TARGET_DIR] == dirs["target"]
    assert entry.data[CONF_ACCOUNT_ID] == "1001"
    assert entry.data["auth_implementation"] == DOMAIN
    assert entry.data["token"]["refresh_token"] == "mock-refresh-token"
    assert entry.options == {
        CONF_SYNC_INTERVAL_MINUTES: 30,
        CONF_BANDWIDTH_LIMIT_KBPS: 0,
        CONF_DOWNLOAD_CONCURRENCY: 2,
    }


@pytest.mark.usefixtures("current_request_with_host")
async def test_library_api_without_credentials_aborts(hass):
    assert await async_setup_component(hass, "application_credentials", {})
    result = await _start(hass, BACKEND_LIBRARY_API)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "missing_credentials"


# -- Takeout --------------------------------------------------------------------


async def test_plain_takeout_flow(hass, dirs):
    result = await _start(hass, BACKEND_TAKEOUT)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "takeout_drive_choice"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TAKEOUT_DRIVE_SYNC: False}
    )
    assert result["step_id"] == "takeout"

    form = {
        CONF_TARGET_DIR: dirs["target"],
        CONF_SYNC_INTERVAL_MINUTES: 60,
        CONF_BANDWIDTH_LIMIT_KBPS: 0,
        CONF_TAKEOUT_WATCH_DIR: dirs["missing"],
        CONF_TAKEOUT_DELETE_AFTER_IMPORT: True,
        CONF_TAKEOUT_CURL_SESSION: "not a curl command",
        CONF_TAKEOUT_CURL_MAX_FILES: 20,
    }
    result = await hass.config_entries.flow.async_configure(result["flow_id"], form)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {
        CONF_TAKEOUT_WATCH_DIR: "watch_dir_not_found",
        CONF_TAKEOUT_CURL_SESSION: "invalid_curl_session",
    }

    form |= {CONF_TAKEOUT_WATCH_DIR: dirs["watch"], CONF_TAKEOUT_CURL_SESSION: _CURL}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], form)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Google Photos Backup (Takeout)"

    entry = result["result"]
    assert entry.unique_id == f"{BACKEND_TAKEOUT}:{dirs['target']}"
    assert entry.data == {
        CONF_BACKEND: BACKEND_TAKEOUT,
        CONF_TAKEOUT_DRIVE_SYNC: False,
        CONF_TARGET_DIR: dirs["target"],
        CONF_TAKEOUT_WATCH_DIR: dirs["watch"],
    }
    assert entry.options == {
        CONF_SYNC_INTERVAL_MINUTES: 60,
        CONF_BANDWIDTH_LIMIT_KBPS: 0,
        CONF_TAKEOUT_DELETE_AFTER_IMPORT: True,
        CONF_TAKEOUT_CURL_SESSION: _CURL,
        CONF_TAKEOUT_CURL_MAX_FILES: 20,
    }


async def test_takeout_target_dir_error(hass, dirs):
    result = await _start(hass, BACKEND_TAKEOUT)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TAKEOUT_DRIVE_SYNC: False}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TARGET_DIR: dirs["missing"],
            CONF_SYNC_INTERVAL_MINUTES: 60,
            CONF_TAKEOUT_WATCH_DIR: dirs["watch"],
        },
    )
    assert result["errors"] == {CONF_TARGET_DIR: "target_dir_unavailable"}


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_takeout_with_drive_sync_flow(hass, hass_client_no_auth, aioclient_mock, dirs):
    result = await _start(hass, BACKEND_TAKEOUT)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TAKEOUT_DRIVE_SYNC: True}
    )
    scopes = _scopes(result)
    assert OAUTH2_SCOPE_DRIVE_READONLY in scopes
    assert OAUTH2_SCOPE_OPENID in scopes
    assert OAUTH2_SCOPE_PICKER not in scopes

    # A token without an ID token still works; the entry just has no
    # account ID until the next reauth records one.
    result = await _finish_oauth(hass, hass_client_no_auth, aioclient_mock, result)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "takeout_drive_options"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TARGET_DIR: dirs["target"],
            CONF_SYNC_INTERVAL_MINUTES: 60,
            CONF_TAKEOUT_WATCH_DIR: dirs["watch"],
            CONF_TAKEOUT_DRIVE_FOLDER_ID: "folder-id",
            CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC: True,
            CONF_TAKEOUT_DRIVE_DELETE_PERMANENTLY: False,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Google Photos Backup (Takeout + Drive sync)"

    entry = result["result"]
    assert entry.unique_id == f"{BACKEND_TAKEOUT}:{dirs['target']}"
    assert CONF_ACCOUNT_ID not in entry.data
    assert entry.data[CONF_TAKEOUT_DRIVE_SYNC] is True
    assert entry.data["token"]["access_token"] == "mock-access-token"
    assert entry.options[CONF_TAKEOUT_DRIVE_FOLDER_ID] == "folder-id"
    assert entry.options[CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC] is True


# -- rclone -----------------------------------------------------------------------


def _rclone_form(target: str, binary: str, **extra: Any) -> dict[str, Any]:
    return {
        CONF_TARGET_DIR: target,
        CONF_SYNC_INTERVAL_MINUTES: 60,
        CONF_BANDWIDTH_LIMIT_KBPS: 0,
        CONF_RCLONE_REMOTE_NAME: "gphotos",
        CONF_RCLONE_BINARY: binary,
        CONF_RCLONE_SOURCE_PATH: "media/by-month",
        **extra,
    }


async def test_rclone_flow(hass, dirs, fake_rclone, tmp_path):
    config_file = tmp_path / "rclone.conf"
    config_file.write_text("")
    # The probe passes its arguments on; the script only accepts the ones
    # the integration is meant to send.
    binary = fake_rclone(
        f'[ "$1 $2 $3 $4" = "--config {config_file} lsd gphotos:" ] || exit 3'
    )

    result = await _start(hass, BACKEND_RCLONE)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "rclone"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        _rclone_form(dirs["target"], binary, **{CONF_RCLONE_CONFIG_PATH: str(config_file)}),
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Google Photos Backup (rclone)"

    entry = result["result"]
    assert entry.unique_id == f"{BACKEND_RCLONE}:{dirs['target']}"
    assert entry.data[CONF_RCLONE_REMOTE_NAME] == "gphotos"
    assert entry.data[CONF_RCLONE_CONFIG_PATH] == str(config_file)
    assert entry.options == {CONF_SYNC_INTERVAL_MINUTES: 60, CONF_BANDWIDTH_LIMIT_KBPS: 0}


@pytest.mark.parametrize(
    ("script", "extra", "errors"),
    [
        ("echo 'didn't find section in config file' >&2; exit 1", {},
         {CONF_RCLONE_REMOTE_NAME: "rclone_remote_failed"}),
        ("exit 0", {CONF_RCLONE_CONFIG_PATH: "/nonexistent/rclone.conf"},
         {CONF_RCLONE_CONFIG_PATH: "rclone_config_not_found"}),
        ("exit 0", {CONF_RCLONE_REMOTE_NAME: ""},
         {CONF_RCLONE_REMOTE_NAME: "rclone_remote_missing"}),
        ("exit 0", {CONF_RCLONE_BINARY: "/nonexistent/rclone"},
         {CONF_RCLONE_BINARY: "rclone_not_found"}),
    ],
)
async def test_rclone_flow_errors(hass, dirs, fake_rclone, script, extra, errors):
    binary = fake_rclone(script)
    result = await _start(hass, BACKEND_RCLONE)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _rclone_form(dirs["target"], binary, **extra)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == errors

    # Fixing the input finishes the flow - also when the fix is to leave an
    # optional field empty: the form shows the last input as suggested
    # values, not as defaults that would fill the empty field again.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _rclone_form(dirs["target"], fake_rclone("exit 0"))
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_rclone_probe_timeout(hass, dirs, fake_rclone, monkeypatch):
    monkeypatch.setattr(checks, "RCLONE_PROBE_TIMEOUT_SECONDS", 0.2)
    binary = fake_rclone("exec sleep 30")
    result = await _start(hass, BACKEND_RCLONE)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _rclone_form(dirs["target"], binary)
    )
    assert result["errors"] == {CONF_RCLONE_REMOTE_NAME: "rclone_remote_failed"}


async def test_rclone_binary_that_cannot_run(hass, dirs, tmp_path):
    """On PATH and executable, but not a program: the probe's exec fails."""
    binary = tmp_path / "rclone"
    binary.write_bytes(b"\x00\x01not an executable")
    binary.chmod(0o755)
    result = await _start(hass, BACKEND_RCLONE)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _rclone_form(dirs["target"], str(binary))
    )
    assert result["errors"] == {CONF_RCLONE_BINARY: "rclone_not_found"}


async def test_same_backend_and_target_dir_is_aborted(hass, dirs, fake_rclone):
    binary = fake_rclone()
    result = await _start(hass, BACKEND_RCLONE)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _rclone_form(dirs["target"], binary)
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY

    result = await _start(hass, BACKEND_RCLONE)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        _rclone_form(dirs["target"], binary, **{CONF_RCLONE_REMOTE_NAME: "another"}),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"

    # Same backend, different directory: fine.
    result = await _start(hass, BACKEND_RCLONE)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _rclone_form(dirs["watch"], binary)
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


# -- reauth -------------------------------------------------------------------------


def _oauth_entry(hass: HomeAssistant, dirs: dict[str, str], **data: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Google Photos Backup (Takeout + Drive sync)",
        version=1,
        minor_version=CONFIG_ENTRY_MINOR_VERSION,
        unique_id=f"{BACKEND_TAKEOUT}:{dirs['target']}",
        data={
            CONF_BACKEND: BACKEND_TAKEOUT,
            CONF_TAKEOUT_DRIVE_SYNC: True,
            CONF_TARGET_DIR: dirs["target"],
            CONF_TAKEOUT_WATCH_DIR: dirs["watch"],
            "auth_implementation": DOMAIN,
            "token": {"access_token": "old", "refresh_token": "old-refresh"},
            **data,
        },
        options={CONF_SYNC_INTERVAL_MINUTES: 60},
    )
    entry.add_to_hass(hass)
    return entry


async def _reauth(hass, hass_client_no_auth, aioclient_mock, entry, id_token):
    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"]["title"] == entry.title

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert OAUTH2_SCOPE_DRIVE_READONLY in _scopes(result)
    return await _finish_oauth(
        hass, hass_client_no_auth, aioclient_mock, result, id_token=id_token
    )


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_reauth_same_account(hass, hass_client_no_auth, aioclient_mock, dirs):
    entry = _oauth_entry(hass, dirs, **{CONF_ACCOUNT_ID: "1001"})

    result = await _reauth(hass, hass_client_no_auth, aioclient_mock, entry, _id_token("1001"))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["token"]["access_token"] == "mock-access-token"
    # Only the token changes; everything set up before stays.
    assert entry.data[CONF_TARGET_DIR] == dirs["target"]
    assert entry.data[CONF_TAKEOUT_WATCH_DIR] == dirs["watch"]
    assert entry.data[CONF_TAKEOUT_DRIVE_SYNC] is True
    assert entry.data[CONF_ACCOUNT_ID] == "1001"
    assert entry.options == {CONF_SYNC_INTERVAL_MINUTES: 60}


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_reauth_with_another_account_is_refused(
    hass, hass_client_no_auth, aioclient_mock, dirs
):
    entry = _oauth_entry(hass, dirs, **{CONF_ACCOUNT_ID: "1001"})

    result = await _reauth(hass, hass_client_no_auth, aioclient_mock, entry, _id_token("2002"))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert result["description_placeholders"]["title"] == entry.title
    assert entry.data["token"]["access_token"] == "old"
    assert entry.data[CONF_ACCOUNT_ID] == "1001"


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_reauth_records_the_account_of_an_older_entry(
    hass, hass_client_no_auth, aioclient_mock, dirs
):
    """Entries set up before the openid scope have no account ID yet."""
    entry = _oauth_entry(hass, dirs)

    result = await _reauth(hass, hass_client_no_auth, aioclient_mock, entry, _id_token("3003"))
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_ACCOUNT_ID] == "3003"


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_reauth_without_id_token_keeps_the_known_account(
    hass, hass_client_no_auth, aioclient_mock, dirs
):
    entry = _oauth_entry(hass, dirs, **{CONF_ACCOUNT_ID: "1001"})

    result = await _reauth(hass, hass_client_no_auth, aioclient_mock, entry, None)
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_ACCOUNT_ID] == "1001"


# -- reconfigure --------------------------------------------------------------------


def _entry(hass: HomeAssistant, backend: str, target: str, **data: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"Backup {backend}",
        minor_version=CONFIG_ENTRY_MINOR_VERSION,
        unique_id=f"{backend}:{target}",
        data={CONF_BACKEND: backend, CONF_TARGET_DIR: target, **data},
        options={CONF_SYNC_INTERVAL_MINUTES: 60},
    )
    entry.add_to_hass(hass)
    return entry


async def test_reconfigure_library_api(hass, dirs):
    entry = _entry(hass, BACKEND_LIBRARY_API, dirs["target"], token={"access_token": "x"})

    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["description_placeholders"] == {"title": entry.title}
    assert set(result["data_schema"].schema) == {CONF_TARGET_DIR}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TARGET_DIR: dirs["missing"]}
    )
    assert result["errors"] == {CONF_TARGET_DIR: "target_dir_unavailable"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TARGET_DIR: dirs["watch"]}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_TARGET_DIR] == dirs["watch"]
    assert entry.data["token"] == {"access_token": "x"}
    assert entry.unique_id == f"{BACKEND_LIBRARY_API}:{dirs['watch']}"


async def test_reconfigure_takeout(hass, dirs, tmp_path):
    entry = _entry(
        hass, BACKEND_TAKEOUT, dirs["target"], **{CONF_TAKEOUT_WATCH_DIR: dirs["watch"]}
    )
    new_watch = tmp_path / "new-incoming"

    result = await entry.start_reconfigure_flow(hass)
    assert set(result["data_schema"].schema) == {CONF_TARGET_DIR, CONF_TAKEOUT_WATCH_DIR}

    form = {CONF_TARGET_DIR: dirs["target"], CONF_TAKEOUT_WATCH_DIR: str(new_watch)}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], form)
    assert result["errors"] == {CONF_TAKEOUT_WATCH_DIR: "watch_dir_not_found"}

    new_watch.mkdir()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], form)
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_TAKEOUT_WATCH_DIR] == str(new_watch)
    # Same target directory, same unique ID.
    assert entry.unique_id == f"{BACKEND_TAKEOUT}:{dirs['target']}"


async def test_reconfigure_rclone(hass, dirs, fake_rclone):
    entry = _entry(
        hass,
        BACKEND_RCLONE,
        dirs["target"],
        **{CONF_RCLONE_REMOTE_NAME: "gphotos", CONF_RCLONE_BINARY: "rclone"},
    )

    result = await entry.start_reconfigure_flow(hass)
    assert set(result["data_schema"].schema) == {
        CONF_TARGET_DIR,
        CONF_RCLONE_REMOTE_NAME,
        CONF_RCLONE_BINARY,
        CONF_RCLONE_CONFIG_PATH,
        CONF_RCLONE_SOURCE_PATH,
    }

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TARGET_DIR: dirs["target"],
            CONF_RCLONE_REMOTE_NAME: "new-remote",
            CONF_RCLONE_BINARY: fake_rclone("exit 1"),
        },
    )
    assert result["errors"] == {CONF_RCLONE_REMOTE_NAME: "rclone_remote_failed"}

    binary = fake_rclone("exit 0")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TARGET_DIR: dirs["target"],
            CONF_RCLONE_REMOTE_NAME: "new-remote",
            CONF_RCLONE_BINARY: binary,
        },
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_RCLONE_REMOTE_NAME] == "new-remote"
    assert entry.data[CONF_RCLONE_BINARY] == binary


async def test_reconfigure_onto_another_entries_directory_is_refused(hass, dirs):
    entry = _entry(hass, BACKEND_LIBRARY_API, dirs["target"])
    _entry(hass, BACKEND_LIBRARY_API, dirs["watch"])

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TARGET_DIR: dirs["watch"]}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_TARGET_DIR] == dirs["target"]


# -- options ------------------------------------------------------------------------


async def test_options_library_api(hass, dirs):
    entry = _entry(hass, BACKEND_LIBRARY_API, dirs["target"])

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert set(result["data_schema"].schema) == {
        CONF_SYNC_INTERVAL_MINUTES,
        CONF_BANDWIDTH_LIMIT_KBPS,
        CONF_DOWNLOAD_CONCURRENCY,
    }

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_SYNC_INTERVAL_MINUTES: 120, CONF_BANDWIDTH_LIMIT_KBPS: 500, CONF_DOWNLOAD_CONCURRENCY: 3},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        CONF_SYNC_INTERVAL_MINUTES: 120,
        CONF_BANDWIDTH_LIMIT_KBPS: 500,
        CONF_DOWNLOAD_CONCURRENCY: 3,
    }


async def test_options_rclone(hass, dirs):
    entry = _entry(hass, BACKEND_RCLONE, dirs["target"], **{CONF_RCLONE_REMOTE_NAME: "gphotos"})

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert set(result["data_schema"].schema) == {
        CONF_SYNC_INTERVAL_MINUTES,
        CONF_BANDWIDTH_LIMIT_KBPS,
    }
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SYNC_INTERVAL_MINUTES: 15}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_SYNC_INTERVAL_MINUTES] == 15


async def test_options_takeout(hass, dirs):
    entry = _entry(
        hass,
        BACKEND_TAKEOUT,
        dirs["target"],
        **{CONF_TAKEOUT_WATCH_DIR: dirs["watch"], CONF_TAKEOUT_DRIVE_SYNC: False},
    )
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_TAKEOUT_CURL_SESSION: _CURL}
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert set(result["data_schema"].schema) == {
        CONF_SYNC_INTERVAL_MINUTES,
        CONF_BANDWIDTH_LIMIT_KBPS,
        CONF_TAKEOUT_DELETE_AFTER_IMPORT,
        CONF_TAKEOUT_CURL_SESSION,
        CONF_TAKEOUT_CURL_MAX_FILES,
    }

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_SYNC_INTERVAL_MINUTES: 60, CONF_TAKEOUT_CURL_SESSION: "garbage"},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_TAKEOUT_CURL_SESSION: "invalid_curl_session"}

    # The same session again: the "session expired" issue stays.
    with patch(
        "custom_components.google_photos_backup.config_flow.clear_curl_session_expired"
    ) as clear:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_SYNC_INTERVAL_MINUTES: 60, CONF_TAKEOUT_CURL_SESSION: _CURL},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    clear.assert_not_called()

    # A new session clears it.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with patch(
        "custom_components.google_photos_backup.config_flow.clear_curl_session_expired"
    ) as clear:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_SYNC_INTERVAL_MINUTES: 60, CONF_TAKEOUT_CURL_SESSION: _OTHER_CURL},
        )
    clear.assert_called_once_with(hass, entry.entry_id)
    assert entry.options[CONF_TAKEOUT_CURL_SESSION] == _OTHER_CURL

    # Clearing the field stores "", so the value can't come back from data.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SYNC_INTERVAL_MINUTES: 60}
    )
    assert entry.options[CONF_TAKEOUT_CURL_SESSION] == ""


async def test_options_takeout_with_drive_sync(hass, dirs):
    """An entry from before 1.2 still reads its values from data."""
    entry = _entry(
        hass,
        BACKEND_TAKEOUT,
        dirs["target"],
        **{
            CONF_TAKEOUT_WATCH_DIR: dirs["watch"],
            CONF_TAKEOUT_DRIVE_SYNC: True,
            CONF_TAKEOUT_DRIVE_FOLDER_ID: "folder-from-data",
        },
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    schema = result["data_schema"].schema
    assert {
        CONF_TAKEOUT_DRIVE_FOLDER_ID,
        CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC,
        CONF_TAKEOUT_DRIVE_DELETE_PERMANENTLY,
    } <= set(schema)
    folder_key = next(key for key in schema if key == CONF_TAKEOUT_DRIVE_FOLDER_ID)
    assert folder_key.description == {"suggested_value": "folder-from-data"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_SYNC_INTERVAL_MINUTES: 60, CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC: True},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_TAKEOUT_DRIVE_FOLDER_ID] == ""
    assert entry.options[CONF_TAKEOUT_DRIVE_DELETE_AFTER_SYNC] is True


# -- helpers --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ({"id_token": _id_token("42")}, "42"),
        (None, None),
        ({}, None),
        ({"id_token": 42}, None),
        ({"id_token": "no-dots"}, None),
        ({"id_token": "a.!!!.c"}, None),
        ({"id_token": "a." + base64.urlsafe_b64encode(b"[1]").decode() + ".c"}, None),
        ({"id_token": "a." + base64.urlsafe_b64encode(b'{"sub": ""}').decode() + ".c"}, None),
        ({"id_token": "a." + base64.urlsafe_b64encode(b'{"sub": 7}').decode() + ".c"}, None),
    ],
)
def test_account_id_from_token(token, expected):
    assert _account_id_from_token(token) == expected


def test_scopes_fall_back_to_photos_before_a_backend_is_chosen():
    flow = GooglePhotosBackupFlowHandler()
    assert flow.extra_authorize_data["scope"] == " ".join(OAUTH2_SCOPES)
    assert flow.logger.name == "custom_components.google_photos_backup.config_flow"
