"""数据协调器：统一负责轮询氦氪云，并接收 WebSocket 推来的实时上报。"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import HekrApi, HekrCannotConnect, HekrError, HekrInvalidAuth
from .const import (
    CONF_SCAN_INTERVAL,
    CONTROL_REFRESH_DELAY,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .ws import HekrWs

_LOGGER = logging.getLogger(__name__)

# devSend 里这些键是协议字段，不是设备状态
_NON_STATE_KEYS = {"cmdId", "msgId", "customKey"}


class AldesCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """把设备列表和设备快照合成一份数据给实体用。"""

    def __init__(
        self,
        hass: HomeAssistant,
        api: HekrApi,
        entry: ConfigEntry,
        ws: HekrWs | None = None,
    ) -> None:
        interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
        )
        self.api = api
        # 每台设备的 cmdTag → cmdId（由 __init__ 从协议模板填进来）
        self.cmd_ids: dict[str, dict[str, int]] = {}
        self.entry = entry
        self.ws = ws

    # ------------------------------------------------------------------ 轮询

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

    # ------------------------------------------------------------------ 实时上报

    def handle_dev_send(self, dev_tid: str, data: dict[str, Any]) -> None:
        """收到设备的 devSend：把变化的值合并进缓存并立即推给实体。

        devSend 可能只带变化的那几个键，所以是合并而不是替换。
        """
        if not self.data:
            return
        params_all = self.data.get("params") or {}
        current = dict(params_all.get(dev_tid) or {})
        if not current:
            return

        changed = False
        for key, value in data.items():
            if key in _NON_STATE_KEYS:
                continue
            if current.get(key) != value:
                current[key] = value
                changed = True

        if not changed:
            return

        params_all[dev_tid] = current
        self.data["params"] = params_all
        _LOGGER.debug("devSend 更新了 %s: %s", dev_tid, data)
        self.async_set_updated_data(self.data)

    # ------------------------------------------------------------------ 控制

    async def async_poke(self, dev_tid: str) -> None:
        """发一条 queryDev，让设备立刻上报一次（不等 60 秒轮询）。"""
        mapping = self.cmd_ids.get(dev_tid) or {}
        query_id = mapping.get(QUERY_DEV_TAG)
        if query_id is None or self.ws is None:
            return
        dev = (self.data.get("devices") or {}).get(dev_tid) or {}
        ctrl_key = dev.get("ctrlKey")
        if not ctrl_key:
            return
        try:
            await self.ws.async_send(dev_tid, ctrl_key, {"cmdId": query_id})
            _LOGGER.debug("已向 %s 发 queryDev(cmdId=%s)", dev_tid, query_id)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("queryDev 失败: %s", err)

    def async_delayed_refresh(self, delay: float = CONTROL_REFRESH_DELAY) -> None:
        """控制下发后隔一会儿补拉一次快照（devSend 丢了也能自愈）。"""

        async def _refresh() -> None:
            await asyncio.sleep(delay)
            await self.async_request_refresh()

        self.hass.async_create_task(_refresh())
