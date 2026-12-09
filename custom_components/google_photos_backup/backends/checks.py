"""Checks shared by the config flow (test-before-configure) and setup.

Each raises BackendNotReady with a key that exists in both the
`config.error` and the `exceptions` section of strings.json, so the same
problem reads the same in a form and on a config entry that can't start.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

from homeassistant.core import HomeAssistant

from ..const import (
    CONF_RCLONE_BINARY,
    CONF_RCLONE_CONFIG_PATH,
    CONF_RCLONE_REMOTE_NAME,
    CONF_TAKEOUT_WATCH_DIR,
    CONF_TARGET_DIR,
)
from .base import BackendNotReady
from .fsutil import ensure_target_dir

_LOGGER = logging.getLogger(__name__)

# `rclone lsd <remote>:` in the config flow. Long enough for a token
# refresh against Google, short enough that the dialog doesn't hang.
RCLONE_PROBE_TIMEOUT_SECONDS = 60


async def async_check_target_dir(hass: HomeAssistant, target_dir: str) -> None:
    """The target directory exists and Home Assistant can write to it."""
    try:
        await hass.async_add_executor_job(ensure_target_dir, target_dir)
    except ValueError as err:
        _LOGGER.debug("Target directory check failed: %s", err)
        raise BackendNotReady(
            "target_dir_unavailable", CONF_TARGET_DIR, path=target_dir
        ) from err


async def async_check_watch_dir(hass: HomeAssistant, watch_dir: str) -> None:
    """The Takeout watch directory exists."""
    if not await hass.async_add_executor_job(Path(watch_dir).is_dir):
        raise BackendNotReady("watch_dir_not_found", CONF_TAKEOUT_WATCH_DIR, path=watch_dir)


async def async_check_rclone(
    hass: HomeAssistant, binary: str, config_path: str | None, remote: str | None
) -> None:
    """rclone is installed, its config file (if one is set) exists and a
    remote name is configured. Cheap and offline - setup runs this."""
    if not await hass.async_add_executor_job(shutil.which, binary):
        raise BackendNotReady("rclone_not_found", CONF_RCLONE_BINARY, binary=binary)
    if config_path and not await hass.async_add_executor_job(Path(config_path).is_file):
        raise BackendNotReady(
            "rclone_config_not_found", CONF_RCLONE_CONFIG_PATH, path=config_path
        )
    if not remote:
        raise BackendNotReady("rclone_remote_missing", CONF_RCLONE_REMOTE_NAME)


async def async_probe_rclone_remote(binary: str, config_path: str | None, remote: str) -> None:
    """List the remote's top level once: proves the remote exists in the
    config and that its own Google sign-in still works. Only the config
    flow runs this - at setup a slow or offline Google would hold up
    Home Assistant's start for nothing, since each run reports its own
    rclone errors anyway."""
    args = [binary]
    if config_path:
        args += ["--config", config_path]
    args += ["lsd", f"{remote}:"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as err:
        raise BackendNotReady("rclone_not_found", CONF_RCLONE_BINARY, binary=binary) from err
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), RCLONE_PROBE_TIMEOUT_SECONDS)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        _LOGGER.warning(
            "rclone lsd %s: gave no answer within %ss", remote, RCLONE_PROBE_TIMEOUT_SECONDS
        )
        raise BackendNotReady("rclone_remote_failed", CONF_RCLONE_REMOTE_NAME) from None
    if proc.returncode != 0:
        _LOGGER.warning(
            "rclone lsd %s: failed with exit code %s: %s",
            remote,
            proc.returncode,
            stderr.decode(errors="replace").strip()[-500:],
        )
        raise BackendNotReady("rclone_remote_failed", CONF_RCLONE_REMOTE_NAME)
