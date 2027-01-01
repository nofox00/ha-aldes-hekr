"""数据协调器：统一负责轮询氦氪云。"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import HekrApi, HekrCannotConnect, HekrError, HekrInvalidAuth
from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class AldesCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """把设备列表和设备快照合成一份数据给实体用。"""

    def __init__(self, hass: HomeAssistant, api: HekrApi, entry: ConfigEntry) -> None:
        interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
        )
        self.api = api
        self.entry = entry

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            devices = await self.api.async_get_devices()
            snapshots = await self.api.async_get_snapshots()
        except HekrInvalidAuth as err:
            raise UpdateFailed(f"认证失败（检查账号/密码/pid）: {err}") from err
        except HekrCannotConnect as err:
            raise UpdateFailed(f"连不上氦氪云: {err}") from err
        except HekrError as err:
            raise UpdateFailed(f"氦氪云返回异常: {err}") from err

        dev_by_tid: dict[str, dict[str, Any]] = {}
        for dev in devices:
            tid = dev.get("devTid")
            if tid:
                dev_by_tid[tid] = dev

        params_by_tid: dict[str, dict[str, Any]] = {}
        for snap in snapshots:
            tid = snap.get("devTid")
            if not tid:
                continue
            raw = snap.get("snapshot") or {}
            flat: dict[str, Any] = {}
            for key, value in raw.items():
                if isinstance(value, dict):
                    flat[key] = value.get("currentValue")
                else:
                    flat[key] = value
            params_by_tid[tid] = flat

        return {"devices": dev_by_tid, "params": params_by_tid}
