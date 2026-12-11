"""万家乐设备抽象与控制 API 层。

分层：
  registry.py     品类注册表（product → CategoryPlugin）
  categories/     各品类插件（语义、点位、值编码、数据文件）
  protocol.py     传输层（TCP 帧 / AES / 长连接 / 局域网）
  features_001.py 001 品类协议字典（dvid 语义、命令编码、位域、故障码）
  capabilities.py 能力解析（按品类取表 + 运行时探测 + 选项覆盖）
  api.py          设备对象层（本文件）：把上面几者组装成可控制的设备

WanjialeDevice 基类负责设备元信息、状态缓存、能力门控与传输回退；品类特有的控制方法
放在子类里，并在方法首行调用 _ensure(feature) 做门控。设备分类只按 product 查品类
注册表，新增品类时本文件无需改动。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional, Set, Type

from . import features_001 as f001
from . import registry
from .capabilities import (
    OVERRIDE_OFF,
    DeviceCapabilities,
    effective_points,
    ensure_plugins,
    feature_fault_exempt,
    feature_requires_power,
    observed_points,
    preload_faults,
    resolve,
    resolve_features,
)
from .protocol import (
    LOCAL_PORT,
    CredentialError,
    LocalTransportUnsupported,
    SessionExpiredError,
    WanjialeProtocol,
    normalize_fids,
)
from .registry import CategoryPlugin

_LOGGER = logging.getLogger(__name__)


def _short_did(did: Any) -> str:
    """日志用的设备标识：只留末 4 位。

    日志常被用户整段贴出来，完整 did 属设备标识，不宜外传。
    """
    text = str(did or "")
    return f"***{text[-4:]}" if len(text) > 4 else "***"


# ======================================================================
# 跨品类系统级常量
# ----------------------------------------------------------------------
# 多端操作权（247/248）是 001 / 002 共用的跨品类机制，
# 必须由核心层实现、不能留在某个品类的子类里，因此点位于此处定义。
# 注：features_001 的字典里也有同名常量（值相同），那是 001 侧的命令编码字典。
# ======================================================================
DVID_CONTROL_RIGHT_SET = "247"  # 设置操作权（值为账号手机号；0=释放）
DVID_CONTROL_RIGHT_REQ = "248"  # 申请操作权（值为账号手机号；0=放弃）

# ======================================================================
# 异常
# ======================================================================
class WanjialeControlError(Exception):
    """控制被拒绝：机型不支持 / 设备待机 / 设备故障 / 下发失败。

    实体层捕获后转成 HomeAssistantError，把原因呈现给用户。
    """


# ======================================================================
# 品类归属与设备分类
# ======================================================================
def _resolve_plugin(raw: Dict[str, Any], caps: DeviceCapabilities) -> Optional[CategoryPlugin]:
    """决定设备归属哪个品类插件，返回 None 表示本集成不认领。

    判据依次为：设备记录的 `product` 命中注册表；否则若能力表已收录该设备
    （`caps.matched`）则用认领它的品类（`caps.product`）；若命中品类把该机型声明为
    只读（`plugin.readonly_models` 含 `caps.key`）则返回 `None`，这类机型确属本产品码，
    但活动协议是另一路体系（001 的 OYY/HPZ 属 101+ 第二路体系），按本品位下发会误控；
    若命中品类声明了 `exclusive_models` 白名单而机型不在其中（或主键拼不出）也返回 None；
    若命中品类的 `requires_model_entry` 为 True 而设备未命中机型表
    （`caps.model_points` 为空）也返回 `None`，避免用空点位建出可下发的主实体；
    都不命中返回 `None`（未注册品类）。

    返回 `None` 时，`_resolve_device_class` 回落通用只读基类，平台侧只出
    1 个原始状态诊断实体，控制一律拒绝。
    """
    ensure_plugins()

    plugin = registry.by_product(str(raw.get("product") or "").strip())
    if plugin is None and caps.matched:
        plugin = registry.by_product(caps.product)
    if plugin is None:
        return None
    if caps.key and caps.key in plugin.readonly_models:
        _LOGGER.info(
            "机型 %s 属品类 %s 声明的只读机型，按通用只读设备处理（不认领）",
            caps.key, plugin.product,
        )
        return None
    if plugin.exclusive_models and (
        not caps.key or caps.key not in plugin.exclusive_models
    ):
        # 白名单机型之外一律不认领（DL4 专用发行版靠这条兜住「表被换掉」的情况）
        _LOGGER.info(
            "机型 %s 不在品类 %s 的支持白名单（exclusive_models）内，"
            "按通用只读设备处理（不认领）",
            caps.key, plugin.product,
        )
        return None
    if plugin.requires_model_entry and not caps.model_points:
        # 点位全在机型表里的品类（如 008）：没命中机型表就不认领，否则会用空点位
        # 建出「可开机」的主实体并允许下发。日志对齐 readonly_models 拦截路径，
        # 便于排查「设备在线却只读」。
        _LOGGER.info(
            "设备 firm=%s model=%s modelId=%s 未命中品类 %s 的机型表"
            "（requires_model_entry），按通用只读设备处理（不认领）",
            raw.get("firm"), raw.get("model"), raw.get("modelId"), plugin.product,
        )
        return None
    return plugin


def _resolve_device_class(raw: Dict[str, Any], caps: DeviceCapabilities) -> Type["WanjialeDevice"]:
    """设备类 = 归属品类的 `device_class`；未注册品类 → 通用只读 `WanjialeDevice`。

    不做任何猜测：不按设备名/型号关键字、也不按 AS 特征点位判定品类，
    否则会把非燃热设备误判为燃气热水器并据此下发 001 指令。
    """
    plugin = _resolve_plugin(raw, caps)
    return plugin.device_class if plugin is not None else WanjialeDevice


# ======================================================================
# 轮询耗时预算
# ----------------------------------------------------------------------
# 全账号共用一条云端长连接且顺序 query，若不压缩单台超时，设备数 ≥4 时
# 单轮耗时会超过 DEFAULT_SCAN_INTERVAL（10s），表现为"状态不更新"。
# 单台最坏情况是「首选通道超时 -> 回退另一通道再超时」两次，故一轮上限 ≈ 2×预算。
# ======================================================================
REFRESH_TOTAL_BUDGET_SECONDS = 4.0
MIN_DEVICE_QUERY_TIMEOUT = 0.5
MAX_DEVICE_QUERY_TIMEOUT = 3.0

# 局域网查询失败后的退避窗口（秒）。
# 查询改「局域网优先」后，若某台设备的局域网持续不可用（设备换 IP、AP 隔离、
# 设备离线），每轮都重试会把该轮预算全花在一次注定失败的连接上。窗口内直接走云端，
# 窗口结束自动恢复尝试，不需要用户干预，也不会因一次抖动永久放弃局域网。
LAN_RETRY_BACKOFF_SECONDS = 300.0

# 不可用设备的探测间隔（秒）。可用设备按轮询间隔（10s）刷新；被判不可用的设备
# 降频到 60s 探测一次，且探测时绕过局域网退避，避免恢复被 300s 退避窗口拖住。
UNREACHABLE_PROBE_INTERVAL = 60.0

# 可用性判定：局域网与云端连续 N 轮查询都失败（≈60s）才转不可用；任一轮成功即恢复。
REACHABLE_FAIL_THRESHOLD = 6

# HTTP 设备列表刷新周期（12h）：HTTP 只负责登录与元数据，不参与可用性与控制。
DEVICE_LIST_REFRESH_SECONDS = 43200.0

# 会话修复条件：局域网与云端会话同时连续 N 轮不可用（≈60s）才重新登录。
REPAIR_LAN_FAIL_ROUNDS = 6
REPAIR_CLOUD_FAIL_ROUNDS = 6

# 云端会话「接收静默超龄」阈值：静默 = 2 × 协商心跳间隔，且不低于 60s
# （与官方 App 的 heartbeatTime+20000 判死口径同量级；默认生效值 max(2×40s, 60s)=80s）。
# 发送侧 sendall 在 FIN 半关 / NAT 静默丢链下仍会成功，只有接收活性才能证明链路活着。
CLOUD_SOCKET_STALE_SECONDS_FACTOR = 2
CLOUD_SOCKET_STALE_SECONDS_MIN = 60.0

# 瞬时失败的退避阶梯（2h → 6h → 12h）与登录节流（api 层唯一事实源）。
# protocol.relogin() 只保留 60s 并发节流，防多线程重复登录，不做 2h 限制。
COOLDOWN_STEPS_SECONDS = (7200.0, 21600.0, 43200.0)
RELOGIN_MIN_INTERVAL_SECONDS = 7200.0
RELOGIN_DAILY_LIMIT = 2
# 凭据类错误连续 N 次即停止自动重登（需人工改密后重载）
CREDENTIAL_FAIL_THRESHOLD = 2

# 自动重登总开关：
# 只在「云端会话 + 局域网同时不可用 ≥60s（此时已无法控制任何设备）」时登录，
# 且有 2h 最小间隔、每日 ≤2 次、凭据错误连续 2 次即停止。
# 残留风险（尚未真机确认）：HA 侧断网而手机 App 走蜂窝正常时，重登会把 App 顶下线；
# 若实机验证后不可接受，把常量改回 False 即退化为「全断也不登录」，结构不变。
AUTO_RELOGIN_ENABLED = True


def _next_midnight(now: float) -> float:
    """返回本地时间「次日 00:00」的 epoch 秒（每日登录上限用）。"""
    local = time.localtime(now)
    return time.mktime((
        local.tm_year, local.tm_mon, local.tm_mday + 1,
        0, 0, 0, 0, 0, -1,
    ))


def device_query_timeout(device_count: int) -> float:
    """按在线设备数分配单台单次查询超时，保证一轮刷新不超出轮询间隔。

    响应通常不到 1s，单设备时用最大值 3.0s：1 台 → 3.0，2 台 → 2.0，4 台 → 1.0，
    ≥8 台 → 0.5；最坏一轮（每台都超时后回退另一通道）不超过 2×4=8s < 10s（≤8 台）。
    """
    if device_count <= 0:
        return MAX_DEVICE_QUERY_TIMEOUT
    per_device = REFRESH_TOTAL_BUDGET_SECONDS / device_count
    return max(MIN_DEVICE_QUERY_TIMEOUT, min(MAX_DEVICE_QUERY_TIMEOUT, per_device))


# ======================================================================
# 基类
# ======================================================================
class WanjialeDevice:
    """任意万家乐设备的基类。"""

    platform = "sensor"
    category_cn = "通用设备"

    # 控制后多少秒内不接受设备状态回写（避免回包滞后导致 UI 回跳）
    CONTROL_COOLDOWN = 2.0

    def __init__(self, protocol: WanjialeProtocol, raw_device: Dict[str, Any]) -> None:
        self._protocol = protocol
        self._raw = raw_device

        self.did: str = str(raw_device.get("did") or "")
        self.name: str = str(raw_device.get("name") or self.did)
        self.model: str = str(raw_device.get("model") or "")
        self.model_id: str = str(raw_device.get("modelId") or "")
        self.product: str = str(raw_device.get("product") or "")
        self.firm: str = str(raw_device.get("firm") or "")
        self.ver: str = str(raw_device.get("ver") or "")
        # 云端设备列表里的 online：仅作历史快照/诊断，不参与可用性判定
        self.cloud_online: bool = bool(raw_device.get("online"))
        # 可用性（=实体 available）：启动时按可用，首轮探测后收敛
        self.online: bool = True
        # 连续「两通道都失败」轮数，达到 REACHABLE_FAIL_THRESHOLD 转不可用
        self._query_fail_streak: int = 0

        # 局域网控制参数
        self.local_host: Optional[str] = raw_device.get("lanIp")
        self.local_port: int = raw_device.get("lanPort", 0)
        self.lan_pin: str = str(raw_device.get("lanPin") or "")

        # 状态缓存：state 为合并后的 as 字典
        # （设备可能只增量上报部分点位，必须累加而不是覆盖）
        self.attributes: Dict[str, Any] = dict(raw_device)
        self.state: Dict[str, Any] = {}
        self.parsed: Dict[str, Any] = {}

        # 云端故障列表（传输层已归一化为字符串数组，见 protocol.normalize_fids）
        self.fids: List[str] = []
        # 最近一次完整业务响应（供插件读取 acts / ota 等非点位字段）
        self.last_response: Optional[Dict[str, Any]] = None

        # 能力
        self.caps: DeviceCapabilities = DeviceCapabilities()
        self.features: Dict[str, str] = {}
        self.points: Set[str] = set()

        # 品类归属（懒解析，见 plugin 属性）
        self._plugin: Optional[CategoryPlugin] = None
        self._plugin_ready: bool = False

        # 老设备在局域网下必须发单键报文。该标志来自连接层
        # （云端设备记录里没有），故这里默认 False，
        # 且不做探测：把鉴权失败当成老设备，会与 lanPin 错误混淆，
        # 误判会导致绕过局域网鉴权。将来由品类插件或选项页显式置位。
        self.is_old: bool = False

        # 多端操作权（默认关闭，由选项页开启）
        self.control_rights: bool = False
        self.login_name: str = ""

        self._last_seen_online: float = 0.0
        # 上次查询时间：不可用设备按 UNREACHABLE_PROBE_INTERVAL 降频探测
        self._last_probe: float = 0.0
        self._last_control_time: float = 0.0
        self._optimistic: Dict[str, Any] = {}
        # 状态查询的“首次失败”标记：设备长期不可达时只在进入失败态时记录一次，
        # 恢复时清空（否则每轮轮询都会重复）。
        self._query_failed_logged: bool = False

    # ------------------------------------------------------------------
    # 品类归属
    # ------------------------------------------------------------------
    @property
    def plugin(self) -> Optional[CategoryPlugin]:
        """本设备所属的品类插件；未注册品类返回 None。

        首次访问时按 `product`（或能力表认领的品类）解析一次并缓存，
        因此设备对象自洽，无需外部注入；判据与 `_resolve_device_class` 同源。
        """
        if not self._plugin_ready:
            self._plugin_ready = True
            self._plugin = _resolve_plugin(self._raw, self.caps)
        return self._plugin

    @property
    def profile(self) -> Dict[str, Any]:
        """机型档案，随状态一起交给 `plugin.parse_state`。

        008 等品类的点位/模式表是机型级的，必须能按机型查表，
        故这里给出 firm_product_model 主键与机型标识。
        """
        return {
            "product": self.caps.product or self.product,
            "key": self.caps.key,
            "model_id": self.model_id,
            "model": self.model,
            "firm": self.firm,
            "family": self.caps.family,
            "form": self.caps.form,
            "points": self.caps.model_points,
        }

    # ------------------------------------------------------------------
    # 角色视图
    # ------------------------------------------------------------------
    role_suffix: str = ""
    """角色后缀，拼进实体 `unique_id` 以保证「设备 × 角色」各自唯一。

    默认空串 → 既有 001 实体 ID 完全不变；002 的两个温度角色分别用
    `-dhw` / `-heating`（见 roles.py）。
    """

    supports_mode_selection: bool = True
    """该角色是否对外暴露「模式选择」（`WaterHeaterProto` 的成员之一）。

    类级默认 `True` → 未实现该成员的角色行为不变（`isinstance` 判定不因契约新增成员
    而变严）；001 的燃气热水器在子类覆盖为属性，按「机型模板是否定义了模式表」动态给出
    （模板模式表为空 → 不暴露）。
    """

    supports_target_temperature: bool = True
    """该角色是否对外暴露「设定温度」（`WaterHeaterProto` 的成员之一）。

    类级默认 `True` → 未实现该成员的角色行为不变；008 覆盖为属性
    「该机型是否有点位 `points.temp`」。温控点随机型变，缺点位时不暴露温度控件，
    避免出现点了才报「该机型不支持设定温度」的假控件。
    """

    def role_views(self) -> List[Any]:
        """本设备可实现的所有角色；默认设备自身即唯一角色。

        平台模块据此遍历（`for role in dev.role_views()`），
        002 会重写为返回 `[卫浴角色, 供暖角色]`。
        """
        return [self]

    # ------------------------------------------------------------------
    # 能力
    # ------------------------------------------------------------------
    def bind_capabilities(self, caps: DeviceCapabilities) -> None:
        self.caps = caps

    def finalize_features(self, overrides: Optional[Dict[str, str]] = None) -> None:
        """在首次状态刷新后确定功能集合与已知点位。"""
        self.points = effective_points(self.caps, observed_points(self.state))
        self.features = resolve_features(self.caps, observed_points(self.state), overrides)
        _LOGGER.info(
            "设备 %s 支持功能：%s | 已知点位 %d 个 | %s",
            self.name,
            "、".join(self.features) or "无",
            len(self.points),
            self.caps.describe(),
        )

    def has_feature(self, feature: str) -> bool:
        return feature in self.features

    def has_point(self, dvid: str) -> bool:
        return str(dvid) in self.points

    @property
    def controls_enabled(self) -> bool:
        """该机型是否开放控制（只读限制由插件声明）。

        命中 `plugin.control_disabled_models` 的机型仍被认领、仍解析状态、
        只读实体照常创建，只是控制平台跳过该设备且 `_send()` 拒绝下发。
        未认领品类（plugin 为 None）同样视为不可控。
        """
        plugin = self.plugin
        if plugin is None:
            return False
        key = self.caps.key
        return not key or key not in plugin.control_disabled_models

    def unique_id(self) -> str:
        return f"wanjiale-{self.did}"

    def is_lan_available(self) -> bool:
        return (
            self.local_host is not None
            and self.local_port > 0
            and len(self.lan_pin) > 0
        )

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def _parse_state(self) -> None:
        """委托品类插件解析状态。

        插件缺失（未注册品类）或解析抛错时降级为空字典，不让异常穿透：
        单品类失败不拖垮全局，实体显示 unknown 而非整体不可用。
        """
        plugin = self.plugin
        if plugin is None:
            self.parsed = {}
            return
        try:
            # 插件不得修改传入的 state（契约约定：parse_state 只读）
            self.parsed = plugin.parse_state(self.state, self.fids, self.profile)
        except Exception:  # noqa: BLE001
            _LOGGER.warning("设备 %s 状态解析失败，本次降级为空", self.name, exc_info=True)
            self.parsed = {}

    def refresh(self) -> None:
        """合并最新上报并重新解析状态。"""
        self.attributes.update(self._raw)
        as_data = self.attributes.get("as", {})
        if isinstance(as_data, dict) and as_data:
            self.state.update({str(k): v for k, v in as_data.items()})

        if time.time() - self._last_control_time < self.CONTROL_COOLDOWN:
            self.state.update(self._optimistic)
        else:
            self._optimistic.clear()

        self._parse_state()

    def apply_state(
        self,
        as_data: Dict[str, Any],
        fids: Any = None,
        raw: Optional[Dict[str, Any]] = None,
    ) -> None:
        """一次性接收状态与故障。

        - `as_data`：本次上报的点位字典；
        - `fids`：云端故障列表（传输层已把老设备的逗号分隔字符串归一化为数组）；
        - `raw`：完整业务响应，存入 `last_response` 供插件读取 `acts` / `ota` 等字段。
          不会覆盖 `_raw`（那是设备档案，含名称/局域网参数等）。
        """
        if isinstance(raw, dict):
            self.last_response = raw
        if isinstance(as_data, dict) and as_data:
            self._raw["as"] = as_data
            self.state.update({str(k): v for k, v in as_data.items()})
            self._last_seen_online = time.time()
        self.fids = normalize_fids(fids)
        self.refresh()

    def optimistic(self, values: Dict[str, Any]) -> None:
        """控制成功后立即生效的预期值，冷却期内优先于设备回包。"""
        values = {str(k): v for k, v in values.items()}
        self.state.update(values)
        self._optimistic.update(values)
        self._last_control_time = time.time()
        self._last_seen_online = time.time()
        self._parse_state()

    # ------------------------------------------------------------------
    # 门控
    # ------------------------------------------------------------------
    def _require_plugin(self) -> CategoryPlugin:
        """取品类插件；未收录品类直接拒绝控制（宁可失败，不做误写）。"""
        plugin = self.plugin
        if plugin is None:
            raise WanjialeControlError(f"设备「{self.name}」所属品类未收录，暂不支持控制")
        return plugin

    def _ensure(self, feature: str) -> None:
        """功能可用性 + 设备可操作性检查。

        门控判据全部取自品类插件（`fault_none` 与功能元数据），
        核心层不写死任何品类的故障值或功能名。
        """
        plugin = self._require_plugin()
        product = plugin.product
        if feature and not self.has_feature(feature):
            raise WanjialeControlError(f"该机型不支持「{feature}」")
        fault = self.parsed.get("fault")
        if (
            fault is not None
            and fault not in plugin.fault_none
            and not feature_fault_exempt(feature, product)
        ):
            text = self.parsed.get("fault_text") or str(fault)
            raise WanjialeControlError(f"设备故障 {text}，暂不支持操作")
        if feature_requires_power(feature, product) and self.parsed.get("power_on") is False:
            raise WanjialeControlError("设备处于待机状态，请先开机")

    # ------------------------------------------------------------------
    # 传输（局域网优先，失败回退云端）
    # ------------------------------------------------------------------
    def _send(self, as_dict: Dict[str, Any]) -> None:
        """下发控制命令；失败抛 WanjialeControlError。

        首行校验品类已收录：未收录品类一律不下发。随后执行控制前置动作（如抢占操作权）。
        失败语义分两类：插件的契约违反（声明 `control_rights=True` 却未实现
        `encode_value("control_right")`）在 `_before_control` 内整体放弃抢权，
        不发半套帧，不影响本次控制；抢权帧的传输失败（`WanjialeControlError`）按原样向上
        抛出、中止本次控制：抢权与正式命令走同一条传输，传输坏了正式命令同样发不出去。
        """
        self._require_plugin()
        if not self.controls_enabled:
            raise WanjialeControlError("该机型未开放控制")
        try:
            self._before_control()
        except WanjialeControlError:
            raise
        except Exception:  # noqa: BLE001
            _LOGGER.warning("控制前置动作异常（已忽略，继续下发本次控制）", exc_info=True)
        self._dispatch(as_dict)

    def _before_control(self) -> None:
        """控制前置动作：抢占多端操作权（247/248）。

        操作权是跨品类系统级机制（目前 001 / 002 在用），实现放基类，由
        `plugin.control_rights` 决定该品类是否使用它。

        仅当同时满足以下条件才发送（避免每次控制都多发 3 帧）：
          - 品类声明使用操作权，且选项页已开启；
          - 登录名已知；
          - 设备上报过 247 点位（说明该机型使用操作权机制）；
          - 机型在 `plugin.control_rights_models` 白名单内（白名单为空则不限制）；
          - 247 当前值不是本账号手机号（未持有）；
          - 优先权允许抢权：白名单命中时要求 `priority` 是整数且非 0；
            白名单为空（001/008）维持旧判据「`priority == 0` 才拦」。
        """
        plugin = self._require_plugin()
        if not plugin.control_rights or not self.control_rights or not self.login_name:
            return
        if not self.has_point(DVID_CONTROL_RIGHT_SET):
            return
        whitelist = plugin.control_rights_models
        if whitelist and self.caps.key not in whitelist:
            return
        if str(self.state.get(DVID_CONTROL_RIGHT_SET) or "") == self.login_name:
            return
        priority = self.parsed.get("priority")
        if whitelist:
            # 严格判据：None/非整数一律不抢，避免设备未上报优先权时误发三帧
            if not isinstance(priority, int) or priority == 0:
                return
        elif priority == 0:
            return
        # 第一帧由品类插件给出（001 是「命令类型 24 + 开关值 1」的成对命令）。
        # 声明 control_rights=True 即意味着必须实现该动作；未实现则整体放弃抢权
        # （宁可不抢，也不发半套帧）。points 透传让 002 可按协议变体决定是否支持。
        try:
            request_frame = plugin.encode_value(
                "control_right", points=self.caps.model_points or {}
            )
        except Exception:  # noqa: BLE001
            _LOGGER.warning(
                "品类 %s 声明使用操作权（control_rights=True）但未实现 "
                "encode_value('control_right')，本次不发送抢权帧",
                plugin.product, exc_info=True,
            )
            return
        self._dispatch(request_frame)
        self._dispatch({DVID_CONTROL_RIGHT_REQ: self.login_name})
        self._dispatch({DVID_CONTROL_RIGHT_SET: self.login_name})

    def _dispatch(self, as_dict: Dict[str, Any]) -> None:
        """真正把命令发出去：局域网优先，失败回退云端。"""
        as_str = {str(k): str(v) for k, v in as_dict.items()}
        if self.is_lan_available():
            self._send_lan(as_str)
            return
        self._send_cloud(as_str)

    def _send_opt(self, dvid: str, value: Any) -> None:
        self._send({dvid: value})

    def _send_opt_pair(self, op_type: int, value: int) -> None:
        self._send({f001.DVID_OP_TYPE: op_type, f001.DVID_OP_VALUE: value})

    def _send_cloud(self, as_str: Dict[str, str]) -> None:
        try:
            if not getattr(self._protocol, "_socket", None):
                self._protocol.connect_server()
        except Exception as err:  # noqa: BLE001
            raise WanjialeControlError(f"云端连接不可用：{err}") from err
        try:
            self._protocol.send_control_async(self.did, as_str)
        except Exception as err:  # noqa: BLE001
            raise WanjialeControlError(f"云端下发失败：{err}") from err

    def _send_lan(self, as_str: Dict[str, str]) -> None:
        """局域网下发；局域网不可用时回退云端。

        回退放在 `_try_send_lan` 之外：云端失败必须按原样抛出，不能被下面的
        异常分支当成「局域网失败」再发一次。
        """
        if not self._try_send_lan(as_str):
            self._send_cloud(as_str)

    def _try_send_lan(self, as_str: Dict[str, str]) -> bool:
        """尝试局域网下发；返回是否已发出（失败只记日志，由调用方回退云端）。"""
        try:
            # 连接按 did 维护：只检查/建立这台设备自己的链路。
            # 协议层还会断言「链路所属设备 == 目标设备」，不一致直接拒绝。
            if not self._protocol.is_local_connected(self.did):
                if not self._protocol.connect_local(
                    self.did, self.local_host, self.local_port, self.lan_pin
                ):
                    _LOGGER.warning("局域网认证失败，本次控制回退云端")
                    return False
            self._protocol.send_local_control(self.did, as_str, old_device=self.is_old)
            return True
        except LocalTransportUnsupported as err:
            # 老设备 + 局域网只支持单键；多键改走云端（云端不受该限制），
            # 而不是像客户端那样静默丢弃后续键。属协议限制，不是故障。
            _LOGGER.info("局域网不支持本次报文（%s），改用云端下发", err)
            return False
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("局域网控制失败，本次控制回退云端：%s", err, exc_info=True)
            self._protocol.close_local(self.did)  # 只关这台，不影响其它设备
            return False

    def turn_on(self) -> None:
        raise NotImplementedError

    def turn_off(self) -> None:
        raise NotImplementedError

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} did={self.did} name={self.name!r} online={self.online}>"


# ======================================================================
# 燃气热水器（001 产品线）
# ======================================================================
class WanjialeGasWaterHeater(WanjialeDevice):
    """万家乐燃气热水器（001 产品线）。

    控制命令一律走 features_001 提供的编码函数；状态一律走 features_001.parse_state，
    本类不出现裸 dvid 与魔法数字。
    """

    platform = "water_heater"
    category_cn = "燃气热水器"

    # ---- 状态读取（全部来自已解析的 parsed 字典） ----
    @property
    def is_power_on(self) -> Optional[bool]:
        return self.parsed.get("power_on")

    @property
    def current_temperature(self) -> Optional[int]:
        """当前水温（dvid18）。"""
        return self.parsed.get("current_temp")

    @property
    def target_temperature(self) -> Optional[int]:
        """设定温度（对外显示值：随温感模式下已做环境修正）。"""
        return self.parsed.get("target_temp")

    @property
    def target_temperature_raw(self) -> Optional[int]:
        return self.parsed.get("target_temp_raw")

    @property
    def current_mode(self) -> Optional[int]:
        return self.parsed.get("mode")

    @property
    def fault_code(self) -> Optional[int]:
        return self.parsed.get("fault")

    @property
    def is_heating(self) -> Optional[bool]:
        return self.parsed.get("heating")

    @property
    def env_offset(self) -> int:
        return int(self.parsed.get("env_offset") or 0)

    def min_temp(self, mode: Optional[int] = None) -> int:
        m = self.current_mode if mode is None else mode
        return f001.temp_limits(m, self.env_offset)[0]

    def max_temp(self, mode: Optional[int] = None) -> int:
        m = self.current_mode if mode is None else mode
        return f001.temp_limits(m, self.env_offset)[1]

    def mode_names(self) -> Dict[int, str]:
        """模式号 → 名称：模板模式表 ∪ 运行时实际上报过的模式。"""
        modes = dict(self.caps.template_modes)
        current = self.current_mode
        if current is not None and current not in modes:
            modes[current] = f001.MODE_NAMES.get(current, f"模式 {current}")
        return modes

    @property
    def supports_mode_selection(self) -> bool:
        """是否对外暴露「模式选择」：仅当机型模板确实定义了模式表。

        模板模式表为空时，`mode_names()` 最多只能给出实机当前那 1 项，下拉框是
        「看起来能选、实际没得选」的假控件，故不暴露 `OPERATION_MODE`。
        温度控制仍由「模式切换」功能门控，不受本属性影响。
        """
        return bool(self.caps.template_modes)

    # ------------------------------------------------------------------
    # 控制
    # ------------------------------------------------------------------
    def _current_flow_volume(self) -> tuple[Optional[int], Optional[int]]:
        """沿用设备当前的设定水流 / 水量。

        未知时返回 None，由编码器写成 0xFFFF（不修改），避免误改设备参数。
        """
        return self.parsed.get("target_flow"), self.parsed.get("target_volume")

    def set_power(self, on: bool) -> None:
        self._ensure("开关机")
        self._send_opt(f001.DVID_POWER, 1 if on else 0)
        self.optimistic({f001.DVID_POWER: 1 if on else 0})

    def turn_on(self) -> None:
        self.set_power(True)

    def turn_off(self) -> None:
        self.set_power(False)

    def set_temperature(self, temperature: int) -> None:
        """设置温度（入参为对外显示温度，内部按模式反算成原始值下发）。"""
        self._ensure("模式切换")
        mode = self.current_mode if self.current_mode is not None else f001.MODE_COMFORT
        low, high = f001.temp_limits(mode, self.env_offset)
        display = max(low, min(high, int(temperature)))
        raw = f001.raw_temp(display, mode, self.env_offset)
        flow, volume = self._current_flow_volume()
        value = f001.pack_mode_temp(mode, raw, flow, volume)
        self._send_opt_pair(f001.OP_MODE_TEMP, value)
        self.optimistic({f001.DVID_TARGET_TEMP: raw, f001.DVID_MODE: mode})

    def set_mode(self, mode: int) -> None:
        """切换模式。

        只改模式，温度沿用设备当前值，不做钳位。
        """
        self._ensure("模式切换")
        raw = self.target_temperature_raw
        flow, volume = self._current_flow_volume()
        value = f001.pack_mode_temp(mode, raw, flow, volume)
        self._send_opt_pair(f001.OP_MODE_TEMP, value)
        self.optimistic({f001.DVID_MODE: mode})

    def set_instant_heat(self, on: bool) -> None:
        """零冷水 / 即热开关（dvid1=14，byte3 为 1/0，低 16 位不修改）。"""
        self._ensure("零冷水/即热")
        self._send_opt_pair(f001.OP_INSTANT_HEAT, f001.pack_toggle(1 if on else 0))

    def set_reserve(self, on: bool) -> None:
        """预约 / 定时总开关（dvid1=15）。"""
        self._ensure("预约")
        self._send_opt_pair(f001.OP_RESERVE, f001.pack_toggle(1 if on else 0))

    def set_boost(self, on: bool) -> None:
        """SUR 速热（dvid1=19）。本机无可靠回读位，开关状态按乐观值呈现。"""
        self._ensure("增压")
        self._send_opt_pair(f001.OP_SUR, f001.pack_toggle(1 if on else 0))

    def set_all_day(self, on: bool) -> None:
        """全天循环（dvid1=27，byte3=4 为开）。"""
        self._ensure("全天循环")
        self._send_opt_pair(f001.OP_ALL_DAY, f001.pack_toggle(4 if on else 0))
        self.optimistic({f001.DVID_ALL_DAY: 4 if on else 0})

    def set_uv(self, on: bool) -> None:
        """UV 杀菌（dvid1=6）。"""
        self._ensure("UV杀菌")
        self._send_opt_pair(f001.OP_UV, f001.pack_toggle(1 if on else 0))

    def set_motion(self, on: bool) -> None:
        """水控/点动开关（dvid1=17，byte3 为 1/0）。

        设备把该命令当作「水控使能」的开关，而不是一次性动作：开启后只要有水流
        就会自动触发一次即热。因此必须同时提供关闭路径（byte3=0），否则一旦打开
        就只能靠官方客户端或设备复位才能退出。
        """
        self._ensure("点动循环")
        self._send_opt_pair(f001.OP_MOTION, f001.pack_toggle(1 if on else 0))
        # 同其它开关：先乐观更新 dvid69 的水控位，冷却期内不被滞后回包拉回
        current = int(self.state.get(f001.DVID_MOTION) or 0)
        self.optimistic({
            f001.DVID_MOTION:
                (current | f001.BIT_MOTION) if on else (current & ~f001.BIT_MOTION)
        })

    def set_sterilize(self, on: bool) -> None:
        """巡航杀菌（dvid251 直接写值）。"""
        self._ensure("巡航杀菌")
        self._send_opt(f001.DVID_STERILIZE, 1 if on else 0)
        self.optimistic({f001.DVID_STERILIZE: 1 if on else 0})

    def set_keep_warm(self, level: int) -> None:
        """保温时长档位（dvid1=10，byte3 为档位）。"""
        self._ensure("保温时长")
        self._send_opt_pair(f001.OP_KEEP_WARM, f001.pack_level(int(level)))
        self.optimistic({f001.DVID_KEEP_WARM: int(level)})

    def set_diff_temp(self, value: int) -> None:
        """回差温度（dvid1=11，byte3 为温度值）。"""
        self._ensure("回差温度")
        self._send_opt_pair(f001.OP_DIFF_TEMP, f001.pack_level(int(value)))
        self.optimistic({f001.DVID_DIFF_TEMP: int(value)})

    def set_circulation(self, level: int) -> None:
        """即热循环时长档位（dvid1=26，byte3 为档位）。"""
        self._ensure("循环时长")
        self._send_opt_pair(f001.OP_CIRCULATION, f001.pack_level(int(level)))
        self.optimistic({f001.DVID_CIRCULATION: int(level)})

    def set_kitchen_timer(self, slot: int) -> None:
        """厨房洗定时档位（dvid1=29）。"""
        self._ensure("厨房洗/定时")
        self._send_opt_pair(f001.OP_KITCHEN, f001.pack_kitchen_timer(int(slot)))
        self.optimistic({f001.DVID_KITCHEN_TIMER: int(slot)})

    def set_sparkling(self, on: bool) -> None:
        """冷气泡水（dvid1=29，byte3 为 1/0）。

        设备在标准开关值上额外 +11（KITCHEN_SPARKLING_OFFSET），
        该偏移语义未解码，按固定值下发，不做推导。
        """
        self._ensure("冷气泡水")
        value = f001.pack_toggle(1 if on else 0) + f001.KITCHEN_SPARKLING_OFFSET
        self._send_opt_pair(f001.OP_KITCHEN, value)

    def set_bath_volume(self, volume: int) -> None:
        """浴缸注水量（dvid1=4 的 byte0，单位 10L）。"""
        self._ensure("浴缸注水量")
        mode = self.current_mode if self.current_mode is not None else f001.MODE_COMFORT
        raw = self.target_temperature_raw
        if raw is None:
            raw = f001.raw_temp(
                f001.temp_limits(mode, self.env_offset)[0], mode, self.env_offset
            )
        flow, _ = self._current_flow_volume()
        value = f001.pack_mode_temp(mode, raw, flow, int(volume))
        self._send_opt_pair(f001.OP_MODE_TEMP, value)
        self.optimistic({f001.DVID_TARGET_VOLUME: int(volume)})

    def reset_water_total(self) -> None:
        """累计用水量清零（dvid1=5）。"""
        self._ensure("水量/气量清零")
        self._send_opt_pair(f001.OP_RESET_TOTAL, f001.RESET_VALUE_WATER)

    def reset_gas_total(self) -> None:
        """累计用气量清零（dvid1=5）。"""
        self._ensure("水量/气量清零")
        self._send_opt_pair(f001.OP_RESET_TOTAL, f001.RESET_VALUE_GAS)

    def clear_reserve_conflict(self) -> None:
        """清除预约时间重叠错误码（dvid245=0）。"""
        self._send_opt(f001.DVID_RESERVE_CONFLICT, 0)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def query_status(self) -> Dict[str, Any]:
        return self._protocol.query_device(self.did)


# ======================================================================
# 顶层 API
# ======================================================================
class WanjialeApi:
    """对 HA 集成暴露的顶层接口。"""

    def __init__(
        self,
        protocol: WanjialeProtocol,
        feature_overrides: Optional[Dict[str, Dict[str, str]]] = None,
        enable_control_rights: bool = False,
        login_name: str = "",
    ) -> None:
        self._protocol = protocol
        self._devices: List[WanjialeDevice] = []
        # 设备级功能覆盖：{did: {功能名: OVERRIDE_ON/OFF}}，同类多台设备互不影响
        self._feature_overrides: Dict[str, Dict[str, str]] = feature_overrides or {}
        self._enable_control_rights = enable_control_rights
        self._login_name = login_name
        # HTTP 设备列表探针：启动时拉取一次，之后 12h 一次（只做登录+元数据）
        self._http_ok: bool = True
        self._http_checked_at: float = 0.0
        # 设备列表门控锁：每 10s 起一个新线程，"检查+更新时间戳"必须原子化
        self._device_list_gate = threading.Lock()
        # 会话状态机：OK / DEGRADED / RECOVERING / COOLDOWN / REAUTH_REQUIRED
        self._auth_state: str = "OK"
        # 会话修复状态机（B3）：退避时刻、最小间隔、每日上限、凭据失败计数
        self._next_auth_retry_at: float = 0.0
        self._auth_last_login_at: float = 0.0
        self._auth_daily_count: int = 0
        self._auth_daily_date: str = ""
        self._cooldown_step: int = 0
        self._credential_fail_streak: int = 0
        # 通道健康（轮级）：云端会话与局域网各记连续失败轮数
        self._cloud_session_ok: bool = True
        self._lan_ok: bool = True
        self._cloud_down_rounds: int = 0
        self._lan_fail_rounds: int = 0
        # 本轮各设备局域网查询是否成功（did → bool），每轮开头清空
        self._lan_leg_ok: Dict[str, bool] = {}
        # 局域网查询失败退避：did → 允许再次尝试局域网的时间戳（见 _arm_lan_backoff）
        self._lan_retry_after: Dict[str, float] = {}

    @property
    def devices(self) -> List[WanjialeDevice]:
        return list(self._devices)

    @property
    def protocol(self) -> WanjialeProtocol:
        return self._protocol

    @property
    def control_rights_enabled(self) -> bool:
        return self._enable_control_rights

    @property
    def login_name(self) -> str:
        return self._login_name

    def login(self) -> Dict[str, Any]:
        return self._protocol.login()

    # ------------------------------------------------------------------
    # 设备加载
    # ------------------------------------------------------------------
    def load_devices(
        self,
        allow_new: bool = True,
        known_dids: Optional[Set[str]] = None,
    ) -> List[WanjialeDevice]:
        """登录后拉取设备列表并构建设备对象。

        `allow_new=False` 时只加载 `known_dids`（设备注册表里已有的 did），
        云端多出的设备跳过并汇总为 1 条 INFO：新设备仅在首次安装或用户在
        选项页勾选「重新获取设备」后才加入，避免云端新增设备被动出现在 HA。
        """
        raw_list = self._protocol.get_devices()
        if not allow_new:
            known = known_dids or set()
            admitted = []
            skipped: List[str] = []
            for raw in raw_list:
                did = str(raw.get("did") or "")
                if did in known:
                    admitted.append(raw)
                else:
                    skipped.append(did)
            if skipped:
                raw_list = admitted
                _LOGGER.info(
                    "跳过 %d 台未准入的云端设备（%s）；如需加入请在选项页勾选"
                    "「重新获取设备」并保存",
                    len(skipped),
                    "、".join(_short_did(did) for did in skipped),
                )
        self._devices = []
        for raw in raw_list:
            caps = resolve(
                firm=str(raw.get("firm") or ""),
                product=str(raw.get("product") or ""),
                model=str(raw.get("model") or ""),
                model_id=str(raw.get("modelId") or ""),
            )
            cls = _resolve_device_class(raw, caps)
            dev = cls(self._protocol, raw)
            dev.bind_capabilities(caps)
            dev.login_name = self._login_name
            dev.control_rights = self._enable_control_rights
            _LOGGER.info(
                "设备分类: did=%s name=%s product=%s modelId=%s → %s%s | %s",
                _short_did(raw.get("did")), raw.get("name"), raw.get("product"), raw.get("modelId"),
                cls.__name__,
                "（品类未收录，当前为只读）" if cls is WanjialeDevice else "",
                caps.describe(),
            )
            self._devices.append(dev)

        self._discover_lan()
        # 启动时已通过 HTTP 拉过一次设备列表：把时间戳种进来，
        # 否则首个后台线程会认为「epoch 0 距今已超过 12h」而再拉一次。
        self._http_checked_at = time.time()
        self._http_ok = True
        return self._devices

    def set_feature_overrides(self, overrides: Optional[Dict[str, Dict[str, str]]]) -> None:
        """设置设备级功能覆盖（须在 `finalize_features` 之前调用）。

        覆盖值形如 `{did: {"功能名": OVERRIDE_ON/OFF}}`：选项按设备保存，
        因此必须等设备加载完、拿到 did 之后才能换算。
        """
        self._feature_overrides = overrides or {}

    def disabled_features(self, did: str) -> Set[str]:
        """该设备被显式关闭的功能名（选项页里取消勾选的项）。"""
        overrides = self._feature_overrides.get(str(did)) or {}
        return {name for name, mode in overrides.items() if mode == OVERRIDE_OFF}

    def finalize_features(self) -> None:
        """首次状态刷新后确定各设备的功能集合（实体创建的依据）。

        本方法在 executor 里执行（`async_setup_entry` 用 `async_add_executor_job` 调用），
        因此在末尾顺带预热故障文案表，否则实体首次写状态时会在事件循环里
        同步读 `faults_*.json`，被 HA 记为阻塞调用（见 `capabilities.preload_faults`）。
        """
        for dev in self._devices:
            try:
                dev.finalize_features(self._feature_overrides.get(str(dev.did)))
            except Exception:  # noqa: BLE001
                _LOGGER.warning("解析设备 %s 能力失败", _short_did(dev.did), exc_info=True)
        preload_faults(dev.caps.product for dev in self._devices)

    def _discover_lan(self) -> None:
        """UDP 广播发现局域网设备，按 did 精确回填 local_host / local_port。

        多设备下不能把单个应答的 IP 套给所有设备：一台设备只认自己的那个应答。
        """
        if not self._devices:
            return
        missing = [dev for dev in self._devices if not dev.local_host]
        if not missing:
            return
        try:
            found = self._protocol.discover_devices(timeout=2.0)
        except Exception:  # noqa: BLE001
            # 协议层内部已兜住广播异常，这里只是防御
            _LOGGER.debug("UDP 广播发现失败", exc_info=True)
            return
        if not found:
            return

        by_did = {item.did: item for item in found}
        for dev in missing:
            item = by_did.get(dev.did)
            if item is None:
                _LOGGER.debug("广播未发现设备 %s，保持无局域网地址", dev.name)
                continue
            dev.local_host = item.ip
            dev.local_port = LOCAL_PORT
            _LOGGER.info(
                "LAN 发现: %s(%s) → %s:%d",
                dev.name, _short_did(dev.did), item.ip, LOCAL_PORT,
            )

    # ------------------------------------------------------------------
    # 状态刷新
    # ------------------------------------------------------------------
    def refresh_all(self) -> None:
        """刷新所有设备状态；任何异常不得穿透（coordinator 成功后实体仍可用）。"""
        try:
            self._refresh_all_impl()
        except Exception:  # noqa: BLE001
            # 常规失败已在内部逐项处理，走到这里说明刷新逻辑有缺陷
            _LOGGER.error("刷新设备状态时发生未预期异常", exc_info=True)

    def _refresh_all_impl(self) -> None:
        if not self._devices:
            return
        if not any(dev.local_host for dev in self._devices):
            self._discover_lan()

        threading.Thread(target=self._try_refresh_device_list, daemon=True).start()

        # 本轮局域网成功标记：由 _query_device_lan 逐台写入，用于通道健康计数
        self._lan_leg_ok.clear()
        targets = self._select_poll_targets()
        # 按本轮参与设备数分配单台超时，避免设备数一多单轮就超出轮询间隔
        timeout = device_query_timeout(len(targets))

        for dev in targets:
            # 不可用设备属于 60s 一次的探测：force 绕过局域网退避，成功即快速恢复
            force = not dev.online
            dev._last_probe = time.time()
            result = self._query_with_fallback(dev, timeout, force=force)
            if not isinstance(result, dict) or result.get("error"):
                self._report_query_failure(
                    dev, result.get("error") if isinstance(result, dict) else result
                )
                self._mark_unreachable(dev)
                continue
            # 成功口径以「result 无 error」为准：`as` 为空的响应同样刷新可用性
            self._mark_reachable(dev)
            dev._query_failed_logged = False
            as_data = result.get("as")
            if not (isinstance(as_data, dict) and as_data):
                continue
            # 状态与故障一次性交给设备（fids 供 008/006 等品类判故障）
            dev.apply_state(as_data, result.get("fids"), result)
            _LOGGER.debug(
                "设备状态更新: %s power=%s current=%s target=%s mode=%s",
                dev.name, dev.parsed.get("power_on"),
                dev.parsed.get("current_temp"), dev.parsed.get("target_temp"),
                dev.parsed.get("mode"),
            )

        # 轮级通道健康：云端会话只探测一次（不按设备重复），并维护 DEGRADED 标记
        self._update_channel_health(self._evaluate_lan_round())

    def _mark_reachable(self, dev: WanjialeDevice) -> None:
        """本轮任一通道查询成功：清零失败计数，恢复可用时输出 1 条 INFO。"""
        dev._query_fail_streak = 0
        dev._last_seen_online = time.time()
        if not dev.online:
            dev.online = True
            _LOGGER.info("设备 %s 已恢复可用", dev.name)

    def _mark_unreachable(self, dev: WanjialeDevice) -> None:
        """本轮两通道都失败：连续失败达到阈值才转不可用（迁移时 1 条 INFO）。"""
        dev._query_fail_streak += 1
        if dev.online and dev._query_fail_streak >= REACHABLE_FAIL_THRESHOLD:
            dev.online = False
            _LOGGER.info(
                "设备 %s 连续 %d 轮查询失败，标记为不可用",
                dev.name, dev._query_fail_streak,
            )

    def _select_poll_targets(self) -> List[WanjialeDevice]:
        """本轮参与查询的设备：可用设备每轮都查，不可用设备降频到 60s 探测一次。"""
        now = time.time()
        return [
            dev
            for dev in self._devices
            if dev.online or now - dev._last_probe >= UNREACHABLE_PROBE_INTERVAL
        ]

    def _query_with_fallback(
        self, dev: WanjialeDevice, timeout: float, force: bool = False
    ) -> Dict[str, Any]:
        """局域网优先，失败回退云端。

        主因：局域网上设备会约 1 帧/秒主动推送增量（`cmd=post`），而
        `query_local_device` 的读循环会跳过非匹配帧，因此每轮查询顺带把积压读掉；
        若查询走云端，这条链路长期无人读，接收缓冲会无界增长。
        次因：状态不再依赖云端长连接，云端故障只影响回退路径。
        单轮耗时与走云端相差不大：设备是在自己的推送节拍上应答查询，
        所以收益主要不在速度。

        局域网不可用（未发现地址 / AP 隔离 / 退避窗口内）时回退云端，行为同前。
        """
        result: Dict[str, Any] = {"error": "无可用通道"}
        try:
            result = self._query_device_lan(dev, timeout, force=force)
        except Exception as err:  # noqa: BLE001
            # 该函数内部已兜住常规失败，走到这里属意料之外；有退避窗口，不会每轮触发
            _LOGGER.error("局域网查询 %s 异常：%s", dev.name, err, exc_info=True)
        if isinstance(result, dict) and result.get("error"):
            try:
                result = self._query_device_cloud(dev, timeout)
            except Exception as err:  # noqa: BLE001
                # 云端是最后一条通道，它异常即本次查询失败（与轮询循环共用失败态去重）
                self._report_query_failure(dev, err)
        return result

    def _query_device_cloud(self, dev: WanjialeDevice, timeout: float) -> Dict[str, Any]:
        if not getattr(self._protocol, "_socket", None):
            return {"error": "云端未建立长连接"}
        return self._protocol.query_device(dev.did, timeout=timeout)

    def _query_device_lan(
        self, dev: WanjialeDevice, timeout: float, force: bool = False
    ) -> Dict[str, Any]:
        """局域网查询；连接与认证都限制在本次轮询预算内。

        失败时记录退避（`_arm_lan_backoff`），避免"局域网持续不可用"被每轮重试放大。
        `force=True` 供不可用设备的 60s 探测使用：只跳过退避检查，探测失败仍照常
        记录退避，否则 60s 窗口内会每轮真连一次。
        """
        if not dev.is_lan_available():
            return {"error": "未发现局域网地址"}
        if not force and time.time() < self._lan_retry_after.get(dev.did, 0.0):
            return {"error": "局域网退避中"}
        # 本轮局域网健康默认失败，成功后置 True（退避/无地址都按失败计）
        self._lan_leg_ok[dev.did] = False
        try:
            # 连接按 did 维护：只检查/建立这台设备自己的链路
            if not self._protocol.is_local_connected(dev.did):
                if not self._protocol.connect_local(
                    dev.did, dev.local_host, dev.local_port, dev.lan_pin, timeout=timeout
                ):
                    self._arm_lan_backoff(dev)
                    return {"error": "局域网认证失败"}
            result = self._protocol.query_local_device(dev.did, timeout=timeout)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("局域网查询 %s 异常：%s", dev.name, err, exc_info=True)
            self._protocol.close_local(dev.did)  # 只关这台，不影响其它设备
            self._arm_lan_backoff(dev)
            return {"error": "局域网查询失败"}
        if isinstance(result, dict) and result.get("error"):
            self._arm_lan_backoff(dev)
        else:
            self._lan_retry_after.pop(dev.did, None)
            self._lan_leg_ok[dev.did] = True
        return result

    def _arm_lan_backoff(self, dev: WanjialeDevice) -> None:
        """记录局域网失败：`LAN_RETRY_BACKOFF_SECONDS` 内该设备直接走云端。"""
        self._lan_retry_after[dev.did] = time.time() + LAN_RETRY_BACKOFF_SECONDS

    def _report_query_failure(self, dev: WanjialeDevice, reason: Any) -> None:
        """记录「两条通道都没取到数据」。

        设备不可达会一直持续到恢复为止，因此只在进入失败态时记录一次，
        避免每轮轮询重复（恢复时由调用方清除标记）。
        """
        if dev._query_failed_logged:
            return
        dev._query_failed_logged = True
        _LOGGER.error("设备 %s 状态查询失败（局域网与云端均不可用）：%s", dev.name, reason)

    async def async_refresh_all(self) -> None:
        """异步刷新（HA coordinator 调用）。"""
        import asyncio

        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(None, self.refresh_all)
        except Exception:  # noqa: BLE001
            _LOGGER.error("async_refresh_all 失败", exc_info=True)

    # ------------------------------------------------------------------
    # HTTP 设备列表探针（12h 一次，只更新元数据）
    # ------------------------------------------------------------------
    def _try_refresh_device_list(self) -> None:
        """后台 HTTP 探针：启动时已拉取一次，之后每 DEVICE_LIST_REFRESH_SECONDS 一次。

        10144 只代表元数据过期：置 `_http_ok=False` 暂停探针，不影响可用性、
        状态与控制，也不在这里发起登录（会话修复由状态机统一负责）。
        """
        # 检查+更新必须原子化：每 10s 起一个线程，无锁时小概率双线程同时通过门控
        with self._device_list_gate:
            now = time.time()
            if now - self._http_checked_at < DEVICE_LIST_REFRESH_SECONDS:
                return
            self._http_checked_at = now

        # 已卸载 / 已停止自动修复时不发请求（单一事实源在 protocol._closed）
        if self._protocol._closed or self._auth_state in ("COOLDOWN", "REAUTH_REQUIRED"):
            return
        if not self._http_ok:      # 10144 后暂停，直到重新登录/重载
            return

        try:
            raw_list = self._protocol.get_devices()
        except SessionExpiredError:
            self._http_ok = False
            _LOGGER.warning("设备元数据已过期（会话失效），将暂停刷新直到重新登录/重载")
            return
        except Exception as err:  # noqa: BLE001
            # 网络/响应格式类错误保持现状：真实异常，保留堆栈
            _LOGGER.warning("后台刷新设备列表失败：%s", err, exc_info=True)
            return

        self._http_ok = True
        try:
            self._apply_device_list(raw_list)
        except Exception:  # noqa: BLE001
            # `_apply_device_list` 会调用 `dev.refresh()` → 品类解析；
            # 异常不得从 daemon 线程顶层逃逸（下个周期会重新拉取）。
            _LOGGER.error("应用设备列表时异常", exc_info=True)

    # ------------------------------------------------------------------
    # 通道健康（轮级）
    # ------------------------------------------------------------------
    def _probe_cloud_session(self) -> bool:
        """云端会话探测（四段）：每轮最多一次，不按设备重复。

        段零 心跳节拍：距上次心跳 ≥ 协商间隔 → 裸心跳（只发不收），失败即 False；
        段一 socket 为空 → connect_server()（补「局域网全好时无人重连」的缺口）；
        段二 socket 存在且接收新鲜（_last_rx_at 未超龄）→ 健康（零开销）；
        段三 接收静默超龄 → 先排空积压再 send_heartbeat_with_ack() 验证：
             有应答帧 → True（业务静默，不折腾）；
             无应答   → with_ack 已就地 close，再强制重握手校验会话
                        （会话死 → False → _cloud_down_rounds 增长）。

        「socket 存在」不再直接视为健康：FIN 半关 / 静默丢链下 TCP 仍是
        ESTABLISHED、sendall 仍会成功，只看 socket 存在与否，_cloud_down_rounds
        永不增长，全断自愈失效。重握手用既有 session_key（msg 10），非登录动作，
        无顶号风险。
        """
        proto = self._protocol
        sock = proto._socket
        if sock is not None:
            # 段零：心跳节拍维护（复用 send_heartbeat，只发不收；对齐 App 40s 节奏）
            if time.time() - proto._last_heartbeat >= proto._heartbeat_interval:
                if not proto.send_heartbeat():
                    return False                  # send 失败 → 已 close，本轮计失败
            # 段二：接收新鲜 → 健康
            stale_after = max(
                CLOUD_SOCKET_STALE_SECONDS_FACTOR * proto._heartbeat_interval,
                CLOUD_SOCKET_STALE_SECONDS_MIN,
            )
            if time.time() - proto._last_rx_at < stale_after:
                return True
            # 段三：静默超龄 → 先排空积压，再发心跳读新应答（现网 Recv-Q 可达 3125B）
            if proto.send_heartbeat_with_ack():
                return True
            # 无应答 → 僵死嫌疑成立：断开重握手（握手校验会话：死了 → False → 计数增长）。
            # 这行 close 是防御性的：with_ack 契约保证 False 时 socket 已空/已关，
            # close_server() 幂等（`if self._socket:`），契约成立时是空操作、成本为零；
            # 保留它让探测层不依赖 with_ack 失败路径的内部实现。
            proto.close_server()
            try:
                return bool(proto.connect_server())
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("云端会话重握手失败：%s", err)
                return False
        # 段一：socket 为空 → 主动握手
        try:
            return bool(proto.connect_server())
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("云端会话探测失败：%s", err)
            return False

    def _evaluate_lan_round(self) -> bool:
        """本轮局域网是否至少有一台设备查询成功。

        分母 = 具备局域网参数的设备；纯云端账号（分母为 0）按「本轮 LAN 全失败」计，
        否则会话过期后永远不会触发修复。退避中的设备不在 `_lan_leg_ok` 里，按失败计。
        """
        lan_devices = [dev for dev in self._devices if dev.is_lan_available()]
        if not lan_devices:
            return False
        return any(self._lan_leg_ok.get(dev.did, False) for dev in lan_devices)

    def _update_channel_health(self, lan_round_ok: bool) -> None:
        """更新两条通道的连续失败轮数，维护 DEGRADED 标记并触发会话修复。"""
        if getattr(self._protocol, "_closed", False):
            return
        if self._auth_state == "REAUTH_REQUIRED":
            # 终态：跳过探测，计数与 DEGRADED 迁移全部冻结（仅重载可退出）。
            # 否则凭据失效期间 socket 必为空，每轮都会真实 TCP+握手一次（≈8640 次/天）。
            return
        cloud_ok = self._probe_cloud_session()
        was_cloud_ok = self._cloud_session_ok

        self._cloud_session_ok = cloud_ok
        self._lan_ok = lan_round_ok
        self._cloud_down_rounds = 0 if cloud_ok else self._cloud_down_rounds + 1
        self._lan_fail_rounds = 0 if lan_round_ok else self._lan_fail_rounds + 1

        if cloud_ok:
            if not was_cloud_ok:
                _LOGGER.info("云端长连接已恢复")
            # 通道已恢复：退出 DEGRADED/COOLDOWN，清掉退避阶梯
            if self._auth_state in ("DEGRADED", "COOLDOWN"):
                self._auth_state = "OK"
            self._next_auth_retry_at = 0.0
            self._cooldown_step = 0
            return

        if lan_round_ok:
            # 有一条通道能控就不登录（不碰官方 App 会话），只标记降级
            if self._auth_state in ("OK", "COOLDOWN"):
                self._auth_state = "DEGRADED"
                self._next_auth_retry_at = 0.0
                _LOGGER.warning(
                    "云端会话不可用，但局域网仍可用；状态与控制正常，不重新登录"
                )
            return

        # 两条通道都不可用：只有 LAN 与云端会话同时连续失败到阈值才修复
        if self._auth_repair_needed():
            self._attempt_session_repair()

    def _auth_repair_needed(self) -> bool:
        return (
            self._lan_fail_rounds >= REPAIR_LAN_FAIL_ROUNDS
            and self._cloud_down_rounds >= REPAIR_CLOUD_FAIL_ROUNDS
        )

    def _reset_daily_counter_if_needed(self) -> None:
        today = time.strftime("%Y-%m-%d")
        if self._auth_daily_date != today:
            self._auth_daily_date = today
            self._auth_daily_count = 0

    def _enter_cooldown(self, reason: str) -> None:
        """瞬时失败：按 2h → 6h → 12h 阶梯退避（到达末级后保持 12h）。"""
        step = min(self._cooldown_step, len(COOLDOWN_STEPS_SECONDS) - 1)
        wait = COOLDOWN_STEPS_SECONDS[step]
        self._cooldown_step = min(step + 1, len(COOLDOWN_STEPS_SECONDS) - 1)
        self._next_auth_retry_at = time.time() + wait
        self._auth_state = "COOLDOWN"
        _LOGGER.debug(
            "会话修复暂停（%s），%d 秒后允许重试",
            reason, int(wait),
        )

    def _enter_reauth_required(self, reason: Any) -> None:
        """凭据连续失效：停止自动重登，等用户改密后重载。"""
        if self._auth_state == "REAUTH_REQUIRED":
            return
        self._auth_state = "REAUTH_REQUIRED"
        _LOGGER.error(
            "登录凭据持续无效（%s）。请检查账号密码，修正后重载本集成；"
            "在此之前不会再尝试自动登录。", reason,
        )

    def _attempt_session_repair(self) -> None:
        """全断后的唯一修复入口：登录 + 设备列表确认，带节流与退避。"""
        if not AUTO_RELOGIN_ENABLED or self._auth_state == "REAUTH_REQUIRED":
            return
        now = time.time()
        if now < self._next_auth_retry_at:      # COOLDOWN 未到期
            return
        if now - self._auth_last_login_at < RELOGIN_MIN_INTERVAL_SECONDS:
            return                              # 2h 最小间隔（不计失败、不登录）
        self._reset_daily_counter_if_needed()
        if self._auth_daily_count >= RELOGIN_DAILY_LIMIT:
            # 当日上限：次日零点再允许（本轮只置时间，避免每轮重复日志）
            if self._next_auth_retry_at < now:
                self._next_auth_retry_at = _next_midnight(now)
            return

        previous = self._auth_state
        self._auth_state = "RECOVERING"
        try:
            ok = self._protocol.relogin()
        except CredentialError as err:
            self._credential_fail_streak += 1
            if self._credential_fail_streak >= CREDENTIAL_FAIL_THRESHOLD:
                self._enter_reauth_required(err)
            else:
                self._enter_cooldown(f"凭据错误 {self._credential_fail_streak} 次")
            return
        except Exception as err:  # noqa: BLE001 - 瞬时故障统一退避
            self._credential_fail_streak = 0
            _LOGGER.debug("会话修复失败（瞬时故障）：%s", err)
            self._enter_cooldown("登录失败")
            return

        if not ok:
            # 60s 并发节流 / 协议已关闭：既不算失败也不改计数
            self._auth_state = previous
            return

        self._credential_fail_streak = 0
        self._cooldown_step = 0
        self._auth_last_login_at = time.time()
        self._auth_daily_count += 1
        self._next_auth_retry_at = 0.0

        # 登录后再拉一次设备列表确认会话真的可用；仍失败则按瞬时故障进入 COOLDOWN
        try:
            self._protocol.get_devices()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("重新登录后设备列表仍失败：%s", err)
            self._enter_cooldown("登录后设备列表失败")
            return

        self._http_ok = True
        self._http_checked_at = time.time()
        self._lan_fail_rounds = 0
        self._cloud_down_rounds = 0
        self._auth_state = "OK"
        _LOGGER.info("会话已恢复（重新登录成功）")

    def _apply_device_list(self, raw_list: List[Dict[str, Any]]) -> None:
        """只更新设备元数据与云端快照，不改 `online`（可用性由查询结果决定）。"""
        did_to_device = {dev.did: dev for dev in self._devices}
        for raw in raw_list:
            did = str(raw.get("did") or "")
            dev = did_to_device.get(did)
            if dev is None:
                _LOGGER.info("发现新设备: %s（需重载集成后生效）", _short_did(did))
                continue
            dev._raw = raw
            dev.name = str(raw.get("name") or dev.name)
            dev.model_id = str(raw.get("modelId") or dev.model_id)
            dev.ver = str(raw.get("ver") or dev.ver)
            dev.cloud_online = bool(raw.get("online"))
            if not dev.lan_pin and raw.get("lanPin"):
                dev.lan_pin = str(raw["lanPin"])
            dev.refresh()

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------
    def connect_server(self) -> bool:
        return self._protocol.connect_server()

    def close_server(self) -> None:
        self._protocol.close_server()

    def close_local(self, did: Optional[str] = None) -> None:
        """关闭局域网连接：指定 `did` 只关该设备，不指定则关闭全部。"""
        self._protocol.close_local(did)

    def close(self) -> None:
        _LOGGER.debug("关闭云端长连接与局域网连接")
        self._protocol.close()

    def reconnect(self) -> bool:
        _LOGGER.debug("重连长连接")
        self.close_server()
        return self.connect_server()

    def get_device_by_did(self, did: str) -> Optional[WanjialeDevice]:
        for dev in self._devices:
            if dev.did == did:
                return dev
        return None
