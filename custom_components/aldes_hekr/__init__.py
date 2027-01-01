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
    classify_app_send_resp,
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
        vol.Optional("raw"): cv.string,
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
    # 取不到也不影响集成启动：实体先用 const.py 的兜底表，模板会在后续轮询里自动重试。
    await _async_load_cmd_ids(coordinator)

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


async def _async_load_cmd_ids(coordinator: AldesCoordinator) -> None:
    """按 productPublicKey 拉协议模板，填出每台设备的 cmdTag → cmdId。"""
    await coordinator.async_ensure_protocols()

    cmd_ids = coordinator.cmd_ids
    if cmd_ids:
        for dev_tid, mapping in cmd_ids.items():
            _LOGGER.info(
                "%s 的控制命令：%s",
                dev_tid,
                {k: v for k, v in mapping.items() if not k.startswith("#")},
            )
    else:
        _LOGGER.warning(
            "没取到任何协议模板，可写实体先用 const.py 的兜底表；"
            "可先运行 tools/aldes_cmd_probe.py proto 核对 CMD_TAG_MAP"
        )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """卸载集成。"""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        data = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if data:
            coordinator: AldesCoordinator | None = data.get("coordinator")
            if coordinator is not None:
                await coordinator.async_shutdown()
            if data.get("ws"):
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
        cmd_id = call.data["cmd_id"]
        extra = call.data.get("data") or {}
        fixed_raw = call.data.get("raw")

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

                protocol = coordinator.protocol_for(tid)

                def _build(msg_id: int, *, _tid=tid, _protocol=protocol) -> dict[str, Any]:
                    # raw 帧的 seq 必须等于这帧 appSend 的 msgId
                    raw = fixed_raw
                    if raw is None and _protocol is not None:
                        raw = _protocol.build_raw(cmd_id, extra, msg_id & 0xFF)
                    payload: dict[str, Any] = {"cmdId": cmd_id}
                    payload.update(extra)
                    if raw:
                        payload["raw"] = raw
                    elif _protocol is None:
                        _LOGGER.warning("设备 %s 编不出 raw 帧，只有 JSON，MCU 多半不会执行", _tid)
                    _LOGGER.debug("准备下发 %s msgId=%s %s", _tid, msg_id, payload)
                    return payload

                try:
                    resp = await ws.async_send(tid, ctrl_key, build=_build)
                    outcome = classify_app_send_resp(resp.get("code"), resp.get("desc"))
                    _LOGGER.warning(
                        "appSend → %s ⇒ code=%s desc=%s（%s）",
                        tid,
                        resp.get("code"),
                        resp.get("desc"),
                        outcome,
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
