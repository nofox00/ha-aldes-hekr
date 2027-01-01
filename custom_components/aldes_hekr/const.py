"""Constants for the Aldes (HEKR cloud) integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfTemperature, PERCENTAGE, UnitOfDensity

DOMAIN = "aldes_hekr"

CONF_PID = "pid"
CONF_CLIENT_TYPE = "client_type"
CONF_SCAN_INTERVAL = "scan_interval"

# AldesConnect CN 内置的企业 PID（从 App 的内置前端包里取出的）
DEFAULT_PID = "01665905908"
DEFAULT_CLIENT_TYPE = "APP"
DEFAULT_SCAN_INTERVAL = 60
MIN_SCAN_INTERVAL = 30

BASE_UAA = "https://uaa-openapi.hekr.me"
BASE_USER = "https://user-openapi.hekr.me"
BASE_CONSOLE = "https://console-openapi.hekr.me"

# 产品协议模板：cmdTag → cmdId 的唯一权威来源
PROTOCOL_TEMPLATE_PATH = "/external/device/protocolTemplate"
# 模板里的「立即上报」命令，发一条空指令让设备立刻推 devSend
QUERY_DEV_TAG = "queryDev"

# Aldes Monet 上报的温度是「摄氏度 + 100」，用于支持零下
TEMPERATURE_OFFSET = 100

# 每个字段：name 用于实体名，offset 是要减掉的偏移，enabled 表示默认是否启用
FIELD_MAP = {
    "temp": {
        "name": "室内温度",
        "device_class": SensorDeviceClass.TEMPERATURE,
        "unit": UnitOfTemperature.CELSIUS,
        "state_class": SensorStateClass.MEASUREMENT,
        "offset": TEMPERATURE_OFFSET,
        "icon": None,
        "enabled": True,
    },
    "rh": {
        "name": "湿度",
        "device_class": SensorDeviceClass.HUMIDITY,
        "unit": PERCENTAGE,
        "state_class": SensorStateClass.MEASUREMENT,
        "offset": 0,
        "icon": None,
        "enabled": True,
    },
    "pm25": {
        "name": "PM2.5",
        "device_class": SensorDeviceClass.PM25,
        "unit": UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
        "state_class": SensorStateClass.MEASUREMENT,
        "offset": 0,
        "icon": None,
        "enabled": True,
    },
    "voc": {
        "name": "VOC 等级",
        "device_class": None,
        "unit": None,
        "state_class": SensorStateClass.MEASUREMENT,
        "offset": 0,
        "icon": "mdi:chemical-weapon",
        "enabled": True,
    },
    "airValve_temp": {
        "name": "送风温度",
        "device_class": SensorDeviceClass.TEMPERATURE,
        "unit": UnitOfTemperature.CELSIUS,
        "state_class": SensorStateClass.MEASUREMENT,
        "offset": TEMPERATURE_OFFSET,
        "icon": None,
        "enabled": True,
    },
    "exhaust_temp": {
        "name": "排风温度",
        "device_class": SensorDeviceClass.TEMPERATURE,
        "unit": UnitOfTemperature.CELSIUS,
        "state_class": SensorStateClass.MEASUREMENT,
        "offset": TEMPERATURE_OFFSET,
        "icon": None,
        "enabled": True,
    },
    "filter": {
        "name": "滤网剩余",
        "device_class": None,
        "unit": PERCENTAGE,
        "state_class": SensorStateClass.MEASUREMENT,
        "offset": 0,
        "icon": "mdi:air-filter",
        "enabled": True,
    },
    # 以下默认不启用，需要时在实体列表里手动打开
    "speed": {
        "name": "风速档位",
        "device_class": None,
        "unit": None,
        "state_class": SensorStateClass.MEASUREMENT,
        "offset": 0,
        "icon": "mdi:fan",
        "enabled": False,
    },
    "mode": {
        "name": "运行模式",
        "device_class": None,
        "unit": None,
        "state_class": None,
        "offset": 0,
        "icon": "mdi:cog",
        "enabled": False,
    },
    "sw": {
        "name": "开关状态",
        "device_class": None,
        "unit": None,
        "state_class": None,
        "offset": 0,
        "icon": "mdi:power",
        "enabled": False,
    },
}

# 已知无效、不创建的字段
IGNORED_FIELDS = {"co2", "aq", "AQ"}

# ======================================================================
# 控制部分
# ======================================================================
#
# 写操作只有一条路：WebSocket 上的 appSend。
#   {"action":"appSend","params":{"devTid":..,"ctrlKey":..,"appTid":..,
#     "data":{"cmdId":N,"sw":1}}}
#
# cmdId 是产品级的（不同产品不同），必须实测。三种拿法：
#   1. 看 /devSnapshot 里每个参数是否带 cmdId 字段（有就直接是它）
#   2. 用 tools/aldes_probe.py --watch 抓 devSend，上报帧里的 cmdId 是「上报命令」，
#      下发命令通常是它 ±1，逐个试
#   3. 用服务 aldes_hekr.send_command 在开发者工具里逐条试，看设备有没有反应
#
# ======================================================================
# AldesConnect 的 App 控制页是 H5（aidishi-ctrl），它下发的不是 cmdId 而是 cmdTag：
#     $hekr.send({cmdTag:"setSw", sw:1})
#     $hekr.send({cmdTag:"setSpeed", speed:2})
#     $hekr.send({cmdTag:"setMode", mode:2})
#     $hekr.send({cmdTag:"setAntifreeze_Sw", antifreeze_Sw:1})
# SDK 再用产品协议模板把 cmdTag 翻成 cmdId 发给云端。模板地址：
#     GET https://console-openapi.hekr.me/external/device/protocolTemplate
#         Authorization: Bearer <token>
#         X-Hekr-ProdPubKey: <device.productPublicKey>
# tools/aldes_cmd_probe.py 的 proto 模式会自动把它打印成下面这张表，照抄即可。
# ======================================================================
# 实测值（2027-01-01，HVAC-4B，productPublicKey 以 …S0S9Wg6mAkpOJ 结尾）。
# 集成启动时会按每台设备自己的 productPublicKey 去云端取模板，取到就用云端的，
# 这张表只是「云端取不到」时的兜底。
CMD_TAG_MAP: dict[str, int] = {
    "queryDev": 0,          # 空载荷，让设备立刻上报一次
    "setSw": 2,             # {"sw": 0/1}
    "setMode": 3,           # {"mode": 0..3}  0自动 1手动 2睡眠 3定时
    "setSpeed": 4,          # {"speed": 1..4}
    "setAntifreeze_Sw": 5,  # {"antifreeze_Sw": 0/1}
    "setTm": 6,             # 单次定时（仅 4B）
    "setFilterSw": 7,       # {"filter_Sw": 1}
    "setFilter": 8,         # {"filter_Set": 30 的倍数}
    "queryTiming": 11,      # {"timing": 1} → 触发 reportTiming
    "setPressureBalance": 12,
    "queryTm": 14,
    "setSleepTiming": 15,   # sleepStart_H/M + sleepOff_H/M + sleepEnable_Sw
}

# 兜底：所有控制项共用一个号（只有确实共用时才填）
DEFAULT_SET_CMD_ID: int | None = None

# 每个可写参数：platform 决定生成什么实体
#   switch  —— 二值，on/off 各对应一个数值
#   select  —— 多档，options 是 {上报值: 显示名}
# cmd_tag 由 CMD_TAG_MAP 解析成 cmdId；也可以在单项上直接写死 cmd_id（优先级更高）
CONTROL_MAP: dict[str, dict] = {
    "sw": {
        "platform": "switch",
        "name": "电源",
        "cmd_tag": "setSw",
        "cmd_id": None,
        "on_value": 1,
        "off_value": 0,
        "icon": "mdi:power",
    },
    "speed": {
        "platform": "select",
        "name": "风速档位",
        "cmd_tag": "setSpeed",
        "cmd_id": None,
        # 来自 H5 的 speedMap；另外实测确认：关机时仍保留设定档位
        "options": {1: "1 档", 2: "2 档", 3: "3 档", 4: "4 档"},
        "icon": "mdi:fan",
        # H5 里 speedDisabled = antifreeze || mode === 0：这两种状态下设备不吃风速指令
        "guard": {
            "when": {"mode": 0, "antifreeze_Sw": 1},
            "message": "自动模式或开启防冻循环时设备会锁定风速，请先切到手动/睡眠/定时并关闭防冻循环",
        },
    },
    "mode": {
        "platform": "select",
        "name": "运行模式",
        "cmd_tag": "setMode",
        "cmd_id": None,
        # 来自 H5 的 modeMap（0 自动 / 1 手动 / 2 睡眠 / 3 定时）
        "options": {0: "自动", 1: "手动", 2: "睡眠", 3: "定时"},
        "icon": "mdi:cog",
    },
    "antifreeze_Sw": {
        "platform": "switch",
        "name": "防冻循环",
        "cmd_tag": "setAntifreeze_Sw",
        "cmd_id": None,
        "on_value": 1,
        "off_value": 0,
        "icon": "mdi:snowflake",
    },
}

# 控制下发后等多久去拉一次快照（devSend 通常更快，这是兜底）
CONTROL_REFRESH_DELAY = 3
# queryDev 的 appSend 最多等多久应答（秒）；它只是催上报，等不到也不影响结果
POKE_TIMEOUT = 6

# 下发载荷形态。Monet 是 JSON_TRANSPARENT，App 实际发的是 {"raw": "<hex>"}，
# 只发 JSON 会被 MCU 静默丢掉。
#   "raw"  —— 只发 {"raw": "..."}，与 App 完全一致（默认，0.2.1 实测生效）
#   "both" —— {"cmdId":N, <param>:v, "raw":"..."}，两种都带
#   "json" —— 只发 {"cmdId":N, <param>:v}，0.2.0 老行为，MCU 不认，仅留作对照
RAW_MODE = "raw"

# ----------------------------------------------------------------------
# 下发结果判定
# ----------------------------------------------------------------------
#
# 氦氪云返回的 appSendResp.code 并不等于「设备执行了」：
#   * 200      —— 云端收到了主控（MCU）的串口应答帧（透传模式下 3 秒内按帧序号匹配 msgId）
#   * 2000105  —— 云端在 3 秒内没等到串口应答（uart timeout）。
#                 实测（2027-01-01，HVAC-4B）此时设备照样执行了指令：
#                 面板风速已切、随后 devSend 上报新档位，但 appSendResp 就是 2000105。
#                 官方文档只写了「透传模式下会等 MCU 串口应答帧(超时 3s)」，没把它定义为失败，
#                 所以集成把它当作「结果未知，以设备上报为准」，而不是报错。
#   * 14xxxxx  —— 协议/参数/权限类拒绝（1400014 帧解析错误、1400018 设备离线…），确定失败
#   * 其他     —— 统一按「不确定」处理，由 devSend / 快照裁定
APP_SEND_OK = "ok"
APP_SEND_PENDING = "pending"
APP_SEND_FAILED = "failed"

# 乐观更新（先改界面，等设备确认）的确认窗口，单位秒。
# 窗口内设备上报了下发值 → 确认；上报了别的值（且已过 CONFLICT_GRACE）→ 回滚；
# 窗口结束仍无定论 → 回滚并记一条 warning。
OPTIMISTIC_TIMEOUT = 15
# 刚下发后的这段时间里，设备可能还在报「改之前」的旧值，先不据此回滚
CONFLICT_GRACE = 4.0


def classify_app_send_resp(code: Any, desc: Any = "") -> str:
    """把 appSendResp 的 code/desc 归成 ok / pending / failed 三类。"""
    try:
        number = int(code)
    except (TypeError, ValueError):
        number = None

    if number == 200:
        return APP_SEND_OK

    text = str(desc or "").lower()

    if number is not None:
        # 1400000~1499999：设备/APP 通道的确定性拒绝（帧错、参数越界、设备离线、未登录…）
        if 1400000 <= number < 1500000:
            return APP_SEND_FAILED
        # 1500000/1500001：云端内部错误 / 链路错误，送达与否未知
        if number in (1500000, 1500001):
            return APP_SEND_PENDING
        # 2000000~2999999：平台层状态码，实测 2000105 uart timeout，指令已送达但没等到回执
        if 2000000 <= number < 3000000:
            return APP_SEND_PENDING
        # 5xxxxxx / 6xxxxxx / 8xxxxxx：用户接口、企业接口的拒绝
        if 5000000 <= number < 9000000:
            return APP_SEND_FAILED

    if "timeout" in text:
        return APP_SEND_PENDING
    # 说不清的码一律不判死，交给设备上报
    return APP_SEND_PENDING


def resolve_cmd_id(meta: dict, device_map: dict[str, int] | None = None) -> int | None:
    """单个控制项的命令 ID。

    优先级：单项写死 > 该设备从云上取回的模板 > 全局兜底表（仅当这台设备没有模板时）。
    有模板就只信模板：模板里没有的 cmdTag 视为该机型不支持，不借用别的产品的命令号。
    """
    if meta.get("cmd_id") is not None:
        return meta["cmd_id"]
    tag = meta.get("cmd_tag")
    if tag:
        if device_map:
            # 注意不能用 truthy 判断：queryDev 的 cmdId 就是 0
            return device_map.get(tag)
        if CMD_TAG_MAP.get(tag) is not None:
            return CMD_TAG_MAP[tag]
    return DEFAULT_SET_CMD_ID
