"""TakeoutBackend paths the scenario tests don't reach: Drive listing
pages and skips, a local copy that is complete or truncated, failing
downloads and cleanups, .tgz archives, the sidecar prefix fallback and
stopping an import."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.google_photos_backup.backends import takeout_backend as takeout_module
from custom_components.google_photos_backup.backends.base import (
    BackendNotReady,
    BackupStats,
    SyncStateStore,
)
from custom_components.google_photos_backup.backends.takeout_backend import (
    EXTRACT_PREFIX,
    TakeoutBackend,
    _cleanup_stale_extract_dirs,
)
from custom_components.google_photos_backup.const import (
    CONF_TAKEOUT_DRIVE_DELETE_PERMANENTLY,
    CONF_TAKEOUT_WATCH_DIR,
    CONF_TARGET_DIR,
)

DRIVE = "https://www.googleapis.com/drive/v3/files"


def _zip_bytes(name: str = "a.jpg") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"Takeout/Google Photos/{name}", b"content")
    return buf.getvalue()


class _Resp:
    def __init__(self, status: int = 200, payload: Any = None, body: bytes = b"") -> None:
        self.status = status
        self._payload = payload or {}

        async def _iter_chunked(_size):
            yield body

        self.content = SimpleNamespace(iter_chunked=_iter_chunked)

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def json(self) -> Any:
        return self._payload


class _Drive:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.async_ensure_token_valid = AsyncMock()

    async def async_request(self, method: str, url: str, **kwargs: Any) -> _Resp:
        params = dict(kwargs.get("params") or {})
        self.calls.append((method, url, params))
        return self.handler(method, url, params)


def _backend(
    tmp_path: Path, oauth=None, *, options: dict | None = None, state: dict | None = None
) -> TakeoutBackend:
    watch_dir = tmp_path / "watch"
    target_dir = tmp_path / "target"
    watch_dir.mkdir(exist_ok=True)
    target_dir.mkdir(exist_ok=True)
    entry = SimpleNamespace(
        entry_id="e",
        title="t",
        data={CONF_TAKEOUT_WATCH_DIR: str(watch_dir), CONF_TARGET_DIR: str(target_dir)},
        options=options or {},
    )
    hass = MagicMock()
    hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *a: fn(*a))
    hass.loop = SimpleNamespace(call_soon_threadsafe=lambda fn, *a: fn(*a))
    return TakeoutBackend(hass, entry, SyncStateStore(state or {}), oauth_session=oauth)


async def test_validate_checks_dirs_and_the_drive_token(tmp_path):
    drive = _Drive(lambda *a: _Resp())
    backend = _backend(tmp_path, drive)
    await backend.async_validate()
    drive.async_ensure_token_valid.assert_awaited_once()

    (tmp_path / "watch").rmdir()
    with pytest.raises(BackendNotReady) as err:
        await backend.async_validate()
    assert err.value.translation_key == "watch_dir_not_found"


async def test_terminate_warns_when_the_import_does_not_stop(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(takeout_module, "IMPORT_STOP_TIMEOUT_SECONDS", 0.01)
    backend = _backend(tmp_path)
    backend._import_idle.clear()
    with caplog.at_level(logging.WARNING):
        await backend.async_terminate()
    assert "did not stop" in caplog.text


async def test_drive_listing_pages_skips_and_local_copies(tmp_path):
    complete = "takeout-20260101T000000Z-1-001.zip"
    truncated = "takeout-20260101T000000Z-1-002.zip"
    failing = "takeout-20260101T000000Z-1-003.zip"
    body = _zip_bytes()
    backend = _backend(tmp_path, state={"downloaded_drive_file_ids": ["seen"]})
    watch = tmp_path / "watch"
    (watch / complete).write_bytes(body)
    (watch / truncated).write_bytes(body[:10])

    pages = {
        None: {
            "files": [
                {"name": "takeout-no-id.zip"},
                {"id": "seen", "name": "takeout-20251201T000000Z-1-001.zip"},
                {"id": "doc", "name": "takeout-notes.txt"},
                {"id": "f1", "name": complete, "size": str(len(body))},
            ],
            "nextPageToken": "page-2",
        },
        "page-2": {
            "files": [
                {"id": "f2", "name": truncated, "size": str(len(body))},
                {"id": "f3", "name": failing, "size": "123"},
            ]
        },
    }

    def handler(method, url, params):
        if url == DRIVE:
            return _Resp(payload=pages[params.get("pageToken")])
        if url == f"{DRIVE}/f2":
            return _Resp(body=body)
        return _Resp(status=500)

    backend._oauth = drive = _Drive(handler)
    stats = BackupStats()
    queue: asyncio.Queue = asyncio.Queue()

    await backend._sync_drive_folder(watch, stats, queue)

    # The complete copy is kept without a download, the truncated one is
    # fetched again, the failing one leaves nothing behind.
    downloads = [url for method, url, params in drive.calls if params.get("alt") == "media"]
    assert downloads == [f"{DRIVE}/f2", f"{DRIVE}/f3"]
    assert (watch / truncated).read_bytes() == body
    assert not (watch / failing).exists()
    assert stats.errors == [f"Drive download of {failing} failed: HTTP 500"]
    assert backend.state.get("downloaded_drive_file_ids") == ["seen", "f1", "f2"]
    assert [queue.get_nowait().name for _ in range(queue.qsize())] == [truncated]


async def test_drive_listing_failure(tmp_path):
    backend = _backend(tmp_path, _Drive(lambda *a: _Resp(status=503)))
    stats = BackupStats()
    await backend._sync_drive_folder(tmp_path / "watch", stats, MagicMock())
    assert stats.errors == ["Drive query failed: HTTP 503"]


async def test_drive_cleanup_edge_cases(tmp_path):
    stats = BackupStats()
    # Drive sync was turned off after the archive was recorded: nothing to do.
    await _backend(tmp_path)._cleanup_drive_file("f1", "a.zip", stats)
    assert stats.errors == []

    def failing(method, url, params):
        raise ConnectionError("reset")

    backend = _backend(
        tmp_path,
        _Drive(failing),
        options={CONF_TAKEOUT_DRIVE_DELETE_PERMANENTLY: True},
    )
    await backend._cleanup_drive_file("f1", "a.zip", stats)
    assert stats.errors == ["Cleaning up a.zip in Drive failed: reset"]


async def test_tgz_archive_is_imported(tmp_path):
    backend = _backend(tmp_path)
    content = b"tgz-content"
    sidecar = json.dumps({"photoTakenTime": {"timestamp": "1623758400"}}).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in (
            ("Takeout/Google Photos/b.jpg", content),
            ("Takeout/Google Photos/b.jpg.json", sidecar),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    (tmp_path / "watch" / "takeout-20260101T000000Z-1-001.tgz").write_bytes(buf.getvalue())

    stats = await backend.async_run_backup()

    assert stats.errors == []
    assert stats.archives_done == 1
    imported = list((tmp_path / "target").rglob("b.jpg"))
    assert [p.read_bytes() for p in imported] == [content]
    assert imported[0].parent.name == "2021-06"


async def test_failing_import_stops_the_run_when_asked_to(tmp_path):
    backend = _backend(tmp_path)
    for seq in (1, 2):
        (tmp_path / "watch" / f"takeout-20260101T000000Z-1-00{seq}.zip").write_bytes(_zip_bytes())

    def _import(archive, target_dir, stats):
        backend._stop_requested.set()
        raise RuntimeError("disk gone")

    backend._import_archive = _import
    stats = await backend.async_run_backup()
    # The second archive is not even tried once a stop was requested.
    assert stats.errors == ["takeout-20260101T000000Z-1-001.zip: disk gone"]


def test_free_space_unknown_lets_the_extraction_decide(tmp_path, monkeypatch):
    def _fail(path):
        raise OSError("no statvfs")

    monkeypatch.setattr(takeout_module.shutil, "disk_usage", _fail)
    TakeoutBackend._require_free_space("a.zip", 10**15, tmp_path)


def test_sidecar_found_by_longest_shared_prefix(tmp_path):
    media = tmp_path / "PXL_20210615_120000123.MP.jpg"
    media.write_bytes(b"x")
    # Takeout cut the sidecar name short.
    (tmp_path / "PXL_20210615_120000123.MP.jp.json").write_text("{}")
    (tmp_path / "PXL_2021.json").write_text("{}")
    (tmp_path / "unrelated.json").write_text("{}")

    found = TakeoutBackend._find_sidecar(media, None)
    assert found == tmp_path / "PXL_20210615_120000123.MP.jp.json"


def test_stale_extract_dir_cleanup_skips_files(tmp_path):
    (tmp_path / f"{EXTRACT_PREFIX}leftover").mkdir()
    (tmp_path / f"{EXTRACT_PREFIX}a-file").write_text("not a dir")
    _cleanup_stale_extract_dirs(tmp_path)
    assert not (tmp_path / f"{EXTRACT_PREFIX}leftover").exists()
    assert (tmp_path / f"{EXTRACT_PREFIX}a-file").is_file()
