"""HEKR 云（AldesConnect CN 后端）异步客户端。

token 策略（按优先级）：
1. 用本地缓存的 access_token（内存 + HA 的 .storage，重启后仍在）
2. 快过期或已过期 → 调 /token/refresh 用 refresh_token 换新（30 天有效）
3. refresh 也失效 → 才用账号密码重新登录（会存下新的 refresh_token）

也就是说：正常情况下一个月才真正登录一次，最大限度避免多端并发 token。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

import aiohttp

from .const import BASE_CONSOLE, BASE_UAA, BASE_USER, PROTOCOL_TEMPLATE_PATH

_LOGGER = logging.getLogger(__name__)

TIMEOUT = 20
# 提前这么多秒就主动续期，避免请求刚好卡在过期点上
EXPIRY_MARGIN = 300


class HekrError(Exception):
    """Base error."""


class HekrInvalidAuth(HekrError):
    """账号或密码不正确（也可能是 pid 不对）。"""


class HekrCannotConnect(HekrError):
    """网络不通或服务异常。"""


class HekrApi:
    """登录 / 刷新 / 设备列表 / 设备快照。"""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        pid: str,
        client_type: str,
        store: Any = None,
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._pid = pid
        self._client_type = client_type
        self._store = store

        self._token: str | None = None
        self._refresh_token: str | None = None
        self._app_tid: str | None = None
        self._expires_at: float = 0.0
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ 缓存

    async def async_load(self) -> None:
        """从 HA 的 .storage 里恢复上次的 token。"""
        if not self._store:
            return
        try:
            data = await self._store.async_load()
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("读取 token 缓存失败: %s", err)
            return
        if not data:
            return
        self._token = data.get("access_token")
        self._refresh_token = data.get("refresh_token")
        self._expires_at = data.get("expires_at") or 0.0
        self._app_tid = data.get("app_tid")
        if self._token:
            _LOGGER.debug(
                "恢复缓存 token，距过期还有 %d 秒",
                int(self._expires_at - time.time()),
            )

    async def _async_save(self) -> None:
        if not self._store:
            return
        try:
            await self._store.async_save(
                {
                    "access_token": self._token,
                    "refresh_token": self._refresh_token,
                    "expires_at": self._expires_at,
                    "app_tid": self._app_tid,
                }
            )
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("写入 token 缓存失败: %s", err)

    # ------------------------------------------------------------------ 认证

    async def async_login(self) -> str:
        """账号密码换 token（最后手段）。"""
        payload = {
            "username": self._username,
            "password": self._password,
            "pid": self._pid,
            "clientType": self._client_type,
        }
        data = await self._request(
            "POST", f"{BASE_UAA}/login", json=payload, auth=False
        )
        token = data.get("access_token") if isinstance(data, dict) else None
        if not token:
            raise HekrInvalidAuth("登录响应里没有 access_token")

        self._token = token
        self._refresh_token = data.get("refresh_token") or self._refresh_token
        expires_in = data.get("expires_in") or 86400
        self._expires_at = time.time() + float(expires_in)
        await self._async_save()
        _LOGGER.debug("登录成功，有效期 %s 秒", expires_in)
        return token

    async def async_refresh(self) -> bool:
        """用 refresh_token 续期（不动用账号密码）。返回是否成功。"""
        if not self._refresh_token:
            return False
        try:
            data = await self._request(
                "POST",
                f"{BASE_UAA}/token/refresh",
                json={"refresh_token": self._refresh_token},
                auth=False,
            )
        except (HekrInvalidAuth, HekrError) as err:
            _LOGGER.debug("refresh_token 续期失败，将退回重新登录: %s", err)
            return False

        token = data.get("access_token") if isinstance(data, dict) else None
        if not token:
            _LOGGER.debug("刷新响应里没有 access_token: %s", data)
            return False

        self._token = token
        self._refresh_token = data.get("refresh_token") or self._refresh_token
        expires_in = data.get("expires_in") or 86400
        self._expires_at = time.time() + float(expires_in)
        await self._async_save()
        _LOGGER.debug("token 已续期，新有效期 %s 秒", expires_in)
        return True

    @property
    def _is_expiring(self) -> bool:
        return time.time() >= (self._expires_at - EXPIRY_MARGIN)

    async def _async_ensure_token(self) -> str:
        """确保手上有一个能用的 access_token。"""
        async with self._lock:
            # 1) 还有效，直接用
            if self._token and not self._is_expiring:
                return self._token

            # 2) 有 token 但快过期 / 没有 token → 先试 refresh
            if await self.async_refresh() and self._token:
                return self._token

            # 3) 最后才登录
            await self.async_login()
            return self._token  # type: ignore[return-value]

    async def async_get_token(self) -> str:
        """公开版：给 WebSocket 通道取 token 用。"""
        return await self._async_ensure_token()

    async def async_get_app_tid(self) -> str:
        """APP 唯一标识。首次生成后固定下来，重启也不变。

        同一个 appTid 才能稳定收到设备上报（devSend）；
        每次换新 id 会被云端当成新客户端，历史通道残留连接。
        """
        if self._app_tid:
            return self._app_tid

        if self._store:
            try:
                data = await self._store.async_load() or {}
            except Exception:  # pylint: disable=broad-except
                data = {}
            app_tid = data.get("app_tid")
            if not app_tid:
                app_tid = uuid.uuid4().hex
                data["app_tid"] = app_tid
                try:
                    await self._store.async_save(data)
                except Exception as err:  # pylint: disable=broad-except
                    _LOGGER.debug("写入 appTid 失败: %s", err)
            self._app_tid = app_tid
        else:
            self._app_tid = uuid.uuid4().hex

        return self._app_tid

    # ------------------------------------------------------------------ 数据

    async def async_get_devices(self) -> list[dict[str, Any]]:
        data = await self._get(f"{BASE_USER}/device?page=0&size=20")
        if not isinstance(data, list):
            raise HekrError(f"设备列表格式异常: {type(data)}")
        return data

    async def async_get_snapshots(self) -> list[dict[str, Any]]:
        data = await self._get(f"{BASE_USER}/devSnapshot?page=0&size=20")
        if not isinstance(data, list):
            raise HekrError(f"快照格式异常: {type(data)}")
        return data

    async def async_get_protocol_template(self, product_public_key: str) -> dict[str, int]:
        """取产品协议模板，返回 {cmdTag: cmdId}。

        接口：GET {BASE_CONSOLE}/external/device/protocolTemplate
              Authorization: Bearer <token>
              X-Hekr-ProdPubKey: <productPublicKey>
        这是 cmdTag → cmdId 的唯一权威来源，取不到时上层退回手填的 CMD_TAG_MAP。
        """
        if not product_public_key:
            return {}
        data = await self._request(
            "GET",
            f"{BASE_CONSOLE}{PROTOCOL_TEMPLATE_PATH}",
            extra_headers={"X-Hekr-ProdPubKey": str(product_public_key)},
        )
        protocol = data.get("protocol") if isinstance(data, dict) else None
        if not isinstance(protocol, dict):
            _LOGGER.warning("协议模板结构异常: %s", str(data)[:200])
            return {}

        mapping: dict[str, int] = {}
        for key, cmd in protocol.items():
            if not isinstance(cmd, dict):
                continue
            tag = cmd.get("cmdTag")
            try:
                cmd_id = int(cmd.get("cmdId", key))
            except (TypeError, ValueError):
                continue
            if tag:
                mapping[str(tag)] = cmd_id
            # frameType 1 是设备上报，其余是下行；上报命令一并收着，便于区分
            mapping.setdefault(f"#{cmd_id}", cmd_id)

        _LOGGER.debug("%s 的协议模板：%s", product_public_key[:12], mapping)
        return mapping

    # ------------------------------------------------------------------ 内部

    async def _get(self, url: str) -> Any:
        return await self._request("GET", url)

    async def _request(
        self,
        method: str,
        url: str,
        json: dict | None = None,
        auth: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        """发请求；401 时先续期，续期不成才重登，然后重试一次。"""
        for attempt in (1, 2):
            headers = {"Accept": "application/json", "User-Agent": "okhttp/4.9.0"}
            if extra_headers:
                headers.update(extra_headers)
            if auth:
                headers["Authorization"] = f"Bearer {await self._async_ensure_token()}"
            try:
                async with self._session.request(
                    method, url, json=json, headers=headers, timeout=TIMEOUT
                ) as resp:
                    if resp.status == 401:
                        if attempt == 1 and auth:
                            _LOGGER.debug("收到 401，清理本地 token 后重试")
                            self._token = None
                            self._expires_at = 0.0
                            continue
                        text = await resp.text()
                        raise HekrInvalidAuth(f"HTTP 401: {text[:200]}")
                    if resp.status >= 500:
                        text = await resp.text()
                        raise HekrCannotConnect(f"HTTP {resp.status}: {text[:200]}")
                    if resp.status >= 400:
                        text = await resp.text()
                        raise HekrError(f"HTTP {resp.status}: {text[:200]}")
                    return await resp.json(content_type=None)
            except asyncio.TimeoutError as err:
                raise HekrCannotConnect("请求超时") from err
            except aiohttp.ClientError as err:
                raise HekrCannotConnect(str(err)) from err
        raise HekrCannotConnect("重试后仍未成功")
