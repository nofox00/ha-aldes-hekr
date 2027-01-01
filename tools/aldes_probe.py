#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Aldes / 氦氪云 控制协议探测工具（独立脚本，不依赖 HA）。

用途：REST 只能读，写操作必须走 WebSocket 的 appSend。而 appSend 需要产品的
cmdId，cmdId 是每个产品在云控制台上单独定义的，没有任何公开文档可查。这个
脚本把「读 + 连 + 试」三件事做在一个文件里，用来把 cmdId 试出来。

四种模式：

  dump   登录 + 拉设备列表和快照，原文写文件，并自动找可能藏着 cmdId 的字段
  watch  连上 APP 长连接，把收到的每一帧都打出来（这期间你可以操作 App/面板）
  send   发一条 appSend，看云端应答和随后的状态变化
  sweep  按范围灌 cmdId，自动逐条对比状态有没有变，把有反应的那条找出来

运行环境：装了 aiohttp 的 Python 3.9+。最省事是在 HA 容器里跑：

  docker cp aldes_probe.py homeassistant:/tmp/
  docker exec -it homeassistant python3 /tmp/aldes_probe.py dump -c /tmp/probe.json

用法示例：

  python3 aldes_probe.py dump  -c probe.json
  python3 aldes_probe.py watch -c probe.json --seconds 120
  python3 aldes_probe.py send  -c probe.json --cmd 2 --data '{"sw":1}'
  python3 aldes_probe.py sweep -c probe.json --param sw --values 0,1 --cmd-range 1-10
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

try:
    import aiohttp
except ImportError:  # pragma: no cover
    print("缺少 aiohttp：pip install aiohttp")
    sys.exit(1)

BASE_UAA = "https://uaa-openapi.hekr.me"
BASE_USER = "https://user-openapi.hekr.me"
INFO_HOST, INFO_PORT = "info.hekr.me", 91
WS_PORT = 186
FALLBACK_WS = ["wss://asia-app.hekr.me:186", "wss://app.hekr.me:186"]
TIMEOUT = 20


def ts() -> str:
    return time.strftime("%H:%M:%S")


def log(msg: str) -> None:
    print(f"[{ts()}] {msg}", flush=True)


# ---------------------------------------------------------------- 云端 REST


class Hekr:
    def __init__(self, user: str, password: str, pid: str, client: str) -> None:
        self.user = user
        self.password = password
        self.pid = pid
        self.client = client
        self.token: str | None = None
        self.refresh_token: str | None = None
        self.session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> "Hekr":
        self.session = aiohttp.ClientSession()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self.session:
            await self.session.close()

    async def login(self) -> str:
        assert self.session
        async with self.session.post(
            f"{BASE_UAA}/login",
            json={
                "username": self.user,
                "password": self.password,
                "pid": self.pid,
                "clientType": self.client,
            },
            timeout=TIMEOUT,
        ) as resp:
            body = await resp.text()
            if resp.status != 200:
                raise SystemExit(f"登录失败 HTTP {resp.status}: {body[:300]}")
            data = json.loads(body)
        self.token = data.get("access_token")
        self.refresh_token = data.get("refresh_token")
        if not self.token:
            raise SystemExit(f"登录响应里没有 access_token: {body[:300]}")
        log(f"登录成功，有效期 {data.get('expires_in')} 秒")
        return self.token

    async def get(self, path: str) -> Any:
        assert self.session
        headers = {"Authorization": f"Bearer {self.token}"}
        async with self.session.get(
            f"{BASE_USER}{path}", headers=headers, timeout=TIMEOUT
        ) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise SystemExit(f"GET {path} → HTTP {resp.status}: {text[:300]}")
            return json.loads(text)

    async def devices(self) -> list[dict]:
        return await self.get("/device?page=0&size=20")

    async def snapshots(self) -> list[dict]:
        return await self.get("/devSnapshot?page=0&size=20")

    # ------------------------------------------------------------ WS

    async def resolve_ws_url(self) -> str:
        writer = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(INFO_HOST, INFO_PORT), timeout=8
            )
            writer.write(b'{"action":"getAppDomain"}\n')
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=8)
            info = json.loads(line.decode(errors="ignore") or "{}")
            dc = info.get("dcInfo") or {}
            area = dc.get("area") or "asia"
            domain = dc.get("domain") or "hekr.me"
            log(f"数据中心：{dc.get('dc')} / {area} / {domain}")
            return f"wss://{area}-app.{domain}:{WS_PORT}"
        except Exception as err:  # noqa: BLE001
            log(f"解析数据中心失败（{err}），用兜底地址")
            return FALLBACK_WS[0]
        finally:
            if writer is not None:
                with contextlib.suppress(Exception):
                    writer.close()

    async def open_ws(self, on_frame=None) -> tuple[aiohttp.ClientWebSocketResponse, str]:
        assert self.session
        url = await self.resolve_ws_url()
        app_tid = uuid.uuid4().hex
        log(f"连接 {url}")
        ws = await self.session.ws_connect(url, heartbeat=30, timeout=TIMEOUT, max_msg_size=0)
        await ws.send_str(
            json.dumps(
                {
                    "msgId": 1,
                    "action": "appLogin",
                    "params": {"appTid": app_tid, "token": self.token},
                }
            )
        )
        raw = await asyncio.wait_for(ws.receive(), timeout=15)
        if raw.type is not aiohttp.WSMsgType.TEXT:
            raise SystemExit(f"appLogin 没有文本应答：{raw.type}")
        resp = json.loads(raw.data)
        log(f"appLogin ⇒ {resp}")
        if resp.get("code") != 200:
            raise SystemExit("appLogin 失败，检查 token / 账号是否被别的端顶掉")
        return ws, app_tid

    async def app_send(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        app_tid: str,
        dev_tid: str,
        ctrl_key: str,
        data: dict,
        msg_id: int = 100,
    ) -> dict:
        frame = {
            "msgId": msg_id,
            "action": "appSend",
            "params": {
                "devTid": dev_tid,
                "ctrlKey": ctrl_key,
                "appTid": app_tid,
                "data": data,
            },
        }
        log(f"→ appSend {json.dumps(data, ensure_ascii=False)}")
        await ws.send_str(json.dumps(frame, ensure_ascii=False))
        deadline = time.time() + 10
        while time.time() < deadline:
            msg = await asyncio.wait_for(ws.receive(), timeout=deadline - time.time())
            if msg.type is not aiohttp.WSMsgType.TEXT:
                continue
            for line in msg.data.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    got = json.loads(line)
                except ValueError:
                    continue
                if got.get("action") == "devSend":
                    log(f"← devSend {json.dumps(got.get('params', {}).get('data'), ensure_ascii=False)}")
                    continue
                if got.get("msgId") == msg_id:
                    return got
        return {"code": -1, "desc": "超时未收到 appSendResp"}


