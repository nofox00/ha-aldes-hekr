#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Aldes / 氦氪云 cmdId 探测工具 —— 纯标准库版，能在 Windows 上直接跑。

不依赖 aiohttp、不依赖 Home Assistant，只需要系统自带的 Python 3.7+：
双击同目录的 aldes_probe.bat，或者命令行 python aldes_cmd_probe.py

四种模式：
  dump   登录 + 拉设备列表与快照，原文存盘，并自动扫描可能藏着 cmdId 的字段
  watch  连上 APP 通道，把收到的每一帧打出来（这段时间请去 App/面板上操作）
  send   发一条 appSend，看云端应答 + 随后状态有没有变
  sweep  按 cmdId 范围逐条灌，自动对比状态，挑出有反应的那条

通道优先级（会自动逐个尝试，并打印哪条通了）：
  1) TLS + WebSocket   <area>-app.hekr.me:186
  2) 明文 WebSocket    <area>-app.hekr.me:186
  3) 明文 TCP 换行 JSON <area>-app.hekr.me:186
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import socket
import ssl
import struct
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urljoin

with contextlib.suppress(Exception):
    sys.stdout.reconfigure(errors="replace")

BASE_UAA = "https://uaa-openapi.hekr.me"
BASE_USER = "https://user-openapi.hekr.me"
BASE_CONSOLE = "https://console-openapi.hekr.me"
INFO_HOST, INFO_PORT = "info.hekr.me", 91
APP_PORT = 186
DEFAULT_PID = "01665905908"
HTTP_TIMEOUT = 20


def now() -> str:
    return time.strftime("%H:%M:%S")


def log(msg: str = "") -> None:
    print(f"[{now()}] {msg}" if msg else "", flush=True)


def ask(prompt: str, default: str = "") -> str:
    value = input(f"{prompt}{f'（回车用 {default}）' if default else ''}: ").strip()
    return value or default


# ---------------------------------------------------------------- WebSocket


