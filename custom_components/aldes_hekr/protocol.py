"""氦氪协议模板：把「参数 dict」编成 MCU 认的 raw 帧。

Monet 的 `workModeType` 是 `JSON_TRANSPARENT`——App（H5 `aidishi-ctrl`）下发时
并不是把 `{"cmdId":2,"sw":1}` 直接丢给云端，而是先按产品协议模板编出一串十六进制
字节，整个塞进 `data.raw`：

    $hekr.send({cmdTag:"setSw", sw:1})
      → 模板把 cmdTag 翻成 cmdId，再编帧
      → appSend params.data = {"raw":"48070130020183"}

帧格式（从 @hekr/sdk-web 的 JSON_TRANSPARENT 编码器逐行对出来的）：

    [0] 0x48                 帧头
    [1] 6 + 正文字节数        整帧长度（含头 5 字节和末尾 1 字节校验）
    [2] 0x02                 方向码：App 下发固定 2（SDK 的 at() 写死），设备上报是 0x01
    [3] seq                  序号 = 这条 appSend 的 msgId 低 8 位（云端按它匹配串口应答）
    [4] cmdId                命令号
    [5..] 正文字段            按模板 fields 顺序，大端，宽度 = dataLength
    [n] 校验和                前面所有字节求和取低 8 位

已用实测上报帧验证过这套算法（上报 cmdId=1 的帧长 34、校验 0x67 与求和一致）。
"""

from __future__ import annotations

import logging
from typing import Any

_LOGGER = logging.getLogger(__name__)

FRAME_HEAD = 0x48
# 第 3 个字节是方向码：SDK 的 at() 里写死 2（App 下发），设备上报用的是 1。
# 填错成 1 云端会直接回 code=1400014 desc=Frame parse error。
FRAME_DIR_DOWN = 0x02
BASE_LEN = 6  # 4 字节帧头 + cmdId 1 字节 + 校验 1 字节


class ProtocolTemplate:
    """一个产品的协议模板。接口给的原始 JSON 结构是 {protocol: {cmdId: {...}}}。"""

    def __init__(self, data: dict[str, Any] | None) -> None:
        protocol: dict[str, Any] = {}
        if isinstance(data, dict):
            inner = data.get("protocol")
            protocol = inner if isinstance(inner, dict) else data

        self.cmds: dict[int, dict[str, Any]] = {}
        self.fields: dict[str, dict[str, Any]] = {}
        self.tag_map: dict[str, int] = {}

        for key, cmd in protocol.items():
            if not isinstance(cmd, dict):
                continue
            try:
                cmd_id = int(cmd.get("cmdId", key))
            except (TypeError, ValueError):
                continue
            names = [
                f.get("name")
                for f in (cmd.get("fields") or [])
                if isinstance(f, dict) and f.get("name")
            ]
            # 同一字段名在不同命令里位宽可能不同（比如 flag_Tm），按命令各自记一份
            field_meta: dict[str, dict[str, Any]] = {}
            for field in cmd.get("fields") or []:
                if isinstance(field, dict) and field.get("name"):
                    field_meta.setdefault(str(field["name"]), field)
                    self.fields.setdefault(str(field["name"]), field)

            self.cmds[cmd_id] = {
                "cmdId": cmd_id,
                "cmdTag": cmd.get("cmdTag"),
                "frameType": cmd.get("frameType"),
                "fields": names,
                "field_meta": field_meta,
            }
            tag = cmd.get("cmdTag")
            if tag:
                self.tag_map[str(tag)] = cmd_id

    # ------------------------------------------------------------------ 查询

    @property
    def is_usable(self) -> bool:
        return bool(self.cmds)

    def cmd(self, cmd_id: int | str) -> dict[str, Any] | None:
        try:
            return self.cmds.get(int(cmd_id))
        except (TypeError, ValueError):
            return None

    def cmd_by_tag(self, tag: str) -> dict[str, Any] | None:
        cmd_id = self.tag_map.get(tag)
        if cmd_id is None:
            return None
        return self.cmds.get(cmd_id)

    def is_downlink(self, cmd_id: int) -> bool:
        cmd = self.cmd(cmd_id)
        return bool(cmd) and cmd.get("frameType") != 1

    # ------------------------------------------------------------------ 编帧

    def _number(self, value: Any, meta: dict[str, Any]) -> int:
        """把用户给的值收敛到协议允许的范围。"""
        enumeration = meta.get("enumeration") or []
        candidates = [e.get("value") for e in enumeration if isinstance(e, dict)]
        if value is None:
            if candidates:
                return int(candidates[0])
            return int(meta.get("minValue") or 0)
        try:
            number = int(round(float(value)))
        except (TypeError, ValueError):
            number = 0
        if candidates and number not in candidates:
            _LOGGER.warning("取值 %s 不在协议枚举 %s 内，按协议改成 %s", number, candidates, candidates[0])
            return int(candidates[0])
        low = meta.get("minValue")
        high = meta.get("maxValue")
        if isinstance(low, (int, float)) and number < low:
            number = int(low)
        if isinstance(high, (int, float)) and number > high:
            number = int(high)
        return number

    def build_raw(
        self,
        cmd_id: int,
        values: dict[str, Any] | None = None,
        seq: int = 0,
    ) -> str | None:
        """编出一帧 raw（十六进制字符串）。模板缺失、命令不是下行或缺字段时返回 None。"""
        cmd = self.cmd(cmd_id)
        if not cmd:
            return None
        # 上行（设备上报）命令不能当控制指令下发
        if cmd.get("frameType") == 1:
            return None

        field_meta = cmd.get("field_meta") or {}
        values = values or {}
        body: list[int] = []
        for name in cmd.get("fields") or []:
            meta = field_meta.get(name) or self.fields.get(name) or {}
            try:
                length = int(meta.get("dataLength") or 1)
            except (TypeError, ValueError):
                length = 1
            length = max(1, length)
            data_type = str(meta.get("dataType") or "NUMBER").upper()

            if data_type == "STRING":
                text = "" if values.get(name) is None else str(values.get(name))
                codes = [ord(ch) & 0xFF for ch in text][:length]
                body.extend(codes + [0] * (length - len(codes)))
            else:
                number = self._number(values.get(name), meta)
                body.extend((number >> (8 * (length - 1 - i))) & 0xFF for i in range(length))

        frame = [FRAME_HEAD, (BASE_LEN + len(body)) & 0xFF, FRAME_DIR_DOWN,
                 int(seq) & 0xFF, int(cmd_id) & 0xFF]
        frame.extend(body)
        frame.append(sum(frame) & 0xFF)
        # SDK 给的是小写十六进制，跟着它走
        return "".join(f"{byte:02x}" for byte in frame)

    def describe(self) -> str:
        """人看的一行摘要，方便日志排查。"""
        down = {
            tag: cmd_id
            for tag, cmd_id in sorted(self.tag_map.items(), key=lambda kv: kv[1])
            if self.cmds.get(cmd_id, {}).get("frameType") != 1
        }
        return f"{len(self.cmds)} 条命令，下行 {down}"
