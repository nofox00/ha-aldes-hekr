"""Aldes（氦氪云）集成入口。"""

from __future__ import annotations

import logging

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .api import HekrApi
from .const import (
    CONF_CLIENT_TYPE,
    CONF_PID,
    DEFAULT_CLIENT_TYPE,
    DEFAULT_PID,
    DOMAIN,
)
from .coordinator import AldesCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """建立集成的运行时。"""
    session = aiohttp.ClientSession()

    # token 存到 .storage，HA 重启后直接复用，不用重新登录
    token_store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")

    api = HekrApi(
        session,
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        entry.data.get(CONF_PID, DEFAULT_PID),
        entry.data.get(CONF_CLIENT_TYPE, DEFAULT_CLIENT_TYPE),
        store=token_store,
    )
    await api.async_load()
    coordinator = AldesCoordinator(hass, api, entry)
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "coordinator": coordinator,
        "session": session,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """卸载集成。"""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        data = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if data and data.get("session"):
            await data["session"].close()
    return unload_ok


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """选项变更后重载。"""
    await hass.config_entries.async_reload(entry.entry_id)
