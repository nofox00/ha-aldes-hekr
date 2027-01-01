"""氦氪云 APP 通道（WebSocket）：appLogin / appSend / devSend。

REST 那三个接口只能读快照，写操作只有这一条路：

    WS 连接 → appLogin（appTid + token） → appSend（devTid + ctrlKey + data）

帧格式与氦氪 4.x 云端 API 一致，都是换行分隔的 JSON：

    {"msgId":291,"action":"appSend","params":{
        "devTid":"...","ctrlKey":"...","appTid":"...","data":{"raw":"480702..."}}}
    {"msgId":291,"action":"appSendResp","code":200,"desc":"success",...}

两点必须知道：

1. code == 200 只表示云端收到了设备的串口应答帧，不代表设备一定执行了；
   反过来 code == 2000105（uart timeout）也不代表没执行——实测设备照样动作。
   所以 devSend 与快照才是状态的真相，本模块只负责把 devSend 分发出去。
2. 透传模式下云端靠「帧序号 == msgId % 256」把 MCU 的串口应答对上下发帧，
   组装载荷必须等 msgId 分配完再做（build(msg_id)）。

官方文档：https://docs.hekr.me/v4/硬件开发/通信协议/设备云端通信协议/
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
LOGIN_TIMEOUT = 15
CONNECT_TIMEOUT = 20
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
        self._candidates: list[str] = []
        self._url: str | None = None
        self._closing = False
        self._session_established = False

    # ------------------------------------------------------------------ 生命周期

    @property
    def connected(self) -> bool:
        return self._ready.is_set()

    @property
    def url(self) -> str | None:
        return self._url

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
        self._fail_pending(HekrWsError("通道已关闭"))

    # ------------------------------------------------------------------ 发送

    async def async_send(
        self,
        dev_tid: str,
        ctrl_key: str,
        data: dict[str, Any] | None = None,
        *,
        build: Callable[[int], dict[str, Any]] | None = None,
        timeout: float = SEND_TIMEOUT,
    ) -> dict[str, Any]:
        """下发一条 appSend，返回 appSendResp 原文。

        raw 帧里第 4 个字节（seq）必须等于这一帧 appSend 的 msgId：
        SDK 里就是 `s[3] = decToHex(msgId % 256)`。云端按它匹配 MCU 的串口应答，
        不一致直接回 `code=1400014 desc=Frame parse error`。
        所以载荷要等 msgId 分配之后再组，用 build(msg_id) 传进来。
        """
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=CONNECT_TIMEOUT)
        except asyncio.TimeoutError as err:
            raise HekrWsError("APP 通道未就绪（还没登录成功）") from err

        ws = self._ws
        if ws is None or ws.closed:
            raise HekrWsError("APP 通道已断开")

        msg_id = self._next_msg_id()
        payload = build(msg_id) if build is not None else (data or {})
        frame = {
            "msgId": msg_id,
            "action": "appSend",
            "params": {
                "devTid": dev_tid,
                "ctrlKey": ctrl_key,
                "appTid": self._app_tid,
                "data": payload,
            },
        }
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut

        _LOGGER.debug("→ appSend %s %s", dev_tid, json.dumps(payload, ensure_ascii=False))
        try:
            await ws.send_str(json.dumps(frame, ensure_ascii=False))
        except Exception as err:  # aiohttp 的 ConnectionResetError 等
            self._pending.pop(msg_id, None)
            raise HekrWsError(f"APP 通道发送失败: {err}") from err

        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as err:
            raise HekrWsError("appSend 未收到云端应答（超时）") from err
        finally:
            self._pending.pop(msg_id, None)

    # ------------------------------------------------------------------ 内部

    def _next_msg_id(self) -> int:
        self._msg_id = (self._msg_id + 1) % 65536
        if self._msg_id == 0:
            self._msg_id = 1
        return self._msg_id

    def _fail_pending(self, err: Exception) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(err)
                # 标记异常已读取，避免调用方已经放弃等待时刷 "exception was never retrieved"
                fut.exception()
        self._pending.clear()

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
            _LOGGER.debug("数据中心 %s/%s → APP 通道 %s", dc_info.get("dc"), area, url)
            return url
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("解析数据中心失败，用兜底地址: %s", err)
            return FALLBACK_URLS[0]
        finally:
            if writer is not None:
                with contextlib.suppress(Exception):
                    writer.close()

    async def _async_candidates(self) -> list[str]:
        """首选解析出来的地址，解析失败或不通时再轮兜底地址。"""
        resolved = await self._async_resolve_url()
        urls = [resolved]
        for url in FALLBACK_URLS:
            if url not in urls:
                urls.append(url)
        return urls

    async def _async_runner(self) -> None:
        backoff = BACKOFF_MIN
        while not self._closing:
            if not self._candidates:
                self._candidates = await self._async_candidates()

            connected = False
            for url in list(self._candidates):
                if self._closing:
                    break
                self._session_established = False
                try:
                    await self._async_connect_once(url)
                    connected = True
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # pylint: disable=broad-except
                    _LOGGER.debug("APP 通道 %s 连接失败: %s", url, err)
                    connected = self._session_established
                finally:
                    self._ready.clear()
                    self._fail_pending(HekrWsError("通道断开"))
                    ws = self._ws
                    self._ws = None
                    if ws is not None and not ws.closed:
                        with contextlib.suppress(Exception):
                            await ws.close()
                if connected:
                    # 这条链路登录成功过（或正常断开），说明地址是对的：
                    # 断线后按退避重连，不再挨个去试兜底地址
                    self._url = url
                    break

            if self._closing:
                break
            _LOGGER.info("氦氪 APP 通道 %s 秒后重连", backoff)
            await asyncio.sleep(backoff)
            backoff = BACKOFF_MIN if connected else min(backoff * 2, BACKOFF_MAX)
            # 网络环境可能变了，重连前重新解析一次数据中心
            self._candidates = []

    async def _async_connect_once(self, url: str) -> None:
        token = await self._api.async_get_token()
        timeout = aiohttp.ClientTimeout(total=CONNECT_TIMEOUT)
        async with self._session.ws_connect(
            url, heartbeat=30, timeout=timeout, max_msg_size=0
        ) as ws:
            self._ws = ws

            # 先同步等 appLoginResp；登录成功前抢跑到的其它帧也照常分发
            await self._async_login(ws, token)

            self._session_established = True
            self._url = url
            self._ready.set()
            _LOGGER.info("氦氪 APP 通道已登录（%s，appTid=%s）", url, self._app_tid)

            async for msg in ws:
                if msg.type is aiohttp.WSMsgType.TEXT:
                    self._async_dispatch(msg.data)
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.ERROR,
                ):
                    break

    async def _async_login(self, ws: aiohttp.ClientWebSocketResponse, token: str) -> None:
        """发 appLogin 并等 appLoginResp；期间收到的其它帧交给分发器。"""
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
        loop = asyncio.get_running_loop()
        deadline = loop.time() + LOGIN_TIMEOUT
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise HekrWsError("appLogin 超时")
            try:
                raw = await asyncio.wait_for(ws.receive(), timeout=remaining)
            except asyncio.TimeoutError as err:
                raise HekrWsError("appLogin 超时") from err

            if raw.type is aiohttp.WSMsgType.TEXT:
                for frame in self._parse_lines(raw.data):
                    if frame.get("action") == "appLoginResp":
                        if frame.get("code") != 200:
                            raise HekrWsError(
                                f"appLogin 失败: code={frame.get('code')} desc={frame.get('desc')}"
                            )
                        return
                    self._handle_frame(frame)
            elif raw.type in (
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.ERROR,
            ):
                raise HekrWsError(f"appLogin 期间连接关闭: {raw.type}")

    @staticmethod
    def _parse_lines(text: str) -> list[dict[str, Any]]:
        frames: list[dict[str, Any]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                frame = json.loads(line)
            except ValueError:
                _LOGGER.debug("无法解析的帧: %s", line[:200])
                continue
            if isinstance(frame, dict):
                frames.append(frame)
        return frames

    def _async_dispatch(self, text: str) -> None:
        for frame in self._parse_lines(text):
            self._handle_frame(frame)

    def _handle_frame(self, frame: dict[str, Any]) -> None:
        action = frame.get("action") or ""
        if action.endswith("Resp"):
            fut = self._pending.pop(frame.get("msgId"), None)
            if fut and not fut.done():
                fut.set_result(frame)
            return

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
            return

        _LOGGER.debug("← %s", json.dumps(frame, ensure_ascii=False)[:200])
