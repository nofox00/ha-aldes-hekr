"""电源开关（对应设备的 sw 参数）。"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONTROL_MAP, DOMAIN, resolve_cmd_id
from .coordinator import AldesCoordinator
from .entity import AldesControlEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: AldesCoordinator = data["coordinator"]

    devices = (coordinator.data or {}).get("devices", {})
    params = (coordinator.data or {}).get("params", {})

    entities: list[AldesSwitch] = []
    for dev_tid, dev in devices.items():
        available = params.get(dev_tid, {})
        mapping = (coordinator.cmd_ids or {}).get(dev_tid) or {}
        for key, meta in CONTROL_MAP.items():
            if meta.get("platform") != "switch" or key not in available:
                continue
            cmd_id = resolve_cmd_id(meta, mapping)
            if cmd_id is None:
                _LOGGER.debug("%s/%s 未配置 cmdId，暂不建开关实体", dev_tid, key)
                continue
            entities.append(AldesSwitch(coordinator, dev_tid, dev, key, meta, cmd_id))

    async_add_entities(entities)


class AldesSwitch(AldesControlEntity, SwitchEntity):
    """把 sw=1/0 包成一个开关。"""

    @property
    def is_on(self) -> bool | None:
        raw = self._params.get(self._key)
        if raw is None:
            return None
        return raw == self._meta.get("on_value", 1)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.async_set_param(self._meta.get("on_value", 1))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_set_param(self._meta.get("off_value", 0))
