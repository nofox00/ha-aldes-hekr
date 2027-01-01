# Aldes（氦氪云）Home Assistant 自定义集成

把 Aldes Easy InspirAIR **Monet** 新风系统接入 HA。数据走 AldesConnect CN App 背后的氦氪云，**不需要拆机、不需要 485、不需要抓包**。

## 它能给你什么

每台 Monet 一个 HA 设备，自动挂上这些实体（只创建该机型实际上报了的字段）：

| 实体 | 类型 | 单位 | 说明 |
|---|---|---|---|
| 室内温度 | 传感器 | °C | 原始值减 100（119 → 19） |
| 湿度 | 传感器 | % | |
| PM2.5 | 传感器 | µg/m³ | |
| VOC 等级 | 传感器 | — | 1 = 面板的 L1 |
| 送风温度 | 传感器 | °C | 减 100 |
| 排风温度 | 传感器 | °C | 减 100 |
| 滤网剩余 | 传感器 | % | |
| 电源 | 开关 | — | `sw` |
| 防冻循环 | 开关 | — | `antifreeze_Sw` |
| 风速档位 | 选择 | — | 1~4 档，`speed` |
| 运行模式 | 选择 | — | 自动 / 手动 / 睡眠 / 定时，`mode` |

> 早期版本里「风速档位 / 运行模式 / 开关状态」三个只读传感器默认隐藏；v0.2.0 起它们由开关、选择实体承担，不再重复创建传感器。

---

## 安装

### 方式一：手工拷贝（最快）

1. 把整个 `aldes_hekr` 文件夹放到 `/config/custom_components/aldes_hekr/`，最终结构：

```
/config/custom_components/aldes_hekr/
├── __init__.py
├── api.py
├── config_flow.py
├── const.py
├── coordinator.py
├── entity.py
├── protocol.py
├── select.py
├── sensor.py
├── switch.py
├── ws.py
├── manifest.json
├── services.yaml
├── strings.json
├── brand/
└── translations/
    ├── en.json
    └── zh-Hans.json
```

2. 重启 Home Assistant
3. 设置 → 设备与服务 → 添加集成 → 搜 **Aldes**
4. 填表：

| 字段 | 填什么 |
|---|---|
| 账号 | 手机号或注册邮箱 |
| 密码 | AldesConnect CN 的密码 |
| 企业 PID | 保持默认 `01665905908` |
| 客户端类型 | 保持默认 `APP` |

### 方式二：HACS 自定义仓库

HACS → 集成 → 右上角菜单 → 自定义仓库，填 `https://github.com/nofox00/ha-aldes-hekr`，类型选 Integration，然后下载并重启。

---

## 控制行为说明（v0.2.0）

| 项 | 行为 |
|---|---|
| 点击后的界面反馈 | 立即显示目标值（乐观更新），随后由设备上报确认 |
| 确认成功 | 设备上报与下发值一致 → 保持新值 |
| 没生效 | 超过 4 秒宽限期仍报旧值，或 15 秒内无任何确认 → 自动回滚并记 warning |
| 云端明确拒绝 | `code` 为 1400xxx 等 → 立即回滚，界面提示失败 |
| `2000105 uart timeout` | 云端 3 秒内没等到主控串口回执，**但设备通常已执行** → 不报错，只记一条 warning，由设备上报裁定 |
| 自动模式 / 防冻循环 | 设备锁死风速，集成直接拦截并提示，不发无效指令 |

原理与错误码细节见仓库根目录的 [`控制功能说明.md`](../../控制功能说明.md)。

---

## 关键实现细节

| 项 | 值 |
|---|---|
| 登录 | `POST https://uaa-openapi.hekr.me/login`，body `{username, password, pid, clientType}` |
| 设备列表 / 快照 | `GET https://user-openapi.hekr.me/device`、`/devSnapshot` |
| 协议模板 | `GET https://console-openapi.hekr.me/external/device/protocolTemplate`，头 `X-Hekr-ProdPubKey` |
| 写入通道 | `wss://asia-app.hekr.me:186`，`appLogin` → `appSend`，`devSend` 推送 |
| 温度编码 | 真实摄氏度 + 100（`const.py` 的 `FIELD_MAP`） |
| 轮询 | 默认 60 秒，可在集成「配置」里改（最小 30 秒） |
| token | 存 `.storage`，过期前用 refresh_token 续期，失效才重新登录 |
| appTid | 首次生成后存 `.storage`，重启不变 |

---

## 排查

**日志**（configuration.yaml）：

```yaml
logger:
  logs:
    custom_components.aldes_hekr: debug
```

**日志里出现 `云端未等到设备串口回执 … 2000105`**：正常。云端没等到主控 3 秒内的串口回执，但指令已下发；看随后的 `← devSend` 或状态是否变化即可。

**点了没反应且值回滚**：多半是设备侧限制（自动模式 / 防冻循环锁风速）或设备离线；按「控制功能说明 → 排查」逐步看日志。

**实体不可用**：设备离线（`online: false`）或该机型不上报该参数，到「开发者工具 → 状态」确认。

**添加集成时报账号/密码/pid 不正确**：多半是 pid 不对，或账号需先在 AldesConnect App 注册并绑定设备。

---

## 已知限制

- 依赖氦氪云，厂商改接口会失效（与所有云接入方案相同）
- 控制仅走云端 WebSocket，未实现局域网直连
- `co2` 在实测的两台 Monet 上恒为 5000，视为无效值并忽略
- 定时、滤网设置、正压平衡有 cmdId 但未做成实体，可用 `aldes_hekr.send_command` 手工下发
- 不同机型字段数量不同（4B 48 个、3C 28 个），实体按实际上报字段创建
