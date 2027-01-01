# 更新日志

## v0.2.0 — 2027-01-01

控制能力（电源 / 风速 / 模式 / 防冻循环）的正式版本。相对 0.1.1 为新增；合并了 0.2.1 测试包，并修复真机测试中暴露的两个问题。

### 新增

- **写入通道**：WebSocket `appSend`（`ws.py`），`devSend` 实时合并进协调器，断线指数退避重连
- **协议模板**：启动时按设备的 `productPublicKey` 取模板，`cmdTag → cmdId` 自动解析；取不到用 `const.CMD_TAG_MAP` 兜底，并在后续轮询自动重试
- **raw 编帧**（`protocol.py`）：按 JSON_TRANSPARENT 规则生成 `48` 帧，`seq = msgId % 256`，方向码 `0x02`
- **实体**：电源（switch）、防冻循环（switch）、风速档位（select 1~4）、运行模式（select 自动/手动/睡眠/定时）
- **服务**：`aldes_hekr.send_command`（手工下发，可传 `data` 或 `raw`）、`aldes_hekr.dump`

### 修复（本次真机测试反馈）

1. **日志刷 `code=2000105 desc=uart timeout` 报错**
   云端 3 秒内没等到主控串口回执就回 2000105，但设备实际已执行该指令。旧逻辑把它当失败，记 ERROR 并提前返回。
   现在按 `ok / pending / failed` 三分类：`2000105` 归 pending，只记一条 WARNING（同一实体不重复），不抛错；仅 1400xxx / 5xxxxxx / 6xxxxxx / 8xxxxxx 判定失败并回滚报错。
2. **选风速后面板响应，HA 仍显示上一档，延迟一会才变**
   旧逻辑在失败分支跳过了 `queryDev` 与延迟刷新，且实体没有乐观更新，只能等下一次 `devSend` 或 60 秒轮询。
   现在：下发前先乐观更新界面 → 设备上报确认；4 秒宽限期内报旧值不闪回，超过宽限期则回滚；15 秒仍无定论时先补拉一次快照再裁决；下发后后台 `queryDev` + 3 秒补拉快照。

### 其他改进

- 自动模式（`mode=0`）或防冻循环开启时，风速被设备锁死：直接拦截并提示，不再下发无效帧
- `queryDev`、延迟刷新改为后台任务，控制调用不再被阻塞
- `send_command` 服务的 schema 补上 `raw` 字段（此前传 `raw` 会被 schema 拒绝）
- `protocol.py` 字段元数据按命令独立存放；拒绝为上行命令编帧；枚举越界纠正升级为 warning
- `ws.py` 接入 `info.hekr.me` 数据中心解析；登录阶段容忍抢跑帧；发送异常清理 pending
- 只读传感器不再与开关/选择实体重名；设备信息统一由 `build_device_info()` 生成
- 仓库整理：移除 `custom_components/` 下误放的 `README.md`、`hacs.json`；新增 `.gitignore`、`.gitattributes`

## v0.1.1 — 2026-12-21

- 只读传感器：室内温度、湿度、PM2.5、VOC 等级、送风温度、排风温度、滤网剩余
- 账号密码配置流程、选项流程（轮询间隔）；token 存 `.storage`
