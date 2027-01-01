"""Aldes（氦氪云）集成入口。"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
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
from .ws import HekrWs, HekrWsError

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
]

SERVICE_SEND_COMMAND = "send_command"
SERVICE_DUMP = "dump"

SERVICE_SEND_COMMAND_SCHEMA = vol.Schema(
    {
        vol.Optional("dev_tid"): cv.string,
        vol.Required("cmd_id"): vol.Coerce(int),
        vol.Optional("data", default={}): dict,
    }
)

SERVICE_DUMP_SCHEMA = vol.Schema({vol.Optional("path"): cv.string})


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """建立集成的运行时。"""
    session = async_get_clientsession(hass)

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

    app_tid = await api.async_get_app_tid()
    ws = HekrWs(session, api, app_tid)

    coordinator = AldesCoordinator(hass, api, entry, ws)
    await coordinator.async_config_entry_first_refresh()

    ws.add_dev_send_handler(coordinator.handle_dev_send)
    await ws.async_start()

    # 每台设备按自己的 productPublicKey 取一次协议模板，拿到 cmdTag → cmdId。
    # 取不到也不影响集成启动，只是不会创建可写实体（除非 const.py 里手填了 CMD_TAG_MAP）。
    await _async_load_cmd_ids(api, coordinator)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "coordinator": coordinator,
        "api": api,
        "ws": ws,
        "store": token_store,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _async_register_services(hass)

    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def _async_load_cmd_ids(api: HekrApi, coordinator: AldesCoordinator) -> None:
    """按 productPublicKey 拉协议模板，填出每台设备的 cmdTag → cmdId。"""
    devices = (coordinator.data or {}).get("devices") or {}
    templates: dict[str, dict[str, int]] = {}
    cmd_ids: dict[str, dict[str, int]] = {}

    for dev_tid, dev in devices.items():
        ppk = dev.get("productPublicKey")
        if not ppk:
            continue
        if ppk not in templates:
            try:
                templates[ppk] = await api.async_get_protocol_template(ppk)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("取协议模板失败（%s）: %s", ppk[:12], err)
                templates[ppk] = {}
        if templates[ppk]:
            cmd_ids[dev_tid] = templates[ppk]

    coordinator.cmd_ids = cmd_ids
    if cmd_ids:
        for dev_tid, mapping in cmd_ids.items():
            _LOGGER.info(
                "%s 的控制命令：%s",
                dev_tid,
                {k: v for k, v in mapping.items() if not k.startswith("#")},
            )
    else:
        _LOGGER.warning(
            "没取到任何协议模板，可写实体不会创建；"
            "可先运行 tools/aldes_cmd_probe.py proto 再手填 const.py 的 CMD_TAG_MAP"
        )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """卸载集成。"""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        data = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if data and data.get("ws"):
            await data["ws"].async_stop()
    return unload_ok


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """选项变更后重载。"""
    await hass.config_entries.async_reload(entry.entry_id)


# ---------------------------------------------------------------------- 服务


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_SEND_COMMAND):
        return

    def _entries() -> list[dict[str, Any]]:
        return list(hass.data.get(DOMAIN, {}).values())

    async def _async_send_command(call: ServiceCall) -> None:
        """原样下发一条 appSend，用于试出 cmdId 或做临时控制。"""
        dev_tid = call.data.get("dev_tid")
        payload: dict[str, Any] = {"cmdId": call.data["cmd_id"]}
        payload.update(call.data.get("data") or {})

        sent = 0
        for item in _entries():
            coordinator: AldesCoordinator = item["coordinator"]
            ws: HekrWs = item["ws"]
            devices = (coordinator.data or {}).get("devices") or {}
            for tid, dev in devices.items():
                if dev_tid and tid != dev_tid:
                    continue
                ctrl_key = dev.get("ctrlKey")
                if not ctrl_key:
                    _LOGGER.warning("设备 %s 没有 ctrlKey，跳过", tid)
                    continue
                try:
                    resp = await ws.async_send(tid, ctrl_key, payload)
                    _LOGGER.warning(
                        "appSend → %s %s ⇒ code=%s %s",
                        tid,
                        payload,
                        resp.get("code"),
                        resp.get("desc"),
                    )
                except HekrWsError as err:
                    _LOGGER.error("下发失败 %s: %s", tid, err)
                sent += 1
            coordinator.async_delayed_refresh()

        if not sent:
            _LOGGER.error("没有任何设备匹配 dev_tid=%s", dev_tid)

    async def _async_dump(call: ServiceCall) -> None:
        """把设备列表和快照原文写到文件，用来找 cmdId / 字段含义。"""
        path = call.data.get("path") or "/config/aldes_hekr_dump.json"
        dump: dict[str, Any] = {}
        for item in _entries():
            coordinator: AldesCoordinator = item["coordinator"]
            dump.update(coordinator.data or {})
        target = Path(path)
        target.write_text(
            json.dumps(dump, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        _LOGGER.warning("已导出原始数据到 %s", path)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_COMMAND,
        _async_send_command,
        schema=SERVICE_SEND_COMMAND_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_DUMP, _async_dump, schema=SERVICE_DUMP_SCHEMA
    )
