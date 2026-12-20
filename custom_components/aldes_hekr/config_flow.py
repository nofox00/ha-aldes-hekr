"""配置流程：弹窗输入账号密码。"""

from __future__ import annotations

import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult

from .api import HekrApi, HekrCannotConnect, HekrError, HekrInvalidAuth
from .const import (
    CONF_CLIENT_TYPE,
    CONF_PID,
    CONF_SCAN_INTERVAL,
    DEFAULT_CLIENT_TYPE,
    DEFAULT_PID,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


class AldesHekrConfigFlow(ConfigFlow, domain=DOMAIN):
    """添加集成时的流程。"""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                await self._async_validate(user_input)
            except HekrInvalidAuth:
                errors["base"] = "invalid_auth"
            except HekrCannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("未知错误")
                errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(user_input[CONF_USERNAME])
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Aldes ({user_input[CONF_USERNAME]})",
                    data=user_input,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME): str,
                    vol.Required(CONF_PASSWORD): str,
                    vol.Optional(CONF_PID, default=DEFAULT_PID): str,
                    vol.Optional(CONF_CLIENT_TYPE, default=DEFAULT_CLIENT_TYPE): vol.In(
                        ["APP", "ANDROID", "IOS"]
                    ),
                }
            ),
            errors=errors,
        )

    async def _async_validate(self, data: dict[str, Any]) -> None:
        """真登录一次，确认账号可用。"""
        session = aiohttp.ClientSession()
        try:
            api = HekrApi(
                session,
                data[CONF_USERNAME],
                data[CONF_PASSWORD],
                data.get(CONF_PID, DEFAULT_PID),
                data.get(CONF_CLIENT_TYPE, DEFAULT_CLIENT_TYPE),
            )
            await api.async_login()
            devices = await api.async_get_devices()
            if not devices:
                raise HekrError("账号下没有设备")
        finally:
            await session.close()

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> "AldesHekrOptionsFlow":
        return AldesHekrOptionsFlow()


class AldesHekrOptionsFlow(OptionsFlow):
    """选项：轮询间隔。"""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current = self.config_entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_SCAN_INTERVAL, default=current): vol.All(
                        int, vol.Range(min=MIN_SCAN_INTERVAL, max=3600)
                    ),
                }
            ),
        )
