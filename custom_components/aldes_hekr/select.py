"""档位选择（风速档位、运行模式）。"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.select import SelectEntity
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

    entities: list[AldesSelect] = []
    for dev_tid, dev in devices.items():
        available = params.get(dev_tid, {})
        mapping = (coordinator.cmd_ids or {}).get(dev_tid) or {}
        for key, meta in CONTROL_MAP.items():
            if meta.get("platform") != "select" or key not in available:
                continue
            options = meta.get("options") or {}
            if not options:
                _LOGGER.debug("%s/%s 还没有取值表，跳过", dev_tid, key)
                continue
            cmd_id = resolve_cmd_id(meta, mapping)
            if cmd_id is None:
                _LOGGER.debug("%s/%s 未配置 cmdId，暂不建档位实体", dev_tid, key)
                continue
            entities.append(
                AldesSelect(coordinator, dev_tid, dev, key, meta, cmd_id, options)
            )

    async_add_entities(entities)


class AldesSelect(AldesControlEntity, SelectEntity):
    """上报值是数字，显示名是中文，中间靠 options 映射。"""

    def __init__(
        self,
        coordinator: AldesCoordinator,
        dev_tid: str,
        dev: dict[str, Any],
        key: str,
        meta: dict[str, Any],
        cmd_id: int,
        options: dict[Any, str],
    ) -> None:
        super().__init__(coordinator, dev_tid, dev, key, meta, cmd_id)
        self._value_to_label = {int(k): v for k, v in options.items()}
        self._label_to_value = {v: k for k, v in self._value_to_label.items()}
        self._attr_options = list(self._label_to_value)

    @property
    def current_option(self) -> str | None:
        raw = self._params.get(self._key)
        if raw is None:
            return None
        try:
            return self._value_to_label.get(int(raw))
        except (TypeError, ValueError):
            return None

    async def async_select_option(self, option: str) -> None:
        value = self._label_to_value.get(option)
        if value is None:
            _LOGGER.error("未知档位 %s", option)
            return
        await self.async_set_param(value)
