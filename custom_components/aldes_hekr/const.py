"""Constants for the Aldes (HEKR cloud) integration."""

from __future__ import annotations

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


def resolve_cmd_id(meta: dict, device_map: dict[str, int] | None = None) -> int | None:
    """单个控制项的命令 ID。

    优先级：单项写死 > 该设备从云上取回的模板 > const.py 里手填的 CMD_TAG_MAP > 全局默认。
    """
    if meta.get("cmd_id"):
        return meta["cmd_id"]
    tag = meta.get("cmd_tag")
    if tag:
        if device_map and device_map.get(tag):
            return device_map[tag]
        if CMD_TAG_MAP.get(tag):
            return CMD_TAG_MAP[tag]
    return DEFAULT_SET_CMD_ID