# ---------------------------------------------------------------- 状态提取


def flatten(snapshot: dict) -> dict:
    out = {}
    for key, value in snapshot.items():
        out[key] = value.get("currentValue") if isinstance(value, dict) else value
    return out


def state_of(dev_tid: str, snaps: list[dict]) -> dict:
    for snap in snaps:
        if snap.get("devTid") == dev_tid:
            return flatten(snap.get("snapshot") or {})
    return {}


def find_cmd_id_hints(snaps: list[dict]) -> None:
    """快照里每个参数的内层字典如果有 cmdId 之类字段，那就是下发命令号。"""
    hints: dict[str, set] = {}
    for snap in snaps:
        for key, value in (snap.get("snapshot") or {}).items():
            if not isinstance(value, dict):
                continue
            for inner_key, inner_val in value.items():
                if "cmd" in inner_key.lower():
                    hints.setdefault(f"{key}.{inner_key}", set()).add(inner_val)
    if hints:
        log(">>> 快照里发现命令号线索：")
        for key, vals in hints.items():
            log(f"    {key} = {sorted(vals)}")
    else:
        log("快照里没有 cmdId 字段，命令号需要手工试（用 sweep 模式）")


# ---------------------------------------------------------------- 模式


async def mode_dump(args: argparse.Namespace) -> None:
    async with Hekr(args.user, args.password, args.pid, args.client) as api:
        await api.login()
        devices = await api.devices()
        snaps = await api.snapshots()

        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "devices.json").write_text(
            json.dumps(devices, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out_dir / "snapshots.json").write_text(
            json.dumps(snaps, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        log(f"已写出 {out_dir}/devices.json 和 snapshots.json")

        for dev in devices:
            tid = dev.get("devTid")
            name = dev.get("deviceName")
            ctrl_key = dev.get("ctrlKey")
            log(f"\n设备 {tid}  {name}")
            log(f"  ctrlKey: {ctrl_key}")
            log(f"  online : {dev.get('online')}")
            params = state_of(tid, snaps)
            log(f"  参数 {len(params)} 个：")
            for key, val in params.items():
                log(f"    {key:<16} = {val}")

        find_cmd_id_hints(snaps)

        # 顺带看看设备对象里有没有功能/协议定义
        sample = devices[0] if devices else {}
        extra = [k for k in sample if k not in
                 ("devTid", "deviceName", "ctrlKey", "online", "model", "productName")]
        if extra:
            log(f"\n设备对象里还有这些字段：{extra}")
            log("若有 functions / protocol 之类，先看 devices.json 里它们的内容")


async def mode_watch(args: argparse.Namespace) -> None:
    async with Hekr(args.user, args.password, args.pid, args.client) as api:
        await api.login()
        ws, app_tid = await api.open_ws()
        log(f"appTid = {app_tid}，开始监听 {args.seconds} 秒")
        log("现在去操作 App 或墙上面板，观察这里的输出")
        deadline = time.time() + args.seconds
        while time.time() < deadline:
            try:
                msg = await asyncio.wait_for(ws.receive(), timeout=max(1, deadline - time.time()))
            except asyncio.TimeoutError:
                break
            if msg.type is not aiohttp.WSMsgType.TEXT:
                log(f"连接结束：{msg.type}")
                break
            for line in msg.data.splitlines():
                if line.strip():
                    log(f"← {line.strip()}")
        await ws.close()


async def mode_send(args: argparse.Namespace) -> None:
    payload = {"cmdId": args.cmd}
    if args.data:
        payload.update(json.loads(args.data))

    async with Hekr(args.user, args.password, args.pid, args.client) as api:
        await api.login()
        devices = await api.devices()
        snaps = await api.snapshots()

        targets = [d for d in devices if not args.dev_tid or d.get("devTid") == args.dev_tid]
        if not targets:
            raise SystemExit("没有匹配的设备")

        ws, app_tid = await api.open_ws()
        for dev in targets:
            tid = dev["devTid"]
            before = state_of(tid, snaps)
            log(f"\n设备 {tid}，下发前：{json.dumps(before, ensure_ascii=False)}")
            resp = await api.app_send(ws, app_tid, tid, dev["ctrlKey"], payload)
            log(f"appSendResp ⇒ {resp.get('code')} {resp.get('desc')}")
            await asyncio.sleep(3)
            after_snaps = await api.snapshots()
            after = state_of(tid, after_snaps)
            if after == before:
                log("状态没有变化（cmdId/参数名可能不对，或设备没执行）")
            else:
                diff = {k: (before.get(k), v) for k, v in after.items() if before.get(k) != v}
                log(f">>> 状态变了：{json.dumps(diff, ensure_ascii=False)}")
        await ws.close()


async def mode_sweep(args: argparse.Namespace) -> None:
    """按 cmdId 范围逐条灌，自动对比状态看哪条有反应。"""
    param = args.param
    values = [v.strip() for v in args.values.split(",")]
    start, end = (int(x) for x in args.cmd_range.split("-"))
    if not args.confirm:
        log(f"即将对参数 {param} 依次发送 cmdId {start}..{end}，取值 {values}")
        log("这会真的操作设备。确认请加 --confirm")
        return

    async with Hekr(args.user, args.password, args.pid, args.client) as api:
        await api.login()
        devices = await api.devices()
        if not devices:
            raise SystemExit("账号下没有设备")
        dev = devices[0] if not args.dev_tid else next(
            d for d in devices if d.get("devTid") == args.dev_tid
        )
        tid = dev["devTid"]

        ws, app_tid = await api.open_ws()
        baseline = state_of(tid, await api.snapshots())
        log(f"基线 {param} = {baseline.get(param)}")

        for cmd_id in range(start, end + 1):
            for value in values:
                try:
                    value_typed: Any = int(value)
                except ValueError:
                    value_typed = value
                resp = await api.app_send(
                    ws, app_tid, tid, dev["ctrlKey"], {"cmdId": cmd_id, param: value_typed}
                )
                code = resp.get("code")
                await asyncio.sleep(2.5)
                now = state_of(tid, await api.snapshots())
                changed = now.get(param) != baseline.get(param)
                flag = "★ 有反应" if changed else ""
                log(
                    f"cmdId={cmd_id:<3} {param}={value_typed!r:<6} code={code} "
                    f"现值={now.get(param)} {flag}"
                )
                if changed:
                    baseline = now
        await ws.close()


# ---------------------------------------------------------------- 入口


def main() -> None:
    parser = argparse.ArgumentParser(description="Aldes / 氦氪云 控制协议探测")
    parser.add_argument("-c", "--config", help="JSON 配置文件（user/password/pid/client）")
    parser.add_argument("--user")
    parser.add_argument("--password")
    parser.add_argument("--pid", default="01665905908")
    parser.add_argument("--client", default="APP")

    sub = parser.add_subparsers(dest="mode", required=True)

    p_dump = sub.add_parser("dump", help="导出设备与快照原文")
    p_dump.add_argument("--out", default="aldes_dump")

    p_watch = sub.add_parser("watch", help="监听 APP 通道的所有帧")
    p_watch.add_argument("--seconds", type=int, default=120)

    p_send = sub.add_parser("send", help="发一条 appSend")
    p_send.add_argument("--cmd", type=int, required=True)
    p_send.add_argument("--data", help='JSON，例如 \'{"sw":1}\'')
    p_send.add_argument("--dev-tid")

    p_sweep = sub.add_parser("sweep", help="按 cmdId 范围试出有反应的那条")
    p_sweep.add_argument("--param", required=True, help="要动的参数名，例如 sw")
    p_sweep.add_argument("--values", required=True, help="要试的取值，例如 0,1")
    p_sweep.add_argument("--cmd-range", required=True, help="cmdId 范围，例如 1-10")
    p_sweep.add_argument("--dev-tid")
    p_sweep.add_argument("--confirm", action="store_true")

    args = parser.parse_args()

    if args.config:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        for key in ("user", "password", "pid", "client"):
            if getattr(args, key, None) in (None, parser.get_default(key)):
                if key in cfg:
                    setattr(args, key, cfg[key])
    if not args.user or not args.password:
        parser.error("需要账号和密码（--user/--password 或 -c 配置文件）")

    runner = {
        "dump": mode_dump,
        "watch": mode_watch,
        "send": mode_send,
        "sweep": mode_sweep,
    }[args.mode]
    asyncio.run(runner(args))


if __name__ == "__main__":
    main()
