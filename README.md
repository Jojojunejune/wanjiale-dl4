# 万家乐 DL4 · Home Assistant 集成

把 **万家乐 DL4 燃气热水器**（机型 `WJL_001_ARZ`，modelId `fzgtwb`，家族 F01）接入 Home Assistant 的云对接集成。

本仓库是 **DL4 专用版本**：机型表、能力表、故障表、品类插件全部裁剪到只剩 DL4 一台机型，其它 200 个燃气热水器机型、壁挂炉（002）、电热水器（008）的代码与数据已移除，加载后不会认领任何非 DL4 设备。

> **特别感谢原作者：本项目的协议逆向、整体架构和绝大部分实现来自 [@april00x](https://github.com/april00x) 的开源项目 [Wanjiale_Control](https://github.com/april00x/Wanjiale_Control)。** 这里只是把它裁剪到 DL4 这一台机型、并合入实机联调需要的几处修补，功劳归于原作者。
>
> 非官方集成。万家乐 App（ONE+）没有开放接口，本集成通过复刻 App 的私有长连接协议（machtalk）读写设备，仅供个人自用。

---

## 支持的机型

| 项目 | 值 |
| --- | --- |
| 能力表主键 | `WJL_001_ARZ` |
| modelId（firm_product_model） | `fzgtwb` |
| 家族 / 产品码 | F01 / 001（燃气热水器） |
| 能力 flags（17 位） | `11111111100101111` |
| 模式表 | 4 舒适浴、5 随温感、14 厨房洗 |

准入是靠代码保证的，不只是文档声明：

- `capability_001.json` 的 `devices` 只剩 `WJL_001_ARZ` 一条（原 201 条），`byModelId` 只剩 `{"fzgtwb": "WJL_001_ARZ"}`，`_meta.deviceCount = 1`；
- `categories/001/plugin.py` 声明 `exclusive_models={"WJL_001_ARZ"}` 白名单：机型主键（`firm_product_model`）不在白名单就不认领，设备回落为**通用只读设备**，只出一个「原始状态」诊断实体，`_send()` 拒绝下发任何指令——即使日后有人把完整能力表替换回来，白名单仍然是最后一道闸；
- `categories/002`、`categories/008` 目录与 `features_002/008.py`、`capability_002/008.json`、`faults_002/008.json`、`climate` 平台已删除（`categories/__init__.py` 用 `pkgutil` 自动发现品类，删目录即下线品类，核心代码无需改动）。

---

## 功能与实体

以 DL4 实机联调通过的功能为准。

### 主实体（water_heater）

`water_heater.<设备名>`：开关机、目标温度（随温感模式下直接拖温度即切换到随温感）、运行模式（舒适浴 / 随温感 / 厨房洗）。

### 控制实体

实体名前的数字是为了把设备页顺序固定下来（HA 按实体名字母排序，纯中文名顺序不可控）。

| 平台 | 实体 | 说明 |
| --- | --- | --- |
| switch | 1 SUR增压 | 增强水流增压，命令字 `OP_SUR=19`（见下文改动 2） |
| switch | 2 巡航杀菌 | 高温巡航杀菌 |
| switch | 3 单次循环 | 零冷水/即热一次 |
| switch | 4 点动循环 | 用水触发循环 |
| switch | 5 全天循环 | 全天保温循环 |
| number | 8 回差温度 | 回差温度（°C） |
| number | 浴缸注水量 | 设备单位为 10 L，对外按 L 呈现 |
| select | 9 保温时长 | 即热一次 / 定时档位 |
| select | 7 单次时长 | 循环时长档位 |
| select | 6 厨房定时 | 厨房洗定时（分钟） |
| button | 累计用水量清零 / 累计用气量清零 | 一次性动作 |

### 只读实体

`sensor`：当前水温、设定温度（原始值）、当前水流量、进水温度、优先权、本次/累计用水量、本次/累计用气量、连续用水时间、即热剩余时间、杀菌剩余时间。
`binary_sensor`：在线状态、故障、加热中、有水流、水泵运行、水控运行中、浴缸注水完成、放水状态、即热报警。

---

## 安装

1. 把 `custom_components/wanjiale_control` 整个目录复制到 HA 配置目录：
   ```
   <config>/custom_components/wanjiale_control/
   ```
2. 重启 Home Assistant。
3. 「设置 → 设备与服务 → 添加集成」，搜索 **Wanjiale DL4**（域名 `wanjiale_control`）。
4. 填 ONE+ App 的**账号 / 密码**（同一个账号同时只能有一条长连接，见「已知限制」），IMEI 可留默认。

依赖 `pycryptodome`、`requests` 由 HA 按 `manifest.json` 自动安装。

### 选项页

- **功能覆盖**：按设备维度强制开启/关闭某个功能。按设备维度强制开启/关闭某个功能，被关掉的功能不会创建对应实体。
- **多端操作权（247/248）**：默认关闭。开启后会向设备抢操作权，适合 App 与 HA 混用场景；只有一台控制端时不要开。

---

## 本仓库相对上游的改动

上游架构来自 [april00x/Wanjiale_Control](https://github.com/april00x/Wanjiale_Control)，本仓库在其基础上做 DL4 专用化，并合入了实机联调中必须的修补：

1. **裁剪为 DL4 单机型**：删除 002/008 两个品类、`climate` 平台、`WanjialeGasBoiler` / `WanjialeElectricWaterHeater` 设备类、`ClimateProto` / `FanProto` 角色接口；能力表 201 → 1 条；故障表清空机型条目（回退通用故障码文案）。
2. **SUR 增压命令字修正**：`OP_BOOST=7` → `OP_SUR=19`。上游用的 7 在 DL4 上会打到别的动作，按 7 下发时增压开关没有实际反应。
3. **去掉 dvid 20 的乐观回写**：写成功后不再用本地推测值回填状态，状态一律以长连帧/回读为准，避免开关刚点完就跳回旧值的抖动。
4. **非 JSON 帧降级**：`protocol.py` 遇到无法解析的帧只记 debug 日志、不抛异常，避免偶发心跳帧把整条连接拖进重连。
5. **实体改名加 1~9 序号前缀**：设备页顺序固定，避免"点一次变一次"。
6. **机型准入收紧**：新增 `exclusive_models` 白名单（`WJL_001_ARZ`）+ 单机型能力表，未收录机型只读、不下发。白名单是新增的插件契约字段，不依赖能力表内容，因此表被换掉也仍然只认 DL4。
7. **精简预约与机型专属实体**：删掉 `预约`、`UV杀菌`、`冷气泡水` 三个 switch 和 `清除预约冲突` button，以及 `下次预约时间`、`预约时段`、`预约加热中`、`预约时段冲突` 四个只读实体。DL4 上预约时段只能由 App 侧设置，这些实体要么没有实用价值、要么读数不可靠（冷气泡水状态位不可靠），留在设备页只会干扰操作。

---

## 目录结构

```
custom_components/wanjiale_control/
├── __init__.py          # 集成入口：建 api、协调器、转发平台、清理残留实体
├── manifest.json
├── api.py               # 设备抽象（WanjialeDevice / WanjialeGasWaterHeater）与顶层 WanjialeApi
├── protocol.py          # machtalk 私有长连接：握手、加密、帧收发、重连
├── capabilities.py      # 能力表加载、机型点位解析、功能判定
├── registry.py          # 品类插件契约（CategoryPlugin）与注册表
├── roles.py             # 平台消费的角色接口（WaterHeaterProto）
├── specs.py             # 实体规格数据结构（平台与品类解耦的关键）
├── entity.py            # 实体基类与错误转换
├── config_flow.py       # 配置/选项流程
├── diagnostics.py       # 诊断信息导出（自动脱敏）
├── features_001.py      # 001 品类语义：状态解析、值编码、故障码文案
├── capability_001.json  # 机型能力表（仅 DL4）
├── faults_001.json      # 机型故障文案表（DL4 暂无专属文案）
├── water_heater.py / switch.py / number.py / select.py / button.py / sensor.py / binary_sensor.py / time.py
├── brand/               # 图标与 logo
├── categories/
│   ├── __init__.py      # pkgutil 自动发现品类子包
│   └── 001/             # 燃气热水器品类：plugin.py（变化点）+ specs.py（实体表）
└── translations/        # en / zh-Hans
```

设计要点：**平台模块只认角色接口，不认品类**；新增品类只需在 `categories/` 下加目录并在插件里声明 `platforms`，7 个平台模块一行不改。

---

## 已知限制

- **云端单连接**：machtalk 长连接同账号只允许一条。手机 App 打开会把 HA 集成踢下线（表现为实体变不可用、控制失败），反之亦然。日常让 App 退出后台。
- **故障只显示编码**：DL4 的机型专属故障文案未收录，故障时显示 `E<code>`，需要对照说明书查表。
- **轮询 10 秒**：状态刷新依赖云端推送 + 10s 轮询，不是本地直连，控制有 1~3 秒延迟。
- **只支持 DL4**：其它机型不认领（会以一个只读的「原始状态」设备出现）。

---

## 免责声明

本项目通过逆向分析自有设备的通信协议实现，与万家乐官方无关，未获任何授权。仅用于自己设备的接入与学习研究，请勿用于商业用途或批量控制他人设备。使用风险自负。

## 致谢

架构与协议实现参考 [april00x/Wanjiale_Control](https://github.com/april00x/Wanjiale_Control)。

## 版本

- **1.0.0** — DL4 专用首个版本：裁剪单机型、SUR 命令字修正、非 JSON 帧降级、实体序号前缀。
- **1.1.0** — 精简实体：移除 `预约` / `UV杀菌` / `冷气泡水` 开关、`清除预约冲突` 按钮，以及 `下次预约时间` / `预约时段` / `预约加热中` / `预约时段冲突` 四个只读实体。