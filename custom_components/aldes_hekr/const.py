"""Constants for the Aldes (HEKR cloud) integration."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfTemperature, PERCENTAGE, CONCENTRATION_MICROGRAMS_PER_CUBIC_METER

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
        "unit": CONCENTRATION_MICROGRAMS_PER_CUBIC_METER,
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
