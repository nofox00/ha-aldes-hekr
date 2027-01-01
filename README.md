# ha-aldes-hekr

Home Assistant 自定义集成：通过氦氪（HEKR）云接入 **Aldes 爱迪士 Monet 新风系统**。
读（传感器）+ 写（电源 / 风速 / 模式 / 防冻循环）都支持。当前版本 **v0.2.0**。

## 安装

1. HACS / Marketplace → 添加自定义仓库 `nofox00/ha-aldes-hekr` → 下载
2. 或用 HACS 手动模式：把 `custom_components/aldes_hekr` 整个目录拷到 HA 的 `config/custom_components/` 下
3. 重启 Home Assistant → 设置 → 设备与服务 → 添加集成 → 搜 "Aldes (HEKR Cloud)"
4. 填 AldesConnect 的账号密码（PID `01665905908` 与 clientType `APP` 已内置，不用改）

## 实体

| 平台 | 实体 | 说明 |
|---|---|---|
| sensor | 室内温度 / 湿度 / PM2.5 / VOC 等级 / 送风温度 / 排风温度 / 滤网剩余 | 温度类原始值减 100 |
| switch | 电源、防冻循环 | `sw`、`antifreeze_Sw` |
| select | 风速档位（1~4 档）、运行模式（自动/手动/睡眠/定时） | `speed`、`mode` |

## 控制是怎么工作的

- 读数走 REST 轮询（默认 60 秒，可改 30 秒起）
- 控制走 WebSocket 的 `appSend`；设备上报走同一条连接的 `devSend`
- 命令号不是写死的：启动时按每台设备的 `productPublicKey` 取云端协议模板
  （`GET https://console-openapi.hekr.me/external/device/protocolTemplate`），
  把 App 用的 `cmdTag` 翻成 `cmdId`；取不到才退回 `const.py` 里的兜底表
- Monet 是 `JSON_TRANSPARENT`，**MCU 只认 `data.raw` 二进制帧**，纯 JSON 会被静默丢掉。
  集成按协议模板自己编帧（`protocol.py`），默认 `RAW_MODE = "raw"`，与 App 完全一致
- **点下去界面立刻变（乐观更新）**，再由设备上报确认；4 秒内报旧值视为在途，超过宽限期仍不一致或 15 秒无确认就自动回滚
- 云端对这台设备的 `appSendResp` 经常是 `2000105 uart timeout`（3 秒内没等到主控串口回执），
  但设备实际已执行。集成把它当作「结果待确认」，**不报错**，只记一条 warning，照常催报同步
- 下发后后台发一条 `queryDev`（cmdId 0）催设备上报，并在 3 秒后补拉一次快照兜底

## 注意

- `mode=0`（自动）或开启防冻循环时，**风量在设备侧是锁死的**；集成会直接拦住并提示，不发无效指令
- 温度类参数上报值是「摄氏度 + 100」，集成里已减掉
- 首次添加后若日志出现 `2000105 uart timeout` 的 warning，属正常现象，以设备实际反应与状态回读为准

## 文档

- [`控制功能说明.md`](控制功能说明.md)：协议细节、raw 帧格式、下发流程、错误码处理、排查步骤
- [`CHANGELOG.md`](CHANGELOG.md)：版本变更
- `tools/`：Windows 上双击就能跑的探测脚本（纯标准库，不需要 pip）
