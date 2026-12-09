"""RcloneBackend against a stand-in rclone: a shell script that checks the
arguments it gets and prints what real rclone would."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.google_photos_backup.backends import rclone_backend
from custom_components.google_photos_backup.backends.base import BackendNotReady, SyncStateStore
from custom_components.google_photos_backup.backends.rclone_backend import RcloneBackend
from custom_components.google_photos_backup.const import (
    CONF_BANDWIDTH_LIMIT_KBPS,
    CONF_RCLONE_BINARY,
    CONF_RCLONE_CONFIG_PATH,
    CONF_RCLONE_REMOTE_NAME,
    CONF_TARGET_DIR,
    DOMAIN,
)


def _script(tmp_path: Path, body: str) -> str:
    path = tmp_path / "rclone"
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


def _backend(
    hass, tmp_path: Path, binary: str, *, limit_kbps: int = 0, **extra
) -> RcloneBackend:
    target = tmp_path / "photos"
    target.mkdir(exist_ok=True)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_TARGET_DIR: str(target),
            CONF_RCLONE_REMOTE_NAME: "gphotos",
            CONF_RCLONE_BINARY: binary,
            **extra,
        },
        options={CONF_BANDWIDTH_LIMIT_KBPS: limit_kbps},
    )
    return RcloneBackend(hass, entry, SyncStateStore({}))


async def test_validate(hass, tmp_path):
    backend = _backend(hass, tmp_path, _script(tmp_path, "exit 0"))
    await backend.async_validate()

    backend = _backend(hass, tmp_path, str(tmp_path / "no-rclone"))
    with pytest.raises(BackendNotReady) as err:
        await backend.async_validate()
    assert err.value.translation_key == "rclone_not_found"


async def test_run_counts_from_the_stats_line(hass, tmp_path):
    config = tmp_path / "rclone.conf"
    config.write_text("")
    lines = [
        {"level": "info", "msg": "Copied (new)", "object": "a.jpg", "size": 10},
        {"level": "info", "msg": "Unchanged skipping", "object": "b.jpg"},
        {"level": "error", "msg": "Failed to copy: quota exceeded", "object": "c.jpg"},
        ["not", "an", "object"],
        {"level": "notice", "msg": "", "stats": {"transfers": 3, "bytes": 300, "checks": 4}},
    ]
    log = "\n".join(json.dumps(line) for line in lines) + "\n{broken json\nplain text"
    (tmp_path / "log.txt").write_text(log)
    binary = _script(
        tmp_path,
        f'[ "$1 $2 $3" = "--config {config} copy" ] || exit 9\n'
        'case "$*" in *"--bwlimit 512k"*) ;; *) exit 8 ;; esac\n'
        f"cat {tmp_path / 'log.txt'} >&2",
    )
    backend = _backend(
        hass, tmp_path, binary, limit_kbps=512, **{CONF_RCLONE_CONFIG_PATH: str(config)}
    )

    stats = await backend.async_run_backup()

    assert stats.errors == ["Failed to copy: quota exceeded"]
    assert stats.files_downloaded == 3
    assert stats.bytes_downloaded == 300
    assert stats.files_skipped == 4


async def test_run_counts_per_file_lines_without_stats(hass, tmp_path):
    lines = [
        {"level": "info", "msg": "Copied (new)", "object": "a.jpg", "size": 10},
        {"level": "info", "msg": "Copied (new)", "object": "b.jpg"},
        {"level": "info", "msg": "Unchanged skipping", "object": "c.jpg"},
    ]
    (tmp_path / "log.txt").write_text("\n".join(json.dumps(line) for line in lines))
    backend = _backend(hass, tmp_path, _script(tmp_path, f"cat {tmp_path / 'log.txt'}"))

    stats = await backend.async_run_backup()
    assert (stats.files_downloaded, stats.bytes_downloaded, stats.files_skipped) == (2, 10, 1)


async def test_failed_run_reports_the_exit_code_and_stderr(hass, tmp_path):
    binary = _script(tmp_path, "echo 'line one' >&2; echo 'directory not found' >&2; exit 3")
    stats = await _backend(hass, tmp_path, binary).async_run_backup()
    assert stats.errors == ["rclone exited with exit code 3", "line one | directory not found"]


async def test_hung_run_is_killed(hass, tmp_path, monkeypatch):
    monkeypatch.setattr(rclone_backend, "RCLONE_TIMEOUT_SECONDS", 0.2)
    backend = _backend(hass, tmp_path, _script(tmp_path, "exec sleep 30"))
    stats = await backend.async_run_backup()
    assert len(stats.errors) == 1
    assert "killed" in stats.errors[0]
    assert backend._proc is None
