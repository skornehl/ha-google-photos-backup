"""LibraryApiBackend end to end against a scripted Google: validation, a
new picker session, finishing one page by page, and the app-created
items listing. Downloads write real files into tmp_path."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.google_photos_backup.backends import library_api as library_api_module
from custom_components.google_photos_backup.backends.base import BackendNotReady, SyncStateStore
from custom_components.google_photos_backup.backends.library_api import LibraryApiBackend
from custom_components.google_photos_backup.const import (
    CONF_PICKER_SESSION_EXPIRES,
    CONF_PICKER_SESSION_ID,
    CONF_PICKER_SESSION_URI,
    CONF_TARGET_DIR,
)


class _Resp:
    def __init__(self, status: int = 200, payload: Any = None) -> None:
        self.status = status
        self._payload = {} if payload is None else payload

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def json(self) -> Any:
        return self._payload


class _Google:
    """Answers each request through `handler(method, url, params)` and
    records it."""

    def __init__(self, handler: Callable[[str, str, dict[str, Any]], _Resp]) -> None:
        self.handler = handler
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.async_ensure_token_valid = AsyncMock()

    async def async_request(self, method: str, url: str, **kwargs: Any) -> _Resp:
        params = dict(kwargs.get("params") or {})
        self.calls.append((method, url, params))
        return self.handler(method, url, params)


@pytest.fixture(autouse=True)
def _fake_download(monkeypatch):
    async def _stream(resp, dest, hass, limit_kbps, pacer=None):
        dest.write_bytes(b"media")
        return 5

    monkeypatch.setattr(library_api_module, "throttled_stream_to_file", _stream)


def _backend(tmp_path: Path, google: _Google, state: dict | None = None) -> LibraryApiBackend:
    hass = MagicMock()
    hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *a: fn(*a))
    entry = SimpleNamespace(data={CONF_TARGET_DIR: str(tmp_path)}, options={})
    return LibraryApiBackend(hass, entry, SyncStateStore(state or {}), oauth_session=google)


def _item(item_id: str | None, **media: Any) -> dict[str, Any]:
    return {
        "id": item_id,
        "createTime": media.pop("createTime", "2026-05-01T10:00:00Z"),
        "mediaFile": {"baseUrl": "https://lh3.example/x", "filename": f"{item_id}.jpg", **media},
    }


async def test_validate(tmp_path):
    google = _Google(lambda *a: _Resp())
    await _backend(tmp_path, google).async_validate()
    google.async_ensure_token_valid.assert_awaited_once()

    with pytest.raises(BackendNotReady) as err:
        await _backend(tmp_path / "missing", google).async_validate()
    assert err.value.translation_key == "target_dir_unavailable"


async def test_start_picker_session(tmp_path):
    google = _Google(
        lambda *a: _Resp(
            payload={
                "id": "session-1",
                "pickerUri": "https://photos.google.com/picker/session-1",
                "expireTime": "2026-12-09T12:00:00Z",
            }
        )
    )
    backend = _backend(tmp_path, google)
    assert await backend.async_start_picker_session() == "https://photos.google.com/picker/session-1"
    assert backend.state.get(CONF_PICKER_SESSION_ID) == "session-1"
    assert backend.state.get(CONF_PICKER_SESSION_URI) == "https://photos.google.com/picker/session-1"
    assert backend.state.get(CONF_PICKER_SESSION_EXPIRES) == "2026-12-09T12:00:00Z"


@pytest.mark.parametrize("payload", [["not", "a", "dict"], {"id": "s"}, {"pickerUri": 5}])
async def test_start_picker_session_with_an_odd_answer(tmp_path, payload):
    backend = _backend(tmp_path, _Google(lambda *a: _Resp(payload=payload)))
    with pytest.raises(ValueError):
        await backend.async_start_picker_session()
    assert backend.state.get(CONF_PICKER_SESSION_ID) is None


async def test_run_without_a_session_lists_app_created_items(tmp_path):
    pages = {
        None: {
            "mediaItems": [
                {
                    "id": "lib-1",
                    "baseUrl": "https://lh3.example/lib-1",
                    "filename": "lib-1.jpg",
                    "mimeType": "image/jpeg",
                    "mediaMetadata": {"creationTime": "2026-03-01T08:00:00Z"},
                }
            ],
            "nextPageToken": "page-2",
        },
        "page-2": {},
    }

    def handler(method, url, params):
        if url.endswith("/mediaItems") and "photoslibrary" in url:
            return _Resp(payload=pages[params.get("pageToken")])
        return _Resp()

    google = _Google(handler)
    backend = _backend(tmp_path, google)

    stats = await backend.async_run_backup()
    assert stats.errors == []
    assert stats.files_downloaded == 1
    assert (tmp_path / "2026" / "2026-03" / "lib-1.jpg").is_file()
    assert backend.state.get("library_page_token") == "page-2"

    # The next run continues where this one stopped.
    stats = await backend.async_run_backup()
    assert google.calls[-1][2] == {"pageSize": 100, "pageToken": "page-2"}
    assert backend.state.get("library_page_token") is None


@pytest.mark.parametrize(
    ("response", "error"),
    [(_Resp(403), None), (_Resp(500), "Library API sync failed: HTTP 500")],
)
async def test_app_created_items_errors(tmp_path, response, error):
    backend = _backend(tmp_path, _Google(lambda *a: response))
    stats = await backend.async_run_backup()
    assert stats.errors == ([error] if error else [])


async def test_finish_picker_session_page_by_page(tmp_path):
    pages = {
        None: {
            "mediaItems": [
                _item("p-1"),
                _item(None),
                _item("p-no-url", baseUrl=None),
                _item("p-video", mimeType="video/mp4", createTime="not a date"),
            ],
            "nextPageToken": "page-2",
        },
        "page-2": {"mediaItems": [_item("p-done"), _item("p-2", createTime=None)]},
    }

    def handler(method, url, params):
        if method == "GET" and url.endswith("/sessions/session-1"):
            return _Resp(payload={"mediaItemsSet": True})
        if method == "GET" and url == "https://photospicker.googleapis.com/v1/mediaItems":
            assert params["sessionId"] == "session-1"
            return _Resp(payload=pages[params.get("pageToken")])
        if "photoslibrary" in url:
            return _Resp(403)
        return _Resp()

    google = _Google(handler)
    backend = _backend(
        tmp_path,
        google,
        state={CONF_PICKER_SESSION_ID: "session-1", "processed_ids": ["p-done"]},
    )

    stats = await backend.async_run_backup()

    assert stats.files_downloaded == 3
    assert stats.files_skipped == 1
    assert stats.errors == [
        "Picker item without an id in the response - skipped",
        "p-no-url.jpg: no baseUrl in the picker response",
    ]
    assert sorted(backend.state.get("processed_ids")) == ["p-1", "p-2", "p-done", "p-video"]
    assert ("DELETE", "https://photospicker.googleapis.com/v1/sessions/session-1", {}) in google.calls
    assert backend.state.get(CONF_PICKER_SESSION_ID) is None
    # A video is fetched with =dv, a photo with =d.
    downloads = [url for method, url, _ in google.calls if url.startswith("https://lh3.example/")]
    assert sorted(downloads) == [
        "https://lh3.example/x=d",
        "https://lh3.example/x=d",
        "https://lh3.example/x=dv",
    ]


async def test_picker_session_not_finished_yet(tmp_path):
    def handler(method, url, params):
        if url.endswith("/sessions/session-1"):
            return _Resp(payload={"mediaItemsSet": False})
        return _Resp(403)

    backend = _backend(tmp_path, _Google(handler), state={CONF_PICKER_SESSION_ID: "session-1"})
    stats = await backend.async_run_backup()
    assert stats.files_downloaded == 0
    assert stats.errors == []
    assert backend.state.get(CONF_PICKER_SESSION_ID) == "session-1"
