"""氦氪云 APP 通道（WebSocket）：appLogin / appSend / devSend。

REST 那三个接口只能读快照，写操作只有这一条路：

    WS 连接 → appLogin（appTid + token） → appSend（devTid + ctrlKey + data）

帧格式与氦氪 4.x 云端 API 一致，都是换行分隔的 JSON：

    {"msgId":291,"action":"appSend","params":{
        "devTid":"...","ctrlKey":"...","appTid":"...","data":{"cmdId":2,"sw":1}}}
    {"msgId":291,"action":"appSendResp","code":200,"desc":"success",...}

code == 200 只表示「云端已把指令送到设备」，设备是否真执行要看随后的 devSend。
所以本模块把 devSend 也一并分发出去，让实体拿到真实结果。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any, Callable

import aiohttp

from .api import HekrApi

_LOGGER = logging.getLogger(__name__)

# 数据中心解析：info.hekr.me:91 走裸 TCP，问一句 getAppDomain 就知道该连哪个域
INFO_HOST = "info.hekr.me"
INFO_PORT = 91
WS_PORT = 186

# 解析失败时的兜底地址（亚太区）
FALLBACK_URLS = (
    "wss://asia-app.hekr.me:186",
    "wss://app.hekr.me:186",
)

SEND_TIMEOUT = 12
BACKOFF_MIN = 5
BACKOFF_MAX = 300

DevSendHandler = Callable[[str, dict[str, Any]], None]


class HekrWsError(Exception):
    """通道异常（未连接、登录失败、超时）。"""


class HekrWs:
    """维持一条到氦氪云 APP 网关的长连接。"""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        api: HekrApi,
        app_tid: str,
    ) -> None:
        self._session = session
        self._api = api
        self._app_tid = app_tid

        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._task: asyncio.Task | None = None
        self._msg_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._handlers: list[DevSendHandler] = []
        self._ready = asyncio.Event()
        self._url: str | None = None
        self._closing = False

    # ------------------------------------------------------------------ 生命周期

    @property
    def connected(self) -> bool:
        return self._ready.is_set()

    def add_dev_send_handler(self, handler: DevSendHandler) -> None:
        """设备上报（devSend）时回调，参数是 (devTid, data)。"""
        self._handlers.append(handler)

    async def async_start(self) -> None:
        if self._task and not self._task.done():
            return
        self._closing = False
        self._task = asyncio.create_task(self._async_runner())

    async def async_stop(self) -> None:
        self._closing = True
        self._ready.clear()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._ws and not self._ws.closed:
            with contextlib.suppress(Exception):
                await self._ws.close()
        self._ws = None

    # ------------------------------------------------------------------ 发送

    async def async_send(
        self,
        dev_tid: str,
        ctrl_key: str,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        """下发一条 appSend，返回 appSendResp 原文。"""
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=20)
        except asyncio.TimeoutError as err:
            raise HekrWsError("APP 通道未就绪") from err

        ws = self._ws
        if ws is None or ws.closed:
            raise HekrWsError("APP 通道已断开")

        msg_id = self._next_msg_id()
        frame = {
            "msgId": msg_id,
            "action": "appSend",
            "params": {
                "devTid": dev_tid,
                "ctrlKey": ctrl_key,
                "appTid": self._app_tid,
                "data": data,
            },
        }
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut

        _LOGGER.debug("→ appSend %s %s", dev_tid, json.dumps(data, ensure_ascii=False))
        await ws.send_str(json.dumps(frame, ensure_ascii=False))

        try:
            return await asyncio.wait_for(fut, timeout=SEND_TIMEOUT)
        except asyncio.TimeoutError as err:
            self._pending.pop(msg_id, None)
            raise HekrWsError("appSend 未收到应答") from err

    # ------------------------------------------------------------------ 内部

    def _next_msg_id(self) -> int:
        self._msg_id = (self._msg_id + 1) % 65536
        if self._msg_id == 0:
            self._msg_id = 1
        return self._msg_id

    async def _async_resolve_url(self) -> str:
        """问 info.hekr.me:91 要 area/domain，拼出 wss://<area>-app.<domain>:186。"""
        writer = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(INFO_HOST, INFO_PORT), timeout=8
            )
            writer.write(b'{"action":"getAppDomain"}\n')
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=8)
            info = json.loads(line.decode(errors="ignore") or "{}")
            dc_info = info.get("dcInfo") or {}
            area = dc_info.get("area") or "asia"
            domain = dc_info.get("domain") or "hekr.me"
            url = f"wss://{area}-app.{domain}:{WS_PORT}"
            _LOGGER.debug(
                "数据中心 %s/%s → APP 通道 %s", dc_info.get("dc"), area, url
            )
            return url
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("解析数据中心失败，用兜底地址: %s", err)
            return FALLBACK_URLS[0]
        finally:
            if writer is not None:
                with contextlib.suppress(Exception):
                    writer.close()

    async def _async_runner(self) -> None:
        backoff = BACKOFF_MIN
        rotate = 0
        while not self._closing:
            urls = list(FALLBACK_URLS)
            if self._url:
                urls.insert(0, self._url)
            url = urls[rotate % len(urls)]
            rotate += 1
            try:
                await self._async_connect_once(url)
                backoff = BACKOFF_MIN
            except asyncio.CancelledError:
                raise
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.debug("APP 通道 %s 连接失败: %s", url, err)
                self._url = None
            finally:
                self._ready.clear()
                for fut in list(self._pending.values()):
                    if not fut.done():
                        fut.set_exception(HekrWsError("通道断开"))
                self._pending.clear()
                if self._ws and not self._ws.closed:
                    with contextlib.suppress(Exception):
                        await self._ws.close()
                self._ws = None

            if self._closing:
                break
            _LOGGER.info("氦氪 APP 通道 %s 秒后重连", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)

    async def _async_connect_once(self, url: str) -> None:
        token = await self._api.async_get_token()
        timeout = aiohttp.ClientTimeout(total=20)
        async with self._session.ws_connect(
            url, heartbeat=30, timeout=timeout, max_msg_size=0
        ) as ws:
            self._ws = ws

            # 先同步等 appLogin 的应答，再进入消息循环
            login_id = self._next_msg_id()
            await ws.send_str(
                json.dumps(
                    {
                        "msgId": login_id,
                        "action": "appLogin",
                        "params": {"appTid": self._app_tid, "token": token},
                    }
                )
            )
            raw = await asyncio.wait_for(ws.receive(), timeout=15)
            if raw.type is not aiohttp.WSMsgType.TEXT:
                raise HekrWsError(f"appLogin 无文本应答: {raw.type}")
            resp = json.loads(raw.data)
            if resp.get("code") != 200:
                raise HekrWsError(f"appLogin 失败: {resp}")

            self._url = url
            self._ready.set()
            _LOGGER.info("氦氪 APP 通道已登录（appTid=%s）", self._app_tid)

            async for msg in ws:
                if msg.type is aiohttp.WSMsgType.TEXT:
                    self._async_dispatch(msg.data)
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.ERROR,
                ):
                    break

    def _async_dispatch(self, text: str) -> None:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                frame = json.loads(line)
            except ValueError:
                _LOGGER.debug("无法解析的帧: %s", line[:200])
                continue

            action = frame.get("action") or ""
            if action.endswith("Resp"):
                fut = self._pending.pop(frame.get("msgId"), None)
                if fut and not fut.done():
                    fut.set_result(frame)
                continue

            if action == "devSend":
                params = frame.get("params") or {}
                dev_tid = params.get("devTid")
                data = params.get("data") or {}
                if dev_tid and isinstance(data, dict):
                    _LOGGER.debug(
                        "← devSend %s %s", dev_tid, json.dumps(data, ensure_ascii=False)
                    )
                    for handler in self._handlers:
                        try:
                            handler(dev_tid, data)
                        except Exception:  # pylint: disable=broad-except
                            _LOGGER.exception("处理 devSend 失败")
                continue

            _LOGGER.debug("← %s", json.dumps(frame, ensure_ascii=False)[:200])
