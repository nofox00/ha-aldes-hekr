"""每台 Monet 按已知字段生成传感器。"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, FIELD_MAP
from .coordinator import AldesCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities,
) -> None:
    """为每台设备 × 每个字段建实体。"""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: AldesCoordinator = data["coordinator"]

    devices = (coordinator.data or {}).get("devices", {})
    params = (coordinator.data or {}).get("params", {})

    entities: list[AldesSensor] = []
    for dev_tid, dev in devices.items():
        available = params.get(dev_tid, {})
        for key, meta in FIELD_MAP.items():
            # 该机型没有这个参数就不建实体，避免一堆 unknown
            if key not in available:
                continue
            entities.append(AldesSensor(coordinator, entry, dev_tid, dev, key, meta))

    _LOGGER.debug("为 %s 台设备创建了 %s 个传感器", len(devices), len(entities))
    async_add_entities(entities)


class AldesSensor(CoordinatorEntity[AldesCoordinator], SensorEntity):
    """Aldes Monet 的一个测量值。"""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: AldesCoordinator,
        entry: ConfigEntry,
        dev_tid: str,
        dev: dict[str, Any],
        key: str,
        meta: dict[str, Any],
    ) -> None:
        super().__init__(coordinator)
        self._dev_tid = dev_tid
        self._key = key
        self._offset = meta.get("offset") or 0

        name = dev.get("deviceName") or dev_tid
        self._attr_name = meta["name"]
        self._attr_unique_id = f"{dev_tid}_{key}"
        self._attr_device_class = meta.get("device_class")
        self._attr_state_class = meta.get("state_class")
        self._attr_native_unit_of_measurement = meta.get("unit")
        if meta.get("icon"):
            self._attr_icon = meta["icon"]
        self._attr_entity_registry_enabled_default = meta.get("enabled", True)

        product = dev.get("productName")
        if isinstance(product, dict):
            product = product.get("zh_CN") or product.get("en_US")

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, dev_tid)},
            name=name,
            manufacturer="Aldes",
            model=dev.get("model") or product or "Monet",
        )

    @property
    def _device_params(self) -> dict[str, Any]:
        if not self.coordinator.data:
            return {}
        return (self.coordinator.data.get("params") or {}).get(self._dev_tid) or {}

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        return self._key in self._device_params

    @property
    def native_value(self) -> float | int | None:
        raw = self._device_params.get(self._key)
        if raw is None:
            return None
        if isinstance(raw, (int, float)) and self._offset:
            return round(raw - self._offset, 1)
        return raw

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """把原始值也放出来，方便核对。"""
        raw = self._device_params.get(self._key)
        if not self._offset:
            return {}
        return {"raw_value": raw, "offset": self._offset}
