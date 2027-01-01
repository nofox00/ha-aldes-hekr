# Aldes（氦氪云）Home Assistant 自定义集成

把 Aldes Easy InspirAIR **Monet** 新风系统接入 HA。数据走 AldesConnect CN App 背后的氦氪云，**不需要拆机、不需要 485、不需要抓包**。

## 它能给你什么

每台 Monet 一个 HA 设备，自动挂上这些实体（只创建该机型实际上报了的字段）：

| 实体 | 单位 | 说明 |
|---|---|---|
| 室内温度 | °C | 原始值减 100（119 → 19） |
| 湿度 | % | |
| PM2.5 | µg/m³ | |
| VOC 等级 | — | 1 = 面板的 L1 |
| 送风温度 | °C | 减 100 |
| 排风温度 | °C | 减 100 |
| 滤网剩余 | % | |
| 风速档位 / 运行模式 / 开关状态 | — | **默认隐藏**，需要时在实体列表里手动启用 |

---

## 安装

### 方式一：手工拷贝（最快）

1. 把整个 `aldes_hekr` 文件夹放到：

```
/config/custom_components/aldes_hekr/
```

最终结构必须是：

```
/config/custom_components/aldes_hekr/
├── __init__.py
├── api.py
├── config_flow.py
├── const.py
├── coordinator.py
├── sensor.py
├── manifest.json
├── strings.json
├── hacs.json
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

5. 提交。成功后会自动出现「Aldes」设备，两台 Monet 各一个设备条目。

### 方式二：HACS 自定义仓库

把这个文件夹推成一个 GitHub 仓库（根目录放 `custom_components/aldes_hekr/`），然后在 HACS → 集成 → 自定义仓库填仓库 URL，类型选 Integration。

---

## 关键实现细节（想改代码时看）

| 项 | 值 |
|---|---|
| 登录 | `POST https://uaa-openapi.hekr.me/login`，body `{username, password, pid, clientType}` |
| 设备列表 | `GET https://user-openapi.hekr.me/device?page=0&size=20` |
| 设备快照 | `GET https://user-openapi.hekr.me/devSnapshot?page=0&size=20` |
| 温度编码 | 真实摄氏度 + 100（`offset` 在 `const.py` 的 `FIELD_MAP` 里） |
| 轮询 | 默认 60 秒，可在集成「配置」里改（最小 30 秒） |
| token | 内存保存，24 小时有效；401 时自动重登一次 |

**为什么不能填错 pid**：氦氪按 pid 划分企业，pid 不对就查不到用户，服务端只会回一个笼统的 "Could not authenticate user"。

---

## 排查

**添加集成时报「账号、密码或 pid 不正确」**

先在容器里确认账号本身没问题：

```bash
docker exec homeassistant python3 -c "
import urllib.request, json
req = urllib.request.Request('https://uaa-openapi.hekr.me/login',
    data=json.dumps({'username':'你的账号','password':'你的密码',
                     'pid':'01665905908','clientType':'APP'}).encode(),
    headers={'Content-Type':'application/json'})
print(urllib.request.urlopen(req).read().decode()[:300])
"
```

返回里带 `access_token` 就说明账号没问题，集成里就能过。

**实体值不对，比如室温显示 119**

说明 `offset` 没生效。检查 `const.py` 里对应字段的 `"offset": TEMPERATURE_OFFSET`。

**实体显示为「不可用」**

设备离线（`online: false`），或者该机型不上报这个参数。到「开发者工具 → 状态」看设备是否有值。

**日志级别**

```yaml
logger:
  logs:
    custom_components.aldes_hekr: debug
```

---

## 已知限制

- 读数只走 REST 轮询；**控制走 WebSocket 的 `appSend`**（0.2.0 起支持）。
- 下发的命令号按 `cmdTag` 组织：`CMD_TAG_MAP = {"setSw": .., "setSpeed": .., "setMode": .., "setAntifreeze_Sw": ..}`，用 `tools/aldes_cmd_probe.py` 的 `proto` 模式一次取全，照抄进 `const.py` 即可。表没填的时候不会创建任何可写实体，不会瞎发指令。详见 `控制功能说明.md`。
- `co2` 字段在实测的两台 Monet 上恒为 5000，是无效值，已列入忽略名单。
- 不同机型参数数量不同（实测 4B 有 48 个、3C 有 28 个），集成按实际上报的字段建实体，不会造出不存在的实体。
- 依赖氦氪云持续可用。厂商改接口就会失效，这点和所有云接入方案一样。
