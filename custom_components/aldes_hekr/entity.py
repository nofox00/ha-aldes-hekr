"""可写实体共用的底座：设备信息、参数取值、下发指令。"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import AldesCoordinator
from .ws import HekrWsError

_LOGGER = logging.getLogger(__name__)


def build_device_info(dev_tid: str, dev: dict[str, Any]) -> DeviceInfo:
    """所有平台共用同一套设备信息，避免一个设备被识别成多台。"""
    name = dev.get("deviceName") or dev_tid
    product = dev.get("productName")
    if isinstance(product, dict):
        product = product.get("zh_CN") or product.get("en_US")

    return DeviceInfo(
        identifiers={(DOMAIN, dev_tid)},
        name=name,
        manufacturer="Aldes",
        model=dev.get("model") or product or "Monet",
    )


class AldesControlEntity(CoordinatorEntity[AldesCoordinator]):
    """能向设备下发指令的实体。

    下发的失败一律吞掉并记日志：云端网关不稳时不应该让整个实体变成不可用，
    状态是否真的变了，由随后的 devSend / 轮询判定。
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: AldesCoordinator,
        dev_tid: str,
        dev: dict[str, Any],
        key: str,
        meta: dict[str, Any],
        cmd_id: int,
    ) -> None:
        super().__init__(coordinator)
        self._dev_tid = dev_tid
        self._key = key
        self._meta = meta
        self._cmd_id = cmd_id

        self._attr_name = meta.get("name") or key
        self._attr_unique_id = f"{dev_tid}_{key}_control"
        if meta.get("icon"):
            self._attr_icon = meta["icon"]
        self._attr_device_info = build_device_info(dev_tid, dev)

    # ------------------------------------------------------------------ 数据

    @property
    def _params(self) -> dict[str, Any]:
        if not self.coordinator.data:
            return {}
        return (self.coordinator.data.get("params") or {}).get(self._dev_tid) or {}

    @property
    def _ctrl_key(self) -> str | None:
        if not self.coordinator.data:
            return None
        dev = (self.coordinator.data.get("devices") or {}).get(self._dev_tid) or {}
        return dev.get("ctrlKey")

    @property
    def available(self) -> bool:
        return super().available and self._key in self._params

    # ------------------------------------------------------------------ 下发

    async def async_set_param(self, value: Any) -> None:
        """发一条 appSend：{"cmdId": N, <param>: value}。"""
        ws = self.coordinator.ws
        ctrl_key = self._ctrl_key
        if ws is None or not ctrl_key:
            _LOGGER.error("%s 缺少 ctrlKey 或未建立通道，无法下发", self._dev_tid)
            return

        payload = {"cmdId": self._cmd_id, self._key: value}
        try:
            resp = await ws.async_send(self._dev_tid, ctrl_key, payload)
        except HekrWsError as err:
            _LOGGER.error("下发 %s 失败: %s", payload, err)
            return

        if resp.get("code") != 200:
            _LOGGER.error("云端拒绝 %s: %s", payload, resp)
            return

        _LOGGER.debug("已下发 %s，等待设备上报确认", payload)
        # queryDev 让设备立刻推一次 reportDev，通常一两秒就回来
        await self.coordinator.async_poke(self._dev_tid)
        self.coordinator.async_delayed_refresh()