class WsConn:
    """最小可用的 WebSocket 客户端（RFC6455，只处理文本帧 + ping/pong）。"""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock

    @classmethod
    def connect(cls, host: str, port: int, path: str = "/", tls: bool = True) -> "WsConn":
        raw = socket.create_connection((host, port), timeout=15)
        if tls:
            ctx = ssl.create_default_context()
            raw = ctx.wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "User-Agent: okhttp/4.9.0\r\n\r\n"
        )
        raw.sendall(handshake.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = raw.recv(4096)
            if not chunk:
                raw.close()
                raise ConnectionError("握手时连接被关闭")
            buf += chunk
        head = buf.split(b"\r\n\r\n", 1)[0].decode(errors="ignore")
        if "101" not in head.split("\r\n")[0]:
            raw.close()
            raise ConnectionError(f"握手被拒: {head.split(chr(13))[0]}")
        accept = ""
        for line in head.split("\r\n"):
            if line.lower().startswith("sec-websocket-accept:"):
                accept = line.split(":", 1)[1].strip()
        expect = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        ).decode()
        if accept and accept != expect:
            raw.close()
            raise ConnectionError("Sec-WebSocket-Accept 校验失败")
        return cls(raw)

    def _recv_exact(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError("连接已断开")
            data += chunk
        return data

    def send_text(self, text: str) -> None:
        payload = text.encode()
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv_text(self, timeout: float = 30.0) -> str | None:
        self.sock.settimeout(timeout)
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            masked = b2 & 0x80
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                return None
            if opcode == 0x9:
                self.sock.sendall(bytes([0x8A, 0x80]) + os.urandom(4))
                continue
            if opcode in (0x1, 0x2):
                return payload.decode(errors="replace")

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.sock.sendall(bytes([0x88, 0x80]) + os.urandom(4))
        with contextlib.suppress(Exception):
            self.sock.close()


class TcpConn:
    """明文 TCP + 换行 JSON 的简易通道。"""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buf = b""

    @classmethod
    def connect(cls, host: str, port: int) -> "TcpConn":
        return cls(socket.create_connection((host, port), timeout=15))

    def send_text(self, text: str) -> None:
        self.sock.sendall((text + "\n").encode())

    def recv_text(self, timeout: float = 30.0) -> str | None:
        self.sock.settimeout(timeout)
        while b"\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                return None
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode(errors="replace")

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.sock.close()


# ---------------------------------------------------------------- 云端


class Hekr:
    def __init__(self, user: str, password: str, pid: str, client: str) -> None:
        self.user, self.password = user, password
        self.pid, self.client = pid, client
        self.token: str | None = None
        self.area, self.domain = "asia", "hekr.me"
        self.conn: Any = None
        self.app_tid = uuid.uuid4().hex

    # ---------------- HTTP

    def _http(self, method: str, url: str, body: dict | None = None,
              extra_headers: dict | None = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urlrequest.Request(url, data=data, headers=headers, method=method)
        try:
            with urlrequest.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urlerror.HTTPError as err:
            text = err.read().decode(errors="replace")[:300]
            raise RuntimeError(f"HTTP {err.code}: {text}") from err
        except urlerror.URLError as err:
            raise RuntimeError(f"网络不通: {err.reason}") from err

    def login(self) -> None:
        data = self._http(
            "POST",
            f"{BASE_UAA}/login",
            {
                "username": self.user,
                "password": self.password,
                "pid": self.pid,
                "clientType": self.client,
            },
        )
        token = data.get("access_token")
        if not token:
            raise RuntimeError(f"登录响应里没有 access_token: {data}")
        self.token = token
        log(f"登录成功，有效期 {data.get('expires_in')} 秒")

    def devices(self) -> list[dict]:
        return self._http("GET", f"{BASE_USER}/device?page=0&size=20")

    def snapshots(self) -> list[dict]:
        return self._http("GET", f"{BASE_USER}/devSnapshot?page=0&size=20")

    # ---------------- 数据中心

    def resolve_dc(self) -> None:
        try:
            with socket.create_connection((INFO_HOST, INFO_PORT), timeout=8) as sock:
                sock.sendall(b'{"action":"getAppDomain"}\n')
                sock.settimeout(8)
                buf = b""
                while b"\n" not in buf:
                    chunk = sock.recv(1024)
                    if not chunk:
                        break
                    buf += chunk
            info = json.loads(buf.decode(errors="ignore") or "{}")
            dc = info.get("dcInfo") or {}
            self.area = dc.get("area") or "asia"
            self.domain = dc.get("domain") or "hekr.me"
            log(f"数据中心 {dc.get('dc')} / {self.area} / {self.domain}")
        except Exception as err:  # noqa: BLE001
            log(f"解析数据中心失败（{err}），用默认 {self.area}/{self.domain}")

    # ---------------- 通道

    @property
    def host(self) -> str:
        return f"{self.area}-app.{self.domain}"

    def open_channel(self, prefer: str = "auto") -> str:
        host, port = self.host, APP_PORT
        attempts: list[tuple[str, Any]] = []
        if prefer in ("auto", "wss"):
            attempts.append(("TLS+WebSocket", lambda: WsConn.connect(host, port, "/", tls=True)))
        if prefer in ("auto", "ws"):
            attempts.append(("明文WebSocket", lambda: WsConn.connect(host, port, "/", tls=False)))
        if prefer in ("auto", "tcp"):
            attempts.append(("明文TCP", lambda: TcpConn.connect(host, port)))

        last: Exception | None = None
        for name, factory in attempts:
            log(f"尝试 {name} → {host}:{port}")
            try:
                conn = factory()
            except Exception as err:  # noqa: BLE001
                last = err
                log(f"  失败：{err}")
                continue
            if self._app_login(conn):
                self.conn = conn
                log(f"通道已建立（{name}）")
                return name
            conn.close()
        raise RuntimeError(f"所有通道都连不上：{last}")

    def _app_login(self, conn: Any) -> bool:
        conn.send_text(
            json.dumps(
                {
                    "msgId": 1,
                    "action": "appLogin",
                    "params": {"appTid": self.app_tid, "token": self.token},
                }
            )
        )
        try:
            reply = conn.recv_text(timeout=12)
        except Exception as err:  # noqa: BLE001
            log(f"  appLogin 无应答：{err}")
            return False
        if not reply:
            return False
        log(f"  appLogin ← {reply[:200]}")
        with contextlib.suppress(ValueError):
            if json.loads(reply).get("code") != 200:
                return False
        return True

    # ---------------- appSend

    def app_send(self, dev_tid: str, ctrl_key: str, data: dict, msg_id: int = 100) -> dict:
        frame = {
            "msgId": msg_id,
            "action": "appSend",
            "params": {
                "devTid": dev_tid,
                "ctrlKey": ctrl_key,
                "appTid": self.app_tid,
                "data": data,
            },
        }
        log(f"→ appSend {json.dumps(data, ensure_ascii=False)}")
        self.conn.send_text(json.dumps(frame, ensure_ascii=False))

        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                line = self.conn.recv_text(timeout=max(0.5, deadline - time.time()))
            except (socket.timeout, TimeoutError):
                break
            except Exception as err:  # noqa: BLE001
                return {"code": -1, "desc": f"通道异常: {err}"}
            if line is None:
                return {"code": -1, "desc": "通道被关闭"}
            for part in line.splitlines():
                part = part.strip()
                if not part:
                    continue
                try:
                    got = json.loads(part)
                except ValueError:
                    log(f"  ← (非JSON) {part[:160]}")
                    continue
                if got.get("action") == "devSend":
                    payload = got.get("params", {}).get("data")
                    log(f"  ← devSend {json.dumps(payload, ensure_ascii=False)}")
                    continue
                if got.get("msgId") == msg_id:
                    return got
        return {"code": -1, "desc": "超时未收到 appSendResp"}

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None


# ---------------------------------------------------------------- 工具函数


# 下发时不该带上的只读/传感器字段（带上容易被设备整帧拒绝）
READONLY_KEYS = {
    "cmdId", "raw", "temp", "rh", "pm25", "voc", "co2", "AQ",
    "filter", "filter_Set", "pressureBalance",
    "airValve_temp", "exhaust_temp",
}


def writable_state(state: dict) -> dict:
    """从当前状态里挑出可写字段，用于「整帧下发」。"""
    return {k: v for k, v in state.items() if k not in READONLY_KEYS}


def flatten(snapshot: dict) -> dict:
    return {
        k: (v.get("currentValue") if isinstance(v, dict) else v)
        for k, v in snapshot.items()
    }


def state_of(dev_tid: str, snaps: list[dict]) -> dict:
    for snap in snaps:
        if snap.get("devTid") == dev_tid:
            return flatten(snap.get("snapshot") or {})
    return {}


def walk_cmd_ids(obj: Any, path: str = "") -> list[tuple[str, dict]]:
    """递归找出对象里所有带 cmdId 的字典。"""
    found: list[tuple[str, dict]] = []
    if isinstance(obj, dict):
        if "cmdId" in obj:
            found.append((path, obj))
        for key, value in obj.items():
            found += walk_cmd_ids(value, f"{path}.{key}" if path else str(key))
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            found += walk_cmd_ids(value, f"{path}[{index}]")
    return found


def scan_cmd_hints(devices: list[dict], snaps: list[dict]) -> bool:
    hits: list[tuple[str, dict]] = []
    for dev in devices:
        hits += walk_cmd_ids(dev, str(dev.get("devTid")))
    for snap in snaps:
        hits += walk_cmd_ids(snap.get("snapshot") or {}, f"{snap.get('devTid')}.snapshot")

    # 同一个 cmdId 在配置里会出现多次，按 (路径, 命令号) 去重
    seen: set[tuple[str, Any]] = set()
    rows: list[tuple[str, dict]] = []
    for path, node in hits:
        key = (path, node.get("cmdId"))
        if key in seen:
            continue
        seen.add(key)
        rows.append((path, node))

    if not rows:
        log("!")
        log("  设备对象和快照里都没有 cmdId 字段，命令号只能手工试（用 sweep）")
        return False

    log("> 找到带 cmdId 的配置项：")
    ids: set = set()
    for path, node in rows:
        ids.add(node.get("cmdId"))
        interesting = {
            k: v
            for k, v in node.items()
            if k
            in (
                "cmdId",
                "param",
                "showType",
                "function",
                "functionType",
                "desc",
                "name",
                "value",
                "contents",
            )
        }
        log(f"    {path}")
        log(f"      {json.dumps(interesting, ensure_ascii=False)}")
    log("")
    log(f"  出现过的命令号：{sorted(str(i) for i in ids)}")
    return True


def print_controls(dev: dict) -> None:
    """把设备对象里的控制配置原样打出来——App 上那些按钮就是它生成的。"""
    for key in ("quickOperationConfigList", "features"):
        block = dev.get(key)
        if not block:
            continue
        log(f"  {key}:")
        emit_block(block, "    ")


def condense_control(item: dict) -> str:
    """把一条控制定义压成一行，方便一眼看 cmdId。"""
    parts = [f"cmdId={item.get('cmdId')}"]
    for key in ("param", "function", "functionType", "showType", "ctrlType", "value"):
        if item.get(key) is not None:
            parts.append(f"{key}={item[key]}")
    contents = item.get("contents")
    if isinstance(contents, list) and contents:
        pairs = []
        for entry in contents[:8]:
            if isinstance(entry, dict):
                val = entry.get("value")
                ctrl = entry.get("ctrlType") or entry.get("name") or entry.get("desc") or ""
                pairs.append(f"{val}:{ctrl}".rstrip(":"))
            else:
                pairs.append(str(entry))
        parts.append("contents=[" + ", ".join(pairs) + "]")
    return "  ".join(parts)


def emit_block(block: Any, indent: str) -> bool:
    """把 quickOperationConfigList / features 的任意形态铺平输出，返回是否见到 cmdId。"""
    hit = False
    if isinstance(block, list):
        pairs = [(f"[{i}]", v) for i, v in enumerate(block)]
    elif isinstance(block, dict):
        if "cmdId" in block:
            pairs = [("", block)]
        else:
            pairs = [(str(k), v) for k, v in block.items()]
    else:
        log(f"{indent}{block}")
        return False
    for label, item in pairs:
        if isinstance(item, dict) and "cmdId" in item:
            hit = True
            prefix = f"{label} " if label else ""
            log(f"{indent}{prefix}{condense_control(item)}")
        else:
            text = json.dumps(item, ensure_ascii=False) if not isinstance(item, str) else item
            log(f"{indent}{label} {text[:300]}")
    return hit


def load_devices(path_arg: str) -> list[dict]:
    path = Path(path_arg)
    if path.is_dir():
        path = path / "devices.json"
    if not path.exists():
        raise RuntimeError(f"找不到 {path}，先跑一次 dump")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        for key in ("devices", "deviceList", "data", "rows"):
            if isinstance(raw.get(key), list):
                return raw[key]
        return [raw]
    return raw


def peek_devices(path_arg: str) -> bool:
    """完全不联网：把 devices.json 里的控制定义、H5 页面地址摊开。"""
    devices = load_devices(path_arg)
    log(f"从本地读到 {len(devices)} 台设备（不需要联网、不需要密码）")
    any_hit = False
    for dev in devices:
        log("")
        log(f"== {dev.get('devTid')}  {dev.get('deviceName') or dev.get('name')}")
        log(f"   workModeType : {dev.get('workModeType')}")
        for key in ("quickOperationConfigList", "features"):
            block = dev.get(key)
            if not block:
                continue
            log(f"   {key}:")
            if emit_block(block, "     "):
                any_hit = True
        for key in ("webH5Page", "androidH5Page", "iosH5Page", "weChatH5Page",
                    "iosPageZipURL", "androidPageZipURL", "webPageZipURL"):
            if dev.get(key):
                log(f"   {key} : {dev[key]}")
    log("")
    if any_hit:
        log(">>> 上面 cmdId= 那几行就是要填进集成的东西")
    else:
        log("这条路径没找到 cmdId（字段为空或结构不同），改走 h5 抓页面")
    return any_hit


def fetch_text(url: str, timeout: int = 20) -> tuple[int, str]:
    request = urlrequest.Request(url, headers={"User-Agent": "okhttp/4.9.0"})
    try:
        with urlrequest.urlopen(request, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, raw.decode("utf-8", "replace")
    except urlerror.HTTPError as err:
        return err.code, ""
    except Exception as err:  # noqa: BLE001
        return 0, f"<{err}>"


def mode_peek(args: dict) -> None:
    peek_devices(args.get("file") or "aldes_dump")


def scan_blob(text: str, label: str, limit: int = 8) -> int:
    """在一个文本块里找 cmdId 和 API 路径，返回 cmdId 命中次数。"""
    hits = 0
    pos = 0
    while hits < limit:
        idx = text.find("cmdId", pos)
        if idx < 0:
            break
        hits += 1
        snippet = " ".join(text[max(0, idx - 140):idx + 220].split())
        log(f"     [{label}] cmdId … {snippet}")
        pos = idx + 5
    # API 路径线索
    seen: set[str] = set()
    for needle in ("/device/", "/product/", "devSnapshot", "appSend", "ctrlKey"):
        pos = 0
        while len(seen) < 12:
            idx = text.find(needle, pos)
            if idx < 0:
                break
            snippet = " ".join(text[max(0, idx - 60):idx + 100].split())
            if snippet not in seen:
                seen.add(snippet)
                log(f"     [{label}] 路径线索 … {snippet}")
            pos = idx + len(needle)
    return hits


def extract_scripts(html: str, base: str) -> list[str]:
    urls: list[str] = []
    for token in ('src="', "src='", 'href="', "href='"):
        pos = 0
        while True:
            idx = html.find(token, pos)
            if idx < 0:
                break
            end_idx = html.find(token[-1], idx + len(token))
            if end_idx > 0:
                raw = html[idx + len(token):end_idx]
                if raw and not raw.startswith("#"):
                    urls.append(urljoin(base, raw))
            pos = idx + len(token)
    out: list[str] = []
    for url in urls:
        if url not in out and (".js" in url or url.endswith("/")):
            out.append(url)
    return out


def mode_h5(args: dict) -> None:
    """App 的控制界面是 H5 页面，页面和它引用的 js 里可能带着 cmdId 或真实接口。"""
    devices = load_devices(args.get("file") or "aldes_dump")
    target = args.get("dev_tid")
    max_scripts = int(args.get("max_scripts") or 6)
    for dev in devices:
        if target and dev.get("devTid") != target:
            continue
        log("")
        log(f"== {dev.get('devTid')}  {dev.get('deviceName') or dev.get('name')}")
        total_hits = 0
        for key in ("webH5Page", "androidH5Page", "iosH5Page", "weChatH5Page"):
            url = dev.get(key)
            if not url:
                continue
            log(f"   {key} → {url}")
            status, text = fetch_text(url)
            log(f"     HTTP {status}，{len(text)} 字符")
            if not text or status >= 400:
                continue
            total_hits += scan_blob(text, "页面")
            scripts = extract_scripts(text, url)
            if not scripts:
                continue
            log(f"     页面引用的资源 {len(scripts)} 个，抓前 {min(len(scripts), max_scripts)} 个：")
            for js_url in scripts[:max_scripts]:
                js_status, js_text = fetch_text(js_url)
                log(f"       {js_url} → HTTP {js_status}，{len(js_text)} 字符")
                if js_text and js_status < 400:
                    total_hits += scan_blob(js_text, "js")
        if total_hits:
            log(f"   >>> 拿到 {total_hits} 处 cmdId 线索")
        else:
            log("   这条 H5 路线也没直接出现 cmdId（多半是运行时从接口取的），只能走 sweep")


def try_api_paths(api: "Hekr", dev: dict) -> None:
    """顺手探一下有没有能直接取到产品协议模板的接口。"""
    tid = dev.get("devTid")
    ppk = dev.get("productPublicKey")
    mid = dev.get("mid")
    candidates = [
        f"/device/{tid}",
        f"/device/{tid}/protocol",
        f"/device/{tid}/template",
        f"/device/{tid}/config",
        f"/device/{tid}/functions",
        f"/product/{ppk}/protocol",
        f"/product/{ppk}",
        f"/product/{mid}/protocol",
    ]
    for path in candidates:
        if "None" in path:
            continue
        for method in ("GET", "POST"):
            try:
                body = {} if method == "POST" else None
                data = api._http(method, f"{BASE_USER}{path}", body)
            except RuntimeError as err:
                text = str(err)
                if "405" in text and method == "GET":
                    continue  # 换个方法再试
                if "404" in text or "403" in text or "405" in text:
                    break
                log(f"    {method} {path} → {err}")
                break
            log(f"    {method} {path} → 有内容（{len(json.dumps(data))} 字符）：")
            log("      " + json.dumps(data, ensure_ascii=False)[:800])
            break


# ---------------------------------------------------------------- 编帧


def _safe(ppk: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in str(ppk))


def load_protocol(dump_dir: str, ppk: str) -> dict:
    """读 proto 模式存下来的协议模板；没有就返回 {}。"""
    path = Path(dump_dir or "aldes_dump") / f"protocol_{_safe(ppk)}.json"
    if not path.exists():
        # 目录里可能只有一个产品的模板，退而求其次用第一个
        candidates = sorted(Path(dump_dir or "aldes_dump").glob("protocol_*.json"))
        if not candidates:
            return {}
        path = candidates[0]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    protocol = data.get("protocol") if isinstance(data, dict) else None
    return protocol if isinstance(protocol, dict) else (data if isinstance(data, dict) else {})


def build_raw(protocol: dict, cmd_id: int, values: dict, seq: int = 0) -> str | None:
    """按 JSON_TRANSPARENT 规则编 raw 帧（与 @hekr/sdk-web 一致）。"""
    cmd = None
    for key, item in protocol.items():
        if isinstance(item, dict) and int(item.get("cmdId", key) if str(item.get("cmdId", key)).isdigit() else -1) == cmd_id:
            cmd = item
            break
    if not cmd:
        return None

    fields = {}
    for item in protocol.values():
        if not isinstance(item, dict):
            continue
        for field in item.get("fields") or []:
            if isinstance(field, dict) and field.get("name"):
                fields.setdefault(field["name"], field)

    body: list[int] = []
    for name in cmd.get("fields") or []:
        names = name.get("name") if isinstance(name, dict) else name
        meta = fields.get(names) or {}
        length = max(1, int(meta.get("dataLength") or 1))
        if str(meta.get("dataType") or "NUMBER").upper() == "STRING":
            text = "" if values.get(names) is None else str(values.get(names))
            codes = [ord(ch) & 0xFF for ch in text][:length]
            body.extend(codes + [0] * (length - len(codes)))
        else:
            try:
                number = int(values.get(names) or 0)
            except (TypeError, ValueError):
                number = 0
            body.extend((number >> (8 * (length - 1 - i))) & 0xFF for i in range(length))

    # 第 3 字节是方向码：下发用 2（SDK 的 at() 写死 2），设备上报才是 1
    frame = [0x48, (6 + len(body)) & 0xFF, 0x02, int(seq) & 0xFF, int(cmd_id) & 0xFF]
    frame.extend(body)
    frame.append(sum(frame) & 0xFF)
    return "".join(f"{b:02x}" for byte in [frame] for b in byte)


# ---------------------------------------------------------------- 一次跑完三种载荷


def fetch_template(api: "Hekr", ppk: str, out_dir: str) -> dict:
    """先用本地缓存的模板，没有就现取一份并存盘。"""
    protocol = load_protocol(out_dir, ppk)
    if protocol:
        log("  用本地缓存的协议模板")
        return protocol
    if not ppk:
        return {}
    log(f"  本地没有模板，向云端要一份（{ppk[:16]}…）")
    try:
        data = api._http(
            "GET",
            f"{BASE_CONSOLE}/external/device/protocolTemplate",
            None,
            {"X-Hekr-ProdPubKey": str(ppk)},
        )
    except RuntimeError as err:
        log(f"  取模板失败：{err}")
        return {}
    inner = data.get("protocol") if isinstance(data, dict) else None
    protocol = inner if isinstance(inner, dict) else {}
    if protocol:
        out = Path(out_dir or "aldes_dump")
        out.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() else "_" for c in str(ppk))
        (out / f"protocol_{safe}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        log(f"  已存到 {out}/protocol_{safe}.json")
    return protocol


def mode_try(api: "Hekr", args: dict) -> None:
    """对同一条命令依次试三种载荷形态，逐个看云端应答和设备上报。"""
    cmd_id = int(args.get("cmd") or 2)
    values = json.loads(args.get("data") or "{}")
    wait = float(args.get("wait") or 8)
    fix_seq = args.get("seq")

    devices = api.devices()
    snaps = api.snapshots()
    dev = next((d for d in devices if d["devTid"] == args.get("dev_tid")), None)
    if dev is None:
        dev = devices[0]
    tid = dev["devTid"]
    ctrl_key = dev["ctrlKey"]
    ppk = dev.get("productPublicKey")

    log("")
    log(f"== {tid}  {dev.get('deviceName')}")
    log(f"   目标 {values} → cmdId={cmd_id}")
    protocol = fetch_template(api, ppk, args.get("out") or "aldes_dump")
    log("   raw 帧的 seq 必须等于 appSend 的 msgId，否则云端回 1400014 Frame parse error")

    api.open_channel(args.get("transport", "auto"))
    before = state_of(tid, snaps)

    shapes = [s for s in str(args.get("shapes") or "raw,both,json,none,strraw,strjson").lower().split(",") if s]
    log(f"   依次试这些形态：{', '.join(shapes)}")
    mid = 100
    for shape in shapes:
        mid += 1
        seq = int(fix_seq) if fix_seq is not None else mid
        raw = build_raw(protocol, cmd_id, values, seq=seq) if protocol else None
        payload: Any = {}
        if shape in ("both", "json", "none", "strjson"):
            payload["cmdId"] = cmd_id
            payload.update(values)
        if shape in ("both", "raw", "strraw") and raw:
            payload["raw"] = raw
        if shape in ("strraw", "strjson"):
            payload = json.dumps(payload, ensure_ascii=False)   # 有些云端版本要字符串
        if not payload:
            continue

        log("")
        log(f"--- 形态 {shape}：{json.dumps(payload, ensure_ascii=False)}")
        try:
            resp = api.app_send(tid, ctrl_key, payload, msg_id=mid)
        except Exception as err:  # noqa: BLE001
            log(f"    发送异常：{err}")
            continue
        log(f"    应答原文：{json.dumps(resp, ensure_ascii=False)}")

        got = False
        deadline = time.time() + wait
        while time.time() < deadline:
            try:
                line = api.conn.recv_text(timeout=max(1.0, deadline - time.time()))
            except (socket.timeout, TimeoutError):
                break
            except Exception:  # noqa: BLE001
                break
            if not line:
                break
            for part in line.splitlines():
                part = part.strip()
                if not part:
                    continue
                try:
                    frame = json.loads(part)
                except ValueError:
                    continue
                if frame.get("action") != "devSend":
                    continue
                params = frame.get("params") or {}
                if params.get("devTid") != tid:
                    continue
                data = params.get("data") or {}
                diff = {k: [before.get(k), v] for k, v in data.items()
                        if k != "raw" and before.get(k) != v}
                log(f"    ← devSend 变化：{json.dumps(diff, ensure_ascii=False)}")
                got = True
                break
            if got:
                break

        if got:
            log(f"  ★★ 形态 {shape} 生效了，就用这个")
            return
        log("    这次没收到该设备的上报")

    log("")
    log("  三种形态都没反应。把上面的「应答原文」发给开发看 code/desc：")
    log("    code=200 但设备不动 → 指令被吃掉，多半是帧内容不对或需要局域网")
    log("    code!=200 → 云端直接拒绝，desc 会说明原因")


# ---------------------------------------------------------------- 协议模板


def mode_proto(api: "Hekr", args: dict) -> None:
    """从 console 接口取产品的协议模板：拿到每个 cmdTag 对应的 cmdId 和字段。"""
    devices = api.devices()
    target = args.get("dev_tid")
    out = Path(args.get("out") or "aldes_dump")
    seen_ppk: set[str] = set()

    for dev in devices:
        if target and dev.get("devTid") != target:
            continue
        ppk = dev.get("productPublicKey")
        log("")
        log(f"== {dev.get('devTid')}  {dev.get('deviceName')}")
        if not ppk:
            log("   没有 productPublicKey，跳过")
            continue
        log(f"   productPublicKey : {ppk}")
        if ppk in seen_ppk:
            log("   与上面某台设备同一个产品，模板完全相同，跳过")
            continue
        seen_ppk.add(ppk)

        try:
            data = api._http(
                "GET",
                f"{BASE_CONSOLE}/external/device/protocolTemplate",
                None,
                {"X-Hekr-ProdPubKey": str(ppk)},
            )
        except RuntimeError as err:
            log(f"   接口报错：{err}")
            continue

        out.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() else "_" for c in str(ppk))
        (out / f"protocol_{safe}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        protocol = data.get("protocol") if isinstance(data, dict) else None
        if not isinstance(protocol, dict):
            protocol = data if isinstance(data, dict) else {}
        rows = []
        for key, cmd in protocol.items():
            if not isinstance(cmd, dict):
                continue
            try:
                cmd_id = int(cmd.get("cmdId", key))
            except (TypeError, ValueError):
                continue
            frame_type = cmd.get("frameType")
            direction = "UP" if frame_type == 1 else "DOWN"
            fields = [
                f.get("name")
                for f in (cmd.get("fields") or [])
                if isinstance(f, dict)
            ]
            rows.append((cmd_id, cmd.get("cmdTag"), direction, frame_type, fields))
        rows.sort()

        log(f"   共 {len(rows)} 条命令（frameType=1 是设备上报，其余是下行）：")
        for cmd_id, tag, direction, ft, fields in rows:
            log(f"     cmdId={cmd_id:<3} {direction:<4} frameType={ft!s:<4} cmdTag={tag!s:<20} fields={fields}")

        down = [(c, t) for c, t, d, _, _ in rows if d == "DOWN"]
        if down:
            log("")
            log("   >>> 可以填进 const.py 的表（cmdTag → cmdId）：")
            log("   CMD_TAG_MAP = {")
            for cmd_id, tag in down:
                log(f'       {json.dumps(str(tag), ensure_ascii=False)}: {cmd_id},')
            log("   }")
            keys = {t for _, t in down}
            for wanted in ("setSw", "setSpeed", "setMode", "setAntifreeze_Sw"):
                if wanted not in keys:
                    log(f"   注意：模板里没有 {wanted} —— 这条控制项先别做成实体")
        else:
            log("   模板里没有下行的命令，这个产品只能读")


# ---------------------------------------------------------------- 模式


def mode_dump(api: Hekr, args: dict) -> None:
    devices = api.devices()
    snaps = api.snapshots()
    out = Path(args.get("out") or "aldes_dump")
    out.mkdir(parents=True, exist_ok=True)
    (out / "devices.json").write_text(
        json.dumps(devices, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out / "snapshots.json").write_text(
        json.dumps(snaps, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log(f"已写出 {out}\\devices.json 与 snapshots.json")

    for dev in devices:
        tid = dev.get("devTid")
        log("")
        log(f"设备 {tid}   {dev.get('deviceName')}")
        log(f"  ctrlKey : {dev.get('ctrlKey')}")
        log(f"  online  : {dev.get('online')}")
        params = state_of(tid, snaps)
        log(f"  参数 {len(params)} 个：")
        for key, val in params.items():
            log(f"    {key:<16} = {val}")
        extra = [
            k
            for k in dev
            if k
            not in (
                "devTid",
                "deviceName",
                "ctrlKey",
                "online",
                "model",
                "productName",
            )
        ]
        if extra:
            log(f"  设备对象其它字段：{extra}")
        wmt = dev.get("workModeType")
        hint = ""
        if wmt in (0, 1, "0", "1"):
            hint = "（1=JSON主控，0=透传）"
        elif isinstance(wmt, str):
            hint = "（字符串枚举：JSON / TRANSPARENT / JSON_TRANSPARENT）"
        log(f"  workModeType : {wmt}{hint}")
        print_controls(dev)
        if args.get("try_api"):
            log("  试探协议模板接口：")
            try_api_paths(api, dev)

    found = scan_cmd_hints(devices, snaps)
    if not found:
        log("")
        log("  多半是 /device 没返回控制定义。下一步：选 2 watch 抓一遍上报帧，")
        log("  或者直接选 3 send 试 cmdId=2。")


def mode_watch(api: Hekr, args: dict) -> None:
    api.open_channel(args.get("transport", "auto"))
    seconds = int(args.get("seconds") or 120)
    log(f"开始监听 {seconds} 秒，现在去 App / 面板上按：开机、切风量、切模式、关机")
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            line = api.conn.recv_text(timeout=max(1.0, deadline - time.time()))
        except (socket.timeout, TimeoutError):
            break
        except Exception:  # noqa: BLE001
            break
        if line is None:
            log("通道被关闭")
            break
        for part in line.splitlines():
            if part.strip():
                log(f"← {part.strip()}")


def mode_send(api: Hekr, args: dict) -> None:
    overrides = json.loads(args.get("data") or "{}")

    devices = api.devices()
    snaps = api.snapshots()
    targets = [d for d in devices if not args.get("dev_tid") or d["devTid"] == args["dev_tid"]]
    if not targets:
        raise SystemExit("没有匹配的设备")

    api.open_channel(args.get("transport", "auto"))
    for dev in targets:
        tid = dev["devTid"]
        before = state_of(tid, snaps)
        payload: dict = {"cmdId": int(args["cmd"])}
        if args.get("full"):
            payload.update(writable_state(before))
        payload.update(overrides)
        raw = args.get("raw")
        if raw is None:
            protocol = load_protocol(args.get("out") or "aldes_dump", dev.get("productPublicKey") or "")
            raw = build_raw(protocol, int(args["cmd"]), overrides, seq=int(time.time()) & 0xFF) if protocol else None
            if not raw:
                log("  ! 没找到协议模板，只能发 JSON —— MCU 多半不执行")
        if raw:
            payload["raw"] = raw
        log(f"  下发 {json.dumps(payload, ensure_ascii=False)}")
        resp = api.app_send(tid, dev["ctrlKey"], payload)
        log(f"  appSendResp ⇒ code={resp.get('code')} desc={resp.get('desc')}")

        # 云端 code 200 只代表送达，真正的判据是设备自己推回来的 devSend
        expect = dict(overrides)
        wait = float(args.get("wait") or 8)
        log(f"  监听 {wait:.0f} 秒等设备上报…")
        deadline = time.time() + wait
        got = False
        while time.time() < deadline:
            try:
                line = api.conn.recv_text(timeout=max(1.0, deadline - time.time()))
            except (socket.timeout, TimeoutError):
                break
            except Exception:  # noqa: BLE001
                break
            if not line:
                break
            for part in line.splitlines():
                part = part.strip()
                if not part:
                    continue
                try:
                    frame = json.loads(part)
                except ValueError:
                    continue
                if frame.get("action") != "devSend":
                    continue
                params = frame.get("params") or {}
                if params.get("devTid") != tid:
                    continue
                data = params.get("data") or {}
                diff = {k: [before.get(k), v] for k, v in data.items()
                        if k != "raw" and before.get(k) != v}
                log(f"  ← devSend diff {json.dumps(diff, ensure_ascii=False)}")
                if expect and all(data.get(k) == v for k, v in expect.items()):
                    log(f"  ★★ 命中：cmdId={args['cmd']} 生效了（{expect} 已到设备）")
                    got = True
                    break
            if got:
                break
        if got:
            continue
        time.sleep(1)
        after = state_of(tid, api.snapshots())
        if after == before:
            log("  状态没有变化：这个 cmdId 大概率不对，或者参数名/取值不匹配")
            log("  下一步试下一个号（2 → 3 → 4），或用 sweep 一次扫完")
        else:
            diff = {k: [before.get(k), v] for k, v in after.items() if before.get(k) != v}
            log(f"  >>> 快照变了：{json.dumps(diff, ensure_ascii=False)}")


def mode_sweep(api: Hekr, args: dict) -> None:
    param = args["param"]
    values = [v.strip() for v in str(args["values"]).split(",") if v.strip()]
    start, end = (int(x) for x in str(args["cmd_range"]).split("-"))
    if not args.get("confirm"):
        log(f"将对参数 {param} 依次发送 cmdId {start}..{end}，取值 {values}")
        log("这会真的操作设备，确认请加 --confirm（菜单里选 sweep 会先问一次）")
        return

    devices = api.devices()
    dev = next((d for d in devices if d["devTid"] == args.get("dev_tid")), devices[0])
    tid = dev["devTid"]
    api.open_channel(args.get("transport", "auto"))

    baseline = state_of(tid, api.snapshots())
    log(f"基线 {param} = {baseline.get(param)}")
    if args.get("full"):
        log(f"整帧下发模式：每次会带上 {len(writable_state(baseline))} 个可写字段")

    for cmd_id in range(start, end + 1):
        for raw in values:
            value: Any
            try:
                value = int(raw)
            except ValueError:
                value = raw
            payload: dict = {"cmdId": cmd_id}
            if args.get("full"):
                payload.update(writable_state(baseline))
            payload[param] = value
            resp = api.app_send(tid, dev["ctrlKey"], payload)
            time.sleep(2.5)
            now_state = state_of(tid, api.snapshots())
            changed = now_state.get(param) != baseline.get(param)
            log(
                f"cmdId={cmd_id:<3} {param}={value!r:<6} code={resp.get('code')} "
                f"现值={now_state.get(param)} {'★ 有反应' if changed else ''}"
            )
            if changed:
                baseline = now_state
                if args.get("stop_on_success", True):
                    log(f">>> 命中：cmdId={cmd_id}。可以停止扫描了")
                    return


# ---------------------------------------------------------------- 菜单


MENU = """
============================================================
 Aldes / 氦氪云  cmdId 探测
============================================================
 1  dump   导出设备与快照，自动找 cmdId 线索
 2  watch  监听上报帧（去 App/面板上按一遍）
 3  send   发一条 appSend 试某个 cmdId
 4  sweep  按范围扫 cmdId，自动挑出有反应的
 5  peek   离线解析上次 dump 的 devices.json（秒出，不用再联云端）
 6  h5     抓设备 H5 控制页，从页面里翻 cmdId
 7  proto  取产品协议模板（cmdTag → cmdId，最准，需要联网）
 8  try    对同一条命令试 3 种下发形态，看哪个真能让设备动
 0  退出
"""


def interactive(api: Hekr) -> None:
    while True:
        print(MENU)
        choice = ask("选择").strip()
        if choice in ("0", "q"):
            return
        if choice == "1":
            api.resolve_dc()
            mode_dump(api, {"try_api": True})
        elif choice == "2":
            api.resolve_dc()
            seconds = ask("监听秒数", "120")
            mode_watch(api, {"seconds": seconds})
        elif choice == "3":
            api.resolve_dc()
            tid = ask("设备 ID（留空 = 全部设备）", "")
            cmd = ask("cmdId", "2")
            data = ask('参数 JSON', '{"sw":1}')
            full = ask("是否整帧下发（只发单个参数没反应时选 y）", "n")
            mode_send(api, {"dev_tid": tid or None, "cmd": cmd, "data": data,
                            "full": full.lower() == "y", "wait": 8})
        elif choice == "4":
            api.resolve_dc()
            tid = ask("设备 ID（留空 = 第一台）", "")
            param = ask("参数名", "sw")
            values = ask("要试的取值", "0,1")
            rng = ask("cmdId 范围", "1-10")
            full = ask("是否整帧下发", "n")
            sure = ask("将真的操作设备，确认执行？输入 y 继续", "n")
            mode_sweep(
                api,
                {
                    "param": param,
                    "values": values,
                    "cmd_range": rng,
                    "dev_tid": tid or None,
                    "full": full.lower() == "y",
                    "stop_on_success": True,
                    "confirm": sure.lower() == "y",
                },
            )
        elif choice == "5":
            mode_peek({"file": ask("dump 目录", "aldes_dump")})
        elif choice == "6":
            mode_h5({"file": ask("dump 目录", "aldes_dump"), "dev_tid": None})
        elif choice == "7":
            mode_proto(api, {"dev_tid": None})
        elif choice == "8":
            api.resolve_dc()
            tid = ask("设备 ID（回车 = 第一台）", "")
            cmd = ask("cmdId", "2")
            data = ask("参数 JSON", '{"sw":1}')
            wait = ask("每种形态等几秒", "8")
            mode_try(api, {"dev_tid": tid or None, "cmd": cmd, "data": data, "wait": wait})
        else:
            log("无效选择")
        api.close()


def main() -> None:
    argv = sys.argv[1:]
    if not argv:
        log("Windows 上直接双击 aldes_probe.bat 更省事；这里是交互菜单模式")
        user = ask("AldesConnect 账号（手机号/邮箱）")
        password = ask("密码")
        pid = ask("企业 PID", DEFAULT_PID)
        api = Hekr(user, password, pid, "APP")
        try:
            api.login()
            interactive(api)
        finally:
            api.close()
        return

    # 命令行模式
    import argparse

    parser = argparse.ArgumentParser(description="Aldes cmdId 探测（纯标准库）")
    parser.add_argument("--user")
    parser.add_argument("--password")
    parser.add_argument("--pid", default=DEFAULT_PID)
    parser.add_argument("--transport", default="auto", choices=["auto", "wss", "ws", "tcp"])
    sub = parser.add_subparsers(dest="mode", required=True)

    p = sub.add_parser("dump")
    p.add_argument("--out", default="aldes_dump")
    p.add_argument("--try-api", dest="try_api", action="store_true",
                   help="额外试探协议模板接口")
    p = sub.add_parser("watch")
    p.add_argument("--seconds", type=int, default=120)
    p = sub.add_parser("send")
    p.add_argument("--cmd", type=int, required=True)
    p.add_argument("--data")
    p.add_argument("--dev-tid")
    p.add_argument("--full", action="store_true", help="带上其它可写字段整帧下发")
    p = sub.add_parser("peek")
    p.add_argument("--file", default="aldes_dump", help="aldes_dump 目录或 devices.json 路径")
    p = sub.add_parser("h5")
    p.add_argument("--file", default="aldes_dump")
    p.add_argument("--dev-tid")
    p.add_argument("--max-scripts", dest="max_scripts", type=int, default=6)
    p = sub.add_parser("try")
    p.add_argument("--dev-tid")
    p.add_argument("--cmd", type=int, default=2)
    p.add_argument("--data", default='{"sw":1}')
    p.add_argument("--wait", type=float, default=8)
    p.add_argument("--seq", type=int)
    p.add_argument("--shapes", default="both,raw,json,none")
    p.add_argument("--out", default="aldes_dump")
    p = sub.add_parser("proto")
    p.add_argument("--dev-tid")
    p.add_argument("--out", default="aldes_dump")
    p = sub.add_parser("sweep")
    p.add_argument("--param", required=True)
    p.add_argument("--values", required=True)
    p.add_argument("--cmd-range", required=True)
    p.add_argument("--dev-tid")
    p.add_argument("--full", action="store_true", help="带上其它可写字段整帧下发")
    p.add_argument("--confirm", action="store_true")
    p.add_argument("--no-stop-on-success", dest="stop_on_success",
                   action="store_false", help="命中后继续扫完")

    args = parser.parse_args(argv)
    if args.mode == "peek":
        mode_peek(vars(args))
        return
    if args.mode == "h5":
        mode_h5(vars(args))
        return
    user = args.user or ask("AldesConnect 账号")
    password = args.password or ask("密码")
    api = Hekr(user, password, args.pid, "APP")
    try:
        api.login()
        api.resolve_dc()
        {
            "dump": mode_dump,
            "watch": mode_watch,
            "send": mode_send,
            "sweep": mode_sweep,
            "proto": mode_proto,
            "try": mode_try,
        }[args.mode](api, vars(args))
    finally:
        api.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
    except Exception as exc:  # noqa: BLE001
        log(f"出错：{exc}")
        sys.exit(1)
