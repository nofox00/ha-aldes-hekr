"""可写实体共用的底座：设备信息、参数取值、下发指令与结果判定。"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    APP_SEND_FAILED,
    APP_SEND_OK,
    DOMAIN,
    RAW_MODE,
    classify_app_send_resp,
)
from .coordinator import AldesCoordinator
from .ws import HekrWsError

_LOGGER = logging.getLogger(__name__)


def build_device_info(dev_tid: str, dev: dict[str, Any]) -> DeviceInfo:
    """所有平台共用同一套设备信息，避免一个设备被识别成多台。"""
    name = dev.get("deviceName") or dev_tid
    product = dev.get("productName")
    if isinstance(product, dict):
        product = product.get("zh_CN") or product.get("en_US")

    return DeviceInfo(
        identifiers={(DOMAIN, dev_tid)},
        name=name,
        manufacturer="Aldes",
        model=dev.get("model") or product or "Monet",
    )


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class AldesControlEntity(CoordinatorEntity[AldesCoordinator]):
    """能向设备下发指令的实体。

    下发流程：
      1. 先做乐观更新（界面立刻显示目标值）
      2. 走 appSend 下发
      3. 按 appSendResp 分类：
           ok        → 等设备上报确认
           pending   → 云端没等到串口回执（如 2000105 uart timeout），设备很可能已执行，
                       同样等设备上报确认（窗口到了会自己回滚）
           failed    → 立即回滚并抛 HomeAssistantError
      4. 无论哪种结果，只要指令发出去了，就催一次 queryDev 并安排延迟拉快照
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: AldesCoordinator,
        dev_tid: str,
        dev: dict[str, Any],
        key: str,
        meta: dict[str, Any],
        cmd_id: int,
    ) -> None:
        super().__init__(coordinator)
        self._dev_tid = dev_tid
        self._key = key
        self._meta = meta
        self._cmd_id = cmd_id

        self._attr_name = meta.get("name") or key
        self._attr_unique_id = f"{dev_tid}_{key}_control"
        if meta.get("icon"):
            self._attr_icon = meta["icon"]
        self._attr_device_info = build_device_info(dev_tid, dev)
        # 「云端没回执但指令已送达」这类提示每个实体只报一次，避免刷屏
        self._indeterminate_notice = False

    # ------------------------------------------------------------------ 数据

    @property
    def _params(self) -> dict[str, Any]:
        """生效中的参数（真实值 + 尚未确认的乐观值）。"""
        if not self.coordinator.data:
            return {}
        return (self.coordinator.data.get("params") or {}).get(self._dev_tid) or {}

    @property
    def _ctrl_key(self) -> str | None:
        if not self.coordinator.data:
            return None
        dev = (self.coordinator.data.get("devices") or {}).get(self._dev_tid) or {}
        return dev.get("ctrlKey")

    @property
    def available(self) -> bool:
        return super().available and self._key in self._params

    # ------------------------------------------------------------------ 下发

    def _guard_message(self) -> str | None:
        """设备侧的联动锁（例如自动模式下风速不可调）——命中时直接拦住，不下发。"""
        guard = self._meta.get("guard") or {}
        when = guard.get("when") or {}
        for key, blocked in when.items():
            current = _as_int(self._params.get(key))
            if current is not None and current == _as_int(blocked):
                return str(
                    guard.get("message")
                    or f"{self._attr_name} 当前受设备联动限制，无法调整"
                )
        return None

    def _build_payload(self, cmd_id: int, value: Any, seq: int) -> dict[str, Any]:
        """按 RAW_MODE 组下发载荷。

        Monet 是 JSON_TRANSPARENT：App 实际只发 {"raw":"<hex>"}，MCU 不认纯 JSON。
        seq 必须是这条 appSend 的 msgId（云端按它匹配 MCU 串口应答）。
        """
        payload: dict[str, Any] = {"cmdId": cmd_id, self._key: value}
        if RAW_MODE == "json":
            return payload

        protocol = self.coordinator.protocol_for(self._dev_tid)
        raw = protocol.build_raw(cmd_id, {self._key: value}, seq) if protocol else None
        if raw:
            if RAW_MODE == "raw":
                return {"raw": raw}
            payload["raw"] = raw
        else:
            _LOGGER.warning(
                "%s/%s 没能编出 raw 帧（协议模板缺失或命令不在模板里），只能发 JSON，"
                "MCU 很可能不会执行",
                self._dev_tid,
                self._key,
            )
        return payload

    async def async_set_param(self, value: Any) -> None:
        """下发一条指令；界面先行更新，设备上报后再确认。"""
        guard_message = self._guard_message()
        if guard_message:
            raise HomeAssistantError(guard_message)

        ws = self.coordinator.ws
        ctrl_key = self._ctrl_key
        if ws is None or not ctrl_key:
            _LOGGER.error("%s 缺少 ctrlKey 或未建立 APP 通道，无法下发", self._dev_tid)
            raise HomeAssistantError(
                f"{self._attr_name}：缺少 ctrlKey 或 APP 通道尚未就绪，请稍后重试"
            )

        coordinator = self.coordinator
        # 1) 乐观更新：先让界面显示目标值，最多等 OPTIMISTIC_TIMEOUT 秒确认
        coordinator.set_optimistic_value(self._dev_tid, self._key, value)

        def _build(msg_id: int) -> dict[str, Any]:
            return self._build_payload(self._cmd_id, value, msg_id & 0xFF)

        # 2) 下发
        try:
            resp = await ws.async_send(self._dev_tid, ctrl_key, build=_build)
        except HekrWsError as err:
            coordinator.rollback_optimistic(self._dev_tid, self._key)
            _LOGGER.error(
                "下发 cmdId=%s %s=%s 失败: %s", self._cmd_id, self._key, value, err
            )
            raise HomeAssistantError(f"{self._attr_name} 下发失败：{err}") from err

        # 3) 判定云端回执
        code = resp.get("code")
        desc = resp.get("desc")
        outcome = classify_app_send_resp(code, desc)

        if outcome == APP_SEND_FAILED:
            coordinator.rollback_optimistic(self._dev_tid, self._key)
            _LOGGER.error(
                "云端拒绝 cmdId=%s %s=%s: code=%s desc=%s",
                self._cmd_id,
                self._key,
                value,
                code,
                desc,
            )
            raise HomeAssistantError(f"{self._attr_name} 被云端拒绝：code={code} {desc}")

        if outcome == APP_SEND_OK:
            self._indeterminate_notice = False
            _LOGGER.debug(
                "云端已接收 cmdId=%s %s=%s，等待设备上报确认", self._cmd_id, self._key, value
            )
        elif not self._indeterminate_notice:
            # 2000105 uart timeout 等：云端 3 秒内没等到主控串口回执，但指令已经送给设备了。
            # 实测（HVAC-4B，2027-01-01）设备照常执行，所以这里只提示一次、不报错。
            self._indeterminate_notice = True
            _LOGGER.warning(
                "云端未等到设备串口回执 cmdId=%s %s=%s（code=%s %s）；"
                "指令已送达，是否生效以设备随后的上报为准",
                self._cmd_id,
                self._key,
                value,
                code,
                desc,
            )
        else:
            _LOGGER.debug(
                "云端未等到设备串口回执 cmdId=%s %s=%s（code=%s %s）",
                self._cmd_id,
                self._key,
                value,
                code,
                desc,
            )

        # 4) 催设备立刻上报 + 延迟拉快照兜底（都在后台，不阻塞本次调用）
        coordinator.request_state_sync(self._dev_tid)
