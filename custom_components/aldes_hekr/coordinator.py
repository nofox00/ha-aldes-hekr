"""数据协调器：负责轮询氦氪云、接收 WebSocket 实时上报，并托管控制后的「乐观状态」。

状态模型（控制相关）：

    _confirmed  设备真实值：来自 /devSnapshot 轮询与 devSend 合并，是唯一可信来源
    _pending    刚下发、尚未被设备确认的值（乐观覆盖层），带过期定时器
    对外 data["params"] = _confirmed 叠加 _pending（实体只读这一份）

一条控制指令的生命周期：
    下发前  → set_optimistic_value()：界面立刻显示新值
    下发后  → 设备 devSend / 下一次快照返回同值      → 确认，撤掉覆盖层
              返回不同的值且已过 CONFLICT_GRACE 秒     → 判定没生效，回滚
              超过 OPTIMISTIC_TIMEOUT 仍无定论         → 回滚并记 warning
              云端明确拒绝（1400014 等）               → 立即回滚，实体抛错
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import HekrApi, HekrCannotConnect, HekrError, HekrInvalidAuth
from .const import (
    CONF_SCAN_INTERVAL,
    CONFLICT_GRACE,
    CONTROL_REFRESH_DELAY,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    OPTIMISTIC_TIMEOUT,
    POKE_TIMEOUT,
    QUERY_DEV_TAG,
    RAW_MODE,
)
from .protocol import ProtocolTemplate
from .ws import HekrWs

_LOGGER = logging.getLogger(__name__)

# devSend 里这些键是协议字段/原始帧，不是设备状态
_NON_STATE_KEYS = {"cmdId", "msgId", "customKey", "raw"}
_MISSING = object()


def _same_value(left: Any, right: Any) -> bool:
    """设备上报值和我们下发的值是否算同一个（兼容 "2" 与 2）。"""
    if left == right:
        return True
    try:
        return int(left) == int(right)
    except (TypeError, ValueError):
        return str(left) == str(right)


@dataclass
class _PendingWrite:
    """一条还没被设备确认的下发。"""

    value: Any
    created: float
    timer: asyncio.TimerHandle | None = None


class AldesCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """把设备列表和设备快照合成一份数据给实体用。"""

    def __init__(
        self,
        hass: HomeAssistant,
        api: HekrApi,
        entry: ConfigEntry,
        ws: HekrWs | None = None,
    ) -> None:
        interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
        )
        self.api = api
        # 每台设备的 cmdTag → cmdId（由协议模板填进来）
        self.cmd_ids: dict[str, dict[str, int]] = {}
        # productPublicKey → ProtocolTemplate（用来编 raw 帧）
        self.protocols: dict[str, Any] = {}
        self.entry = entry
        self.ws = ws

        # 设备真实值（不含乐观覆盖层）
        self._confirmed: dict[str, dict[str, Any]] = {}
        # (dev_tid, key) → 待确认的下发
        self._pending: dict[tuple[str, str], _PendingWrite] = {}
        # 后台任务：queryDev、延迟刷新
        self._background: set[asyncio.Task] = set()
        self._refresh_handle: asyncio.TimerHandle | None = None
        self._protocol_fail_logged: set[str] = set()

    # ------------------------------------------------------------------ 轮询

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            devices = await self.api.async_get_devices()
            snapshots = await self.api.async_get_snapshots()
        except HekrInvalidAuth as err:
            raise UpdateFailed(f"认证失败（检查账号/密码/pid）: {err}") from err
        except HekrCannotConnect as err:
            raise UpdateFailed(f"连不上氦氪云: {err}") from err
        except HekrError as err:
            raise UpdateFailed(f"氦氪云返回异常: {err}") from err

        dev_by_tid: dict[str, dict[str, Any]] = {}
        for dev in devices:
            tid = dev.get("devTid")
            if tid:
                dev_by_tid[tid] = dev

        params_by_tid: dict[str, dict[str, Any]] = {}
        for snap in snapshots:
            tid = snap.get("devTid")
            if not tid:
                continue
            raw = snap.get("snapshot") or {}
            flat: dict[str, Any] = {}
            for key, value in raw.items():
                if isinstance(value, dict):
                    flat[key] = value.get("currentValue")
                else:
                    flat[key] = value
            params_by_tid[tid] = flat

        self._confirmed = params_by_tid

        # 协议模板没取到的话，借每次刷新顺手重试（一台设备一个 PPK，最多几次请求）
        await self.async_ensure_protocols(dev_by_tid)

        # 快照就是设备真实值：顺手核对还在等确认的下发
        self._reconcile(params_by_tid)

        return {"devices": dev_by_tid, "params": self._merged_params()}

    # ------------------------------------------------------------------ 实时上报

    def handle_dev_send(self, dev_tid: str, data: dict[str, Any]) -> None:
        """收到设备的 devSend：把变化的值合并进真实值并立即推给实体。

        devSend 可能只带变化的那几个键，所以是合并而不是替换。
        """
        if not self.data:
            return
        current = dict(self._confirmed.get(dev_tid) or {})
        if not current:
            _LOGGER.debug("忽略 %s 的 devSend：还没有这台设备的快照", dev_tid)
            return

        changed = False
        for key, value in data.items():
            if key in _NON_STATE_KEYS:
                continue
            if current.get(key) != value:
                current[key] = value
                changed = True

        if changed:
            self._confirmed[dev_tid] = current

        # 即使值没变，也要用它核对一下乐观值（比如确认我们刚下发的档位）
        removed = self._reconcile({dev_tid: current})
        if changed or removed:
            if changed:
                _LOGGER.debug("devSend 更新了 %s: %s", dev_tid, data)
            self._publish()

    # ------------------------------------------------------------------ 乐观状态

    def set_optimistic_value(self, dev_tid: str, key: str, value: Any) -> None:
        """下发前先把界面改成目标值，等设备上报来确认或回滚。"""
        self._drop_pending(dev_tid, key)
        loop = self.hass.loop
        pending = _PendingWrite(value=value, created=loop.time())
        pending.timer = loop.call_later(
            OPTIMISTIC_TIMEOUT, self._expire_pending, dev_tid, key, pending
        )
        self._pending[(dev_tid, key)] = pending
        _LOGGER.debug(
            "%s/%s 乐观更新为 %s，等待设备确认（%s 秒）",
            dev_tid,
            key,
            value,
            OPTIMISTIC_TIMEOUT,
        )
        self._publish()

    def rollback_optimistic(self, dev_tid: str, key: str) -> None:
        """下发明确失败时立即撤回乐观值。"""
        if self._drop_pending(dev_tid, key):
            _LOGGER.debug("%s/%s 撤回乐观值", dev_tid, key)
            self._publish()

    def optimistic_value(self, dev_tid: str, key: str) -> Any:
        """当前是否有一条待确认的下发（没有返回 None）。"""
        pending = self._pending.get((dev_tid, key))
        return pending.value if pending else None

    def _expire_pending(
        self, dev_tid: str, key: str, pending: _PendingWrite
    ) -> None:
        if self._pending.get((dev_tid, key)) is not pending:
            return
        pending.timer = None
        # 到期先别急着回滚：拉一次快照，让真实值来裁决（可能只是 devSend 没推到）
        self._spawn(self._async_expire_pending(dev_tid, key, pending))

    async def _async_expire_pending(
        self, dev_tid: str, key: str, pending: _PendingWrite
    ) -> None:
        try:
            await self.async_refresh()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            _LOGGER.debug("确认窗口结束时的刷新失败", exc_info=True)

        if self._pending.get((dev_tid, key)) is not pending:
            # 这次刷新已经把状态确认或回滚掉了
            return
        self._pending.pop((dev_tid, key), None)
        confirmed = (self._confirmed.get(dev_tid) or {}).get(key)
        _LOGGER.warning(
            "%s/%s 下发 %s 后 %s 秒内设备没有上报确认，界面恢复为 %s",
            dev_tid,
            key,
            pending.value,
            OPTIMISTIC_TIMEOUT,
            confirmed,
        )
        self._publish()

    def _reconcile(self, confirmed_now: dict[str, dict[str, Any]]) -> bool:
        """用最新的真实值核对所有待确认下发，返回是否有覆盖层被撤掉。"""
        removed = False
        now = self.hass.loop.time()
        for key_id in list(self._pending):
            dev_tid, key = key_id
            reported = (confirmed_now.get(dev_tid) or {}).get(key, _MISSING)
            if reported is _MISSING:
                continue
            pending = self._pending[key_id]
            if _same_value(reported, pending.value):
                self._drop_pending(dev_tid, key)
                removed = True
                _LOGGER.debug("%s/%s 已由设备确认 = %s", dev_tid, key, reported)
            elif now - pending.created >= CONFLICT_GRACE:
                # 过了宽限期设备还是旧值，说明指令没生效（比如被设备锁档）
                self._drop_pending(dev_tid, key)
                removed = True
                _LOGGER.warning(
                    "%s/%s 设备上报 %s，与下发的 %s 不一致，判定未生效",
                    dev_tid,
                    key,
                    reported,
                    pending.value,
                )
        return removed

    def _drop_pending(self, dev_tid: str, key: str) -> bool:
        pending = self._pending.pop((dev_tid, key), None)
        if pending is None:
            return False
        if pending.timer is not None:
            pending.timer.cancel()
        return True

    def _merged_params(self) -> dict[str, dict[str, Any]]:
        merged = {tid: dict(values) for tid, values in self._confirmed.items()}
        for (dev_tid, key), pending in self._pending.items():
            merged.setdefault(dev_tid, {})[key] = pending.value
        return merged

    def _publish(self) -> None:
        if self.data is None:
            return
        devices = self.data.get("devices") or {}
        self.async_set_updated_data({"devices": devices, "params": self._merged_params()})

    # ------------------------------------------------------------------ 协议模板

    async def async_ensure_protocols(
        self, devices: dict[str, dict[str, Any]] | None = None
    ) -> None:
        """为还没有可用协议模板的 productPublicKey 取一次模板，并填 cmdTag → cmdId。"""
        if devices is None:
            devices = (self.data or {}).get("devices") or {}
        for dev_tid, dev in devices.items():
            ppk = dev.get("productPublicKey")
            if not ppk:
                continue
            template = self.protocols.get(ppk)
            if template is not None and template.is_usable:
                if dev_tid not in self.cmd_ids:
                    self.cmd_ids[dev_tid] = dict(template.tag_map)
                continue
            try:
                raw_template = await self.api.async_get_protocol_template(ppk)
            except Exception as err:  # noqa: BLE001
                if ppk not in self._protocol_fail_logged:
                    self._protocol_fail_logged.add(ppk)
                    _LOGGER.warning(
                        "取协议模板失败（%s）: %s；之后每次轮询会自动重试",
                        str(ppk)[:12],
                        err,
                    )
                continue
            template = ProtocolTemplate(raw_template)
            self.protocols[ppk] = template
            if template.is_usable:
                self._protocol_fail_logged.discard(ppk)
                self.cmd_ids[dev_tid] = dict(template.tag_map)
                _LOGGER.info("%s 的协议模板：%s", str(ppk)[:12], template.describe())

    def protocol_for(self, dev_tid: str) -> Any:
        """拿到这台设备所用产品的协议模板，取不到返回 None。"""
        if not self.data:
            return None
        dev = (self.data.get("devices") or {}).get(dev_tid) or {}
        return self.protocols.get(dev.get("productPublicKey"))

    # ------------------------------------------------------------------ 控制后的同步

    async def async_poke(self, dev_tid: str) -> None:
        """发一条 queryDev，让设备立刻上报一次（不等 60 秒轮询）。"""
        mapping = self.cmd_ids.get(dev_tid) or {}
        query_id = mapping.get(QUERY_DEV_TAG)
        if query_id is None or self.ws is None:
            return
        dev = (self.data.get("devices") or {}).get(dev_tid) or {}
        ctrl_key = dev.get("ctrlKey")
        if not ctrl_key:
            return
        protocol = self.protocol_for(dev_tid)

        def _build(msg_id: int) -> dict[str, Any]:
            raw = (
                protocol.build_raw(query_id, {}, msg_id & 0xFF)
                if protocol is not None
                else None
            )
            if raw and RAW_MODE == "raw":
                return {"raw": raw}
            payload: dict[str, Any] = {"cmdId": query_id}
            if raw:
                payload["raw"] = raw
            return payload

        try:
            resp = await self.ws.async_send(
                dev_tid, ctrl_key, build=_build, timeout=POKE_TIMEOUT
            )
            _LOGGER.debug(
                "queryDev → %s code=%s desc=%s",
                dev_tid,
                resp.get("code"),
                resp.get("desc"),
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("queryDev 失败: %s", err)

    def async_schedule_poke(self, dev_tid: str) -> None:
        """后台发 queryDev，不阻塞控制调用。"""
        self._spawn(self._async_poke_quiet(dev_tid))

    async def _async_poke_quiet(self, dev_tid: str) -> None:
        try:
            await self.async_poke(dev_tid)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            _LOGGER.debug("queryDev 后台任务异常", exc_info=True)

    def request_state_sync(self, dev_tid: str, delay: float = CONTROL_REFRESH_DELAY) -> None:
        """下发被云端接收后：催设备上报 + 到点再拉一次快照兜底。"""
        self.async_schedule_poke(dev_tid)
        self.async_delayed_refresh(delay)

    def async_delayed_refresh(self, delay: float = CONTROL_REFRESH_DELAY) -> None:
        """隔一会儿补拉一次快照（devSend 丢了也能自愈）。只保留最近一次。"""
        if self._refresh_handle is not None:
            self._refresh_handle.cancel()
        self._refresh_handle = self.hass.loop.call_later(
            max(0.0, delay), self._fire_delayed_refresh
        )

    def _fire_delayed_refresh(self) -> None:
        self._refresh_handle = None
        self._spawn(self._async_refresh_quiet())

    async def _async_refresh_quiet(self) -> None:
        try:
            await self.async_refresh()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            _LOGGER.debug("延迟刷新失败", exc_info=True)

    def _spawn(self, coro: Any) -> None:
        task = self.hass.async_create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def async_shutdown(self) -> None:
        """卸载集成时清掉定时器和后台任务。"""
        if self._refresh_handle is not None:
            self._refresh_handle.cancel()
            self._refresh_handle = None
        for pending in self._pending.values():
            if pending.timer is not None:
                pending.timer.cancel()
        self._pending.clear()
        for task in list(self._background):
            task.cancel()
        self._background.clear()
