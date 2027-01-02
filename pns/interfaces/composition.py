# pns/interfaces/composition.py — 持久世界的应用组装边界
#
# P12 刻意停在服务面：`WorldLifecycleService` 知道一个世界怎么活、谁拥有它、
# 什么时候落盘，但它不知道**这台服务器**的存档根在哪、初始状态从哪份内容里
# 长出来、判分器背后接的是谁。那三件事是产品决定，属于这一层。
#
# 这一层只拥有四样东西，多一样都不要：
#
#   1. 一个配置好的 `FileWorldStore`，根目录由服务器决定（不接受浏览器传路径）。
#   2. 一个进程内唯一的 `WorldLifecycleService` —— 本进程里"谁拥有这个世界"
#      的唯一权威。
#   3. 从当前**已校验**的 `ContentRegistry` 造一份全新初始 `SessionState` 的
#      工厂。
#   4. 从服务器侧**冷**配置造 `RuntimeAdapters` 的工厂。
#
# 三条硬约束：
#
#   * **构造这个对象不碰磁盘。** 不建目录、不拿锁、不读存档、不起运行时。
#     `FileWorldStore` 和 `WorldLifecycleService` 的构造函数本来就是惰性的，
#     这里不许在它们前面加任何一次 I/O。import 这个模块更不许（有测试盯着）。
#   * **模型凭据、模型客户端、可调用策略、锁和活服务只从服务器侧来。** 它们
#     一个都不进请求体，也一个都不进存档。
#   * **进程收尾要说实话。** 正常关闭走 P12 的安全 close：停准入 → 等事务落定
#     → 最后一次 checkpoint → 归还所有权。这一步失败时**不**调用 release()——
#     release() 会把锁文件里的记录改成 "released"，也就是向下一个拥有者宣布
#     "上一个是干净走的"，而它不是。宁可让锁随进程消失、让下一个拥有者看到
#     `recovered_from`，也不要一句好听的假话。
#
# 配置重载与持久世界的关系（P7 × P12，这里定死）：**重载不被持久世界拒绝，
# 也影响不到已经开着的持久世界。** 理由是机制性的，不是约定：
#
#   * 重载只停 `SessionSupervisor` 里登记过的研究会话。持久世界不在那里登记，
#     也绝不该登记 —— 那等于让一次配置重载去掐一个正在跑的世界。
#   * 一个世界在打开的那一刻就把内容快照（场景、角色、模型设定）锁进了自己的
#     初始状态和适配器闭包里，跟研究会话锁快照是同一条规矩。重载换掉的是
#     全局引用，不是任何一份已经存在的 `WorldState`。
#   * 所以重载只喂**将来**的冷构造：下一次 create 用新内容，已经在跑的世界
#     的时钟、位置、频道成员、事件、观察和记忆一个字都不会被动。
import dataclasses
import os
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from uuid import uuid4

import pns.logic.router as router_mod
from pns.logic.simulation import MAX_GENERATION_TOKENS, GenerationTruncated, call_character
from pns.models.agency import AgencyBudget, AgencyError
from pns.models.event import Event, EventScope, EventType, new_event_id
from pns.models.session import SessionState
from pns.models.world_state import ActivityKind
from pns.runtime.autonomy.audit import AuditRequest, RouterAuditor
from pns.runtime.autonomy.clock_worker import ClockConfig, ClockWorkerError
from pns.runtime.autonomy.coordinator import AutonomyError
from pns.runtime.autonomy.generation import (
    AuthoredLinePolicy, GenerationError, _FailureReason, _LocalGenerationError,
)
from pns.runtime.autonomy.prompt import PromptedLineGenerator
from pns.runtime.autonomy.seeding import (
    ActivationCadence,
    SeedingError,
    seed_character_activations,
)
from pns.runtime.content_registry import ContentRegistry
from pns.models.clock_anchor import utc_now
from pns.runtime.event_commit import SPEECH_OCCUPANCY_CHECKED_FROM, EventCommitError
from pns.runtime.formal_world import (
    FormalWorldError,
    formal_session_state,
    formal_world,
)
from pns.runtime.memory.recall import MemoryRecall
from pns.runtime.persistence import (
    CheckpointPolicy,
    FileWorldStore,
    LifecycleError,
    RuntimeAdapters,
    WorldLifecycleService,
    validate_world_id,
)
from pns.runtime.provider_settings import ProviderSettingsError
from pns.runtime.provider_switch import SWITCH_GATE, ProviderSwitchGate
from pns.runtime.reload import BOUNDARY
from pns.runtime.rhythm import RhythmDirector
from pns.runtime.usage_ledger import (
    OPERATION_OK,
    OPERATION_TRUNCATED,
    PATH_GENERATION,
    PATH_JUDGE,
    SOURCE_WORLD,
    UsageLedger,
)
from pns.world.scene_compat import SceneMappingError

from .paths import DATA_DIR
from .cache_warmer import CacheWarmer
from .usage_meter import MeteredClient, UsageMeter
from pns.runtime.codex_quota import account_fingerprint
from pns.runtime.siwc_profile import SiwcSecret, load_profile
from pns.runtime.usage_breaker import CONTROL_OBSERVE, STATE_FILE, UsageBreaker
from pns.runtime.usage_pace import PACE_FILE, UsagePacer

# 存档根是**服务器配置**，不是浏览器能传的路径。环境变量在调用时才读，不在
# 导入时读 —— 导入这个模块不该固化任何一次进程环境的快照。
WORLD_ROOT_ENV = "PNS_WORLD_ROOT"
DEFAULT_WORLD_ROOT = DATA_DIR / "worlds"
# 用量账本（COST-1）在存档根的旁边：生产上是 /app/data/usage。
USAGE_DIR_NAME = "usage"
# 额度读数文件（COG-2，由单独的容器写）。不设就没有读数。控制方式默认 observe：只在
# 面板上展示；操作者改成 enforce 之后才据此停，并按周额度安排每天的次数（usage_pace）。
QUOTA_FILE_ENV = "PNS_CODEX_QUOTA_FILE"
QUOTA_CONTROL_ENV = "PNS_CODEX_QUOTA_CONTROL"

# 自主运行的节律与生成参数。全部是**服务器侧**配置：环境变量在调用时才读，
# 浏览器一个字节都传不进来（见 AutonomySettings.from_env）。
CLOCK_RATE_ENV = "PNS_CLOCK_RATE"
INTERVAL_SECONDS_ENV = "PNS_AUTONOMY_INTERVAL_SECONDS"
STOP_TIMEOUT_ENV = "PNS_AUTONOMY_STOP_TIMEOUT"
ACTIVATION_INTERVAL_ENV = "PNS_AUTONOMY_ACTIVATION_INTERVAL_MINUTES"
FIRST_DELAY_ENV = "PNS_AUTONOMY_FIRST_DELAY_MINUTES"
STAGGER_ENV = "PNS_AUTONOMY_STAGGER_MINUTES"
MAX_TOKENS_ENV = "PNS_AUTONOMY_MAX_TOKENS"
TEMPERATURE_ENV = "PNS_AUTONOMY_TEMPERATURE"
ACTIVATIONS_PER_RUN_ENV = "PNS_AUTONOMY_ACTIVATIONS_PER_RUN"
# 有人当着别人说话之后，多少模拟分钟后给在场的其他人一次回话机会；0 = 关。
REPLY_DELAY_ENV = "PNS_AUTONOMY_REPLY_DELAY_MINUTES"
REPLY_BURST_ENV = "PNS_AUTONOMY_REPLY_BURST_LINES"
WORLD_ACTION_CAP_ENV = "PNS_AUTONOMY_WORLD_ACTION_CAP"
# 前置门冷却（模拟分钟）：醒着、独处、没有新的外部观察时最多多久想一次；
# 睡着时一次都不想。0 = 关（每个节拍都问策略）。
QUIET_COOLDOWN_ENV = "PNS_AUTONOMY_QUIET_COOLDOWN_MINUTES"
# 提示词缓存续命（COST-2）：最后一次真实调用之后多少秒内续、每隔多少秒续一次。
# 窗口填 0 = 关。
WARM_WINDOW_ENV = "PNS_CACHE_WARM_WINDOW_SECONDS"
WARM_INTERVAL_ENV = "PNS_CACHE_WARM_INTERVAL_SECONDS"
# 正式世界的开局时刻。不设 = 正式世界定义里写的时刻（夜明け前是东京 19:00）；
# `now` = 按下开局的那一分钟，世界时间从第一分钟起就与现实对齐。认不出来的值
# 让开局响亮失败，不悄悄回落。
FORMAL_START_ENV = "PNS_FORMAL_START"

# 一个世界**一生**能提交多少个动作的上界（配置的上界，不是默认值）。
# 它跟单次 Start 的额度是两件事，见 AutonomySettings.world_action_cap。
MAX_WORLD_ACTION_CAP = 10_000_000

# 世界概览取一致快照时最多等多久。它跟提交事务抢同一把锁；一次只读的页面刷新
# 不该在那里挂 30 秒（会话默认值），等不到就如实说"世界正忙"，让页面下次再拉。
OVERVIEW_SNAPSHOT_TIMEOUT = 2.0


class CompositionError(RuntimeError):
    """这台服务器现在组装不出这次操作需要的东西。"""


class ContentUnavailable(CompositionError):
    """请求指定的冷内容（场景、角色）在当前已校验的内容包里不成立。"""


class AdaptersUnavailable(CompositionError):
    """运行时适配器造不出来 —— 缺凭据、缺模型配置，或者客户端起不来。

    它跟"绑定失败"是两件事：这一档是**还没拿到任何所有权**就已经知道跑不起来，
    所以它绝不会留下一个被锁住却没人跑的世界。
    """


def default_world_root() -> Path:
    """本进程的存档根。环境变量优先，否则仓库内 `data/worlds`。"""
    raw = os.environ.get(WORLD_ROOT_ENV, "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_WORLD_ROOT


def _env_number(name: str, default, cast):
    """读一个数值配置。**看不懂就响亮失败，绝不悄悄回落到默认值。**

    悄悄回落是这类配置最坏的行为：操作者把节拍从 30 秒改成 "30s"，服务器
    照常起来、照常按 30 秒跑，而他以为自己改成了别的。
    """
    raw = os.environ.get(name, "")
    if isinstance(raw, str):
        raw = raw.strip()
    if not raw:
        return default
    try:
        return cast(raw)
    except (TypeError, ValueError) as e:
        raise CompositionError(f"环境变量 {name} 不是合法数值：{raw!r}") from e


@dataclass(frozen=True)
class AutonomySettings:
    """自主运行的服务器侧设定：时钟节拍、开局排期节律、生成参数。

    它整份是**冷配置**：一个世界在打开的那一刻把它锁进自己的适配器闭包，
    之后改环境变量影响不到已经在跑的世界（跟内容快照同一条规矩）。
    """

    clock: ClockConfig
    cadence: ActivationCadence
    max_tokens: int = 1024
    temperature: float = 0.85
    # 这个世界**一生**能提交多少个动作（P9 的 `AgencyBudget`，计数从耐久的
    # Agency 日志推导，所以跨重启、跨恢复都成立）。
    #
    # P9 的默认值是 128，那个数字是给**研究会话**定的 —— 一局几十轮，128
    # 是个宽松的安全网。持久世界的"一个会话"就是这个世界的一辈子，于是按
    # 默认双角色节拍跑一个半小时就会撞上它，而且撞上之后每一条激活都被静静
    # 判成 rejected_budget，恢复存档也救不回来（计数就在存档里）。那不是
    # 安全网，那是定时哑火。
    #
    # 所以这里给的是一个**世界一生**尺度的数字，而"一次 Start 花多少"由
    # `clock.max_activations_per_run` 单独管、并且按 Start 重置。这个数字
    # 到顶时认知以 world_action_cap 关闭、状态里写明原因（调高它，然后重新
    # 打开这个世界），不会让世界在没人看得出原因的情况下永远失声。
    world_action_cap: int = 100_000
    # 回话机会的延迟（模拟分钟）。None = 关，只按固定节拍被考虑。
    reply_delay_minutes: Optional[int] = 1
    # 同一个频道 / 地点 30 分钟内说满这么多句，就不再给回话机会（见 AgencyBudget）。
    reply_burst_lines: int = 8
    # 前置门冷却（模拟分钟，PLAN-1 §8 定为 60）。None = 不设前置门。
    quiet_cooldown_minutes: Optional[int] = 60
    # 进程收尾时最多等每个时钟 worker 多少秒。比 clock.stop_timeout_seconds 短：
    # 停机不该被一次慢模型调用无限期拖住，而真正挡住"晚到的提交"的是 P11
    # 的终局 stop()，不是这次等待。
    shutdown_timeout_seconds: float = 3.0
    # 提示词缓存续命（COST-2，实施单 §1 的账本模拟）：最后一次真实调用后 20 分钟
    # 内、每 3 分钟续一次。3 分钟是给 mimo-v2.5 的（它的缓存 5 分钟上下就凉）；
    # v2.6 实测 8 分钟还在，迁过去之后可以放宽。窗口 0 = 不续命。
    warm_window_seconds: float = 1200.0
    warm_interval_seconds: float = 180.0

    def __post_init__(self) -> None:
        if not isinstance(self.clock, ClockConfig):
            raise CompositionError("clock 必须是 ClockConfig")
        if not isinstance(self.cadence, ActivationCadence):
            raise CompositionError("cadence 必须是 ActivationCadence")
        if isinstance(self.max_tokens, bool) or not isinstance(self.max_tokens, int):
            raise CompositionError(f"max_tokens 必须是整数，收到 {self.max_tokens!r}")
        if not 1 <= self.max_tokens <= MAX_GENERATION_TOKENS:
            raise CompositionError(
                f"max_tokens 必须落在 1–{MAX_GENERATION_TOKENS}，收到 {self.max_tokens}"
            )
        if isinstance(self.temperature, bool) or not isinstance(
            self.temperature, (int, float)
        ):
            raise CompositionError(f"temperature 必须是数字，收到 {self.temperature!r}")
        if not 0.0 <= float(self.temperature) <= 2.0:
            raise CompositionError(
                f"temperature 必须落在 0–2，收到 {self.temperature}"
            )
        if isinstance(self.shutdown_timeout_seconds, bool) or not isinstance(
            self.shutdown_timeout_seconds, (int, float)
        ):
            raise CompositionError("shutdown_timeout_seconds 必须是数字")
        if not 0 < float(self.shutdown_timeout_seconds) <= 60:
            raise CompositionError("shutdown_timeout_seconds 必须落在 (0, 60]")
        if isinstance(self.world_action_cap, bool) or not isinstance(
            self.world_action_cap, int
        ):
            raise CompositionError(
                f"world_action_cap 必须是整数，收到 {self.world_action_cap!r}"
            )
        if not 1 <= self.world_action_cap <= MAX_WORLD_ACTION_CAP:
            raise CompositionError(
                f"world_action_cap 必须落在 1–{MAX_WORLD_ACTION_CAP}，"
                f"收到 {self.world_action_cap}"
            )
        for name in ("warm_window_seconds", "warm_interval_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise CompositionError(f"{name} 必须是数字，收到 {value!r}")
        if not 0 <= float(self.warm_window_seconds) <= 6 * 3600:
            raise CompositionError("warm_window_seconds 必须落在 0–21600（0 = 不续命）")
        if not 30 <= float(self.warm_interval_seconds) <= 3600:
            raise CompositionError("warm_interval_seconds 必须落在 30–3600")
        try:
            self.agency_budget()
        except AgencyError as e:
            raise CompositionError(f"Agency 预算不合法：{e}") from e

    @classmethod
    def from_env(cls, *, production: bool = False) -> "AutonomySettings":
        """从环境变量读一份设定。校验全部由被构造的那几个对象自己做。

        生产环境的世界时间必须与现实 1:1：配了别的倍率就起不来（fail-closed）。
        """
        try:
            clock = ClockConfig(
                interval_seconds=_env_number(INTERVAL_SECONDS_ENV, 5.0, float),
                rate=_env_number(CLOCK_RATE_ENV, 1.0, float),
                require_real_time=production,
                stop_timeout_seconds=_env_number(STOP_TIMEOUT_ENV, 10.0, float),
                max_activations_per_run=_env_number(
                    ACTIVATIONS_PER_RUN_ENV, 200, int
                ),
            )
            cadence = ActivationCadence(
                interval_minutes=_env_number(ACTIVATION_INTERVAL_ENV, 15, int),
                first_delay_minutes=_env_number(FIRST_DELAY_ENV, 5, int),
                stagger_minutes=_env_number(STAGGER_ENV, 5, int),
            )
        except (ClockWorkerError, SeedingError) as e:
            raise CompositionError(f"自主运行配置不合法：{e}") from e
        return cls(
            clock=clock,
            cadence=cadence,
            max_tokens=_env_number(MAX_TOKENS_ENV, 1024, int),
            temperature=_env_number(TEMPERATURE_ENV, 0.85, float),
            world_action_cap=_env_number(WORLD_ACTION_CAP_ENV, 100_000, int),
            reply_delay_minutes=_env_number(REPLY_DELAY_ENV, 1, int) or None,
            reply_burst_lines=_env_number(REPLY_BURST_ENV, 8, int),
            quiet_cooldown_minutes=_env_number(QUIET_COOLDOWN_ENV, 60, int) or None,
            warm_window_seconds=_env_number(WARM_WINDOW_ENV, 1200.0, float),
            warm_interval_seconds=_env_number(WARM_INTERVAL_ENV, 180.0, float),
        )

    def agency_budget(self) -> AgencyBudget:
        """这个世界的 P9 预算。**每次新造一份** —— 它是冷配置，不共享实例。

        除了那条一生的动作上限，其余项一律沿用 P9 自己的默认：它们是每次
        判断的形状预算（一次激活最多几条提案、枚举多少合法动作、喂多少条
        观察），跟世界活多久没关系。
        """
        return AgencyBudget(
            max_committed_actions_per_session=self.world_action_cap,
            reply_delay_minutes=self.reply_delay_minutes,
            reply_burst_lines=self.reply_burst_lines,
            quiet_cooldown_minutes=self.quiet_cooldown_minutes,
        )

    def to_dict(self) -> Dict:
        return {
            **self.clock.to_dict(),
            "activation": self.cadence.to_dict(),
            "max_tokens": self.max_tokens,
            "temperature": float(self.temperature),
            "world_action_cap": self.world_action_cap,
            "quiet_cooldown_minutes": self.quiet_cooldown_minutes,
            "cache_warm": {
                "window_seconds": float(self.warm_window_seconds),
                "interval_seconds": float(self.warm_interval_seconds),
            },
        }


def _without_retries(client):
    """同一个 provider client，但不自动重试（SDK 默认重试 2 次）。

    anthropic / openai 的 client 都有 `with_options`；没有的（测试替身）原样用。
    """
    with_options = getattr(client, "with_options", None)
    if callable(with_options):
        return with_options(max_retries=0)
    return client


def _new_session_id(world_id: str) -> str:
    """新世界的会话身份。由服务器生成 —— 浏览器不许决定一个世界叫什么。"""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{world_id}_{stamp}_{uuid4().hex[:12]}"


class WorldControlPlane:
    """一个进程里持久世界的组装边界。

    `registry_provider` 和 `client_factory` 是显式的依赖缝，不是开关：生产上
    它们就是 `BOUNDARY.active` 和 `pns.logic.router.create_client`，测试可以
    换掉它们从而不联网跑完整条接口路径。没有第三条"测试模式"分支。
    """

    def __init__(
        self,
        *,
        root: Optional[Path] = None,
        registry_provider: Optional[Callable[[], ContentRegistry]] = None,
        client_factory: Optional[Callable[..., object]] = None,
        checkpoint_policy: Optional[CheckpointPolicy] = None,
        autonomy: Optional[AutonomySettings] = None,
        usage_ledger: Optional[UsageLedger] = None,
        switch_gate: Optional[ProviderSwitchGate] = None,
    ) -> None:
        self._root = Path(root) if root is not None else default_world_root()
        # 用量账本是运维数据：放在存档根**旁边**，不在任何一个世界的目录里，
        # 也不经过 FileWorldStore。构造它同样不碰磁盘。
        self._usage_ledger = (
            usage_ledger
            if usage_ledger is not None
            else UsageLedger(self._root.parent / USAGE_DIR_NAME)
        )
        # 两个构造函数都不碰磁盘。这一行之后，进程里依然没有目录、没有锁。
        self._store = FileWorldStore(self._root)
        self._service = WorldLifecycleService(self._store)
        self._registry_provider = (
            registry_provider if registry_provider is not None else BOUNDARY.active
        )
        self._client_factory = (
            client_factory if client_factory is not None else router_mod.create_client
        )
        # 世界入口与模型设置保存互斥（CFG-1 §5.2）：adapters 只在这三个入口按当时的
        # registry 建一次。
        self._switch_gate = switch_gate if switch_gate is not None else SWITCH_GATE
        self._autonomy = autonomy if autonomy is not None else AutonomySettings.from_env()
        if not isinstance(self._autonomy, AutonomySettings):
            raise CompositionError("autonomy 必须是 AutonomySettings")
        # 自动 checkpoint 需要一个驱动方在**已经完成的权威边界**上来问一句
        # （`checkpoint_if_due`）。时钟 worker 每一轮都问（见 pns/runtime/
        # autonomy/clock_worker.py），所以这里默认开着：每个边界问一次，最快
        # 一分钟落一次盘。合并规则由 P12 的 CheckpointPolicy 自己管。
        self._policy = (
            checkpoint_policy
            if checkpoint_policy is not None
            else CheckpointPolicy(every_boundaries=1, min_interval_seconds=60.0)
        )
        self._shutdown_lock = threading.Lock()
        self._usage_breaker: Optional[UsageBreaker] = None
        self._breaker_lock = threading.Lock()
        self._siwc_token: Optional[SiwcSecret] = None

    # ── 读 ──────────────────────────────────────────────────────────────
    @property
    def root(self) -> Path:
        return self._root

    @property
    def store(self) -> FileWorldStore:
        return self._store

    @property
    def usage_ledger(self) -> UsageLedger:
        return self._usage_ledger

    @property
    def service(self) -> WorldLifecycleService:
        """本进程里生命周期的唯一权威。接口层不在它之外维护任何一份真相。"""
        return self._service

    @property
    def checkpoint_policy(self) -> CheckpointPolicy:
        return self._policy

    @property
    def autonomy(self) -> AutonomySettings:
        return self._autonomy

    @property
    def switch_gate(self) -> ProviderSwitchGate:
        return self._switch_gate

    def registry(self) -> ContentRegistry:
        return self._registry_provider()

    def _breaker_for(self, *lines) -> Optional[UsageBreaker]:
        """任何一条线路走 ChatGPT 套餐，就交回这个进程共用的那一个闸门。"""
        siwc = [line for line in lines if line.api_format == "openai_siwc"]
        if not siwc:
            return None
        with self._breaker_lock:
            token = siwc[0].token
            if isinstance(token, SiwcSecret):
                self._siwc_token = token
            if self._usage_breaker is None:
                quota_file = os.environ.get(QUOTA_FILE_ENV, "").strip()
                control = os.environ.get(QUOTA_CONTROL_ENV, "").strip() or CONTROL_OBSERVE
                try:
                    self._usage_breaker = UsageBreaker(
                        self._usage_ledger.root / STATE_FILE,
                        clock=self._usage_ledger.now,
                        quota_path=Path(quota_file) if quota_file else None,
                        fingerprint=self._siwc_fingerprint,
                        control=control,
                        pacer=UsagePacer(
                            self._usage_ledger.root / PACE_FILE,
                            calls_since=self._siwc_calls_since,
                            requests_since=self._siwc_requests_since,
                            clock=self._usage_ledger.now,
                        ),
                    )
                except ValueError as e:
                    raise AdaptersUnavailable(
                        f"{QUOTA_CONTROL_ENV} 只能是 observe 或 enforce"
                    ) from e
            return self._usage_breaker

    def _siwc_calls_since(self, since: datetime) -> int:
        """套餐线路从那时起说成了几次。判分跟着生成走，不另数。"""
        records, _ = self._usage_ledger.read(since)
        return sum(
            1
            for record in records
            if record.protocol == "openai_siwc"
            and record.path == PATH_GENERATION
            and record.operation == OPERATION_OK
        )

    def _siwc_requests_since(self, since: datetime) -> int:
        """套餐线路从那时起发成了几个请求，生成和判分都算：花额度的是请求。"""
        records, _ = self._usage_ledger.read(since)
        return sum(
            1
            for record in records
            if record.protocol == "openai_siwc" and record.operation == OPERATION_OK
        )

    def _siwc_fingerprint(self) -> Optional[str]:
        """套餐线路此刻登着的账号，跟额度读数用同一种指纹。读不到就是 None。"""
        token = self._siwc_token
        if token is None:
            return None
        profile = load_profile(token.settings_dir, profile_id=token.profile_id)
        return account_fingerprint(profile.email) if profile and profile.email else None

    # ── 冷内容 → 一份全新的初始状态 ─────────────────────────────────────
    def new_session_state(
        self,
        *,
        world_id: str,
        scene_id: str,
        character_ids: Sequence[str],
        registry: ContentRegistry,
    ) -> SessionState:
        """从当前已校验内容造一份**新的**初始 SessionState。

        场景 id 在这里显式查表，不走 `registry.scene()` —— 那条路对未知 id 会
        静静回落到默认场景，而"我建的是 A，服务器给了我 B"是一次不该发生的
        无声替换。
        """
        if scene_id not in registry.scenes:
            raise ContentUnavailable(
                f"场景 '{scene_id}' 不在当前内容包（{registry.pack_name}）中"
            )
        scene = registry.scene(scene_id)

        ids = list(character_ids)
        if not ids:
            raise ContentUnavailable("一个世界至少需要一个角色")
        if len(set(ids)) != len(ids):
            raise ContentUnavailable("角色列表不能包含重复角色")
        for cid in ids:
            if not registry.has_character(cid):
                raise ContentUnavailable(
                    f"角色 '{cid}' 不在当前角色包（{registry.pack_name}）中"
                )
            if registry.character(cid).system_prompt is None:
                # 没有提示词的角色进得了世界，但一句话也说不出来：它的每一次
                # 激活都会在生成那一步失败。MVP-1 之前这只是"不会说话"，
                # 现在它是"每个周期烧一次失败的激活"，所以在建世界的时候就
                # 拒绝 —— 而且是在拿所有权之前。
                raise ContentUnavailable(
                    f"角色 '{cid}' 在当前角色包（{registry.pack_name}）里还没有"
                    "可用的提示词，不能进一个要自己开口的世界"
                )

        try:
            world_state = registry.new_world_state(scene, ids)
        except SceneMappingError as e:
            raise ContentUnavailable(str(e)) from e

        state = SessionState(
            session_id=_new_session_id(world_id),
            scene=scene["id"],
            characters=ids,
        )
        state.attach_world_state(world_state)
        state.initialize_runtime(scene["trigger"])
        return state

    # ── 服务器侧冷配置 → 运行时适配器 ───────────────────────────────────
    def build_adapters(
        self,
        registry: ContentRegistry,
        *,
        world_id: str = "",
        seed: Optional[Callable[[SessionState], None]] = None,
        allowance_renewal: Optional[str] = None,
    ) -> RuntimeAdapters:
        """造这个世界跑起来需要、但存档里没有的那些东西。

        判分器是真的 —— `RouterAuditor` 包着 `pns.logic.router.judge`，判分
        失败绝不退化成通过（见 audit.py）。凭据从服务器侧的内容快照来，
        既不进请求体也不进存档。

        策略也是真的：`AuthoredLinePolicy` 绑一个走真实模型的生成器
        （`PromptedLineGenerator`）。WEB-1 时这里刻意留空、退回
        `AbstainPolicy`，因为那时没有生成层 —— 现在有了，所以**绝不**再退回去：
        配置不全就在这里响亮失败（此刻还没有任何所有权被拿走），而不是开一个
        看起来正常、其实永远不说话的世界。

        四样东西的来源写死在这里，一样都不来自模型输出或请求体：

          * 客户端与凭据 —— 服务器侧的内容快照，`client_factory` 造一次；
          * 显示名 —— 冻结的 `ContentRegistry`；
          * 召回 —— 绑在**这一份**恢复/新建出来的状态上（所以是工厂不是实例）；
          * 判分 —— 真实 `RouterAuditor`，是台词进世界历史的唯一通道。

        `seed` 只在**创建**新世界时传进来。恢复路径不传，而且 P12 那侧会拒绝
        一份带播种器的恢复（见 `WorldLifecycleService.restore`）。
        """
        models = registry.models
        generation, judge_line = models.generation, models.judge
        try:
            has_tokens = bool(generation.token and judge_line.token)
        except ProviderSettingsError as e:
            if generation.api_format == "openai_siwc" or judge_line.api_format == "openai_siwc":
                raise AdaptersUnavailable(
                    "ChatGPT 套餐凭据文件损坏或不可读，请在服务器上核对 siwc_profiles.json，或在模型设置里换回 API Key 线路"
                ) from e
            raise AdaptersUnavailable(
                "模型凭据配置损坏或不可读，请检查服务器侧的模型设置"
            ) from e
        if not has_tokens:
            if generation.api_format == "openai_siwc" or judge_line.api_format == "openai_siwc":
                raise AdaptersUnavailable(
                    "ChatGPT 套餐未连接或已过期，请在这台机器上运行 python scripts/siwc_connect.py，或在模型设置里换回 API Key 线路"
                )
            raise AdaptersUnavailable(
                "还没有配置模型 API Key，判分器建不起来；请先在设置里完成配置"
            )
        if not models.generator_model:
            raise AdaptersUnavailable(
                "还没有配置生成模型，角色开不了口；请先在设置里完成配置"
            )

        # 这个工厂**收到过 API Key**，所以从它这里出来的任何东西都是不可信
        # 数据 —— 包括异常本身。
        #
        # 消息原文会带 key（"provider rejected sk-…" 是真实形状），这一点
        # 显而易见。不显而易见的是**类型名也会**：
        #
        #     raise type(api_key, (RuntimeError,), {})("rejected")
        #
        # Python 不校验类名，于是 `type(e).__name__` 就是那把 key。所以
        # "类型名装不下一把 key"是错的，而只要还有**任何**一处从异常派生
        # 的数据能过边界，这条边界就还是漏的。
        #
        # 因此对外这句话是**完全固定**的（只分"生成"还是"判分"）：不含 str(e)、
        # repr(e)、类型名，也不含异常的任何属性。原始异常留在 __cause__ 里，
        # 谁在服务器侧调试谁自己去看，不经过这条边界；这里同样刻意不打日志 ——
        # 把原文打出去只是换个地方泄漏。
        def build_client(line, what: str):
            try:
                return self._client_factory(line.token.reveal(), settings=line)
            except Exception as e:
                raise AdaptersUnavailable(
                    f"{what}模型客户端建不起来；请检查服务器侧的 provider 与凭据配置"
                ) from e

        raw_client = build_client(generation, "生成")
        raw_judge_client = build_client(judge_line, "判分")

        # 生成和判分各走各的线路、各有一个 client 和一个计量器（COST-1）：两条
        # 线路的协议可以不同，计量器的协议决定怎么读 usage，所以不能共用一个。
        # 两个计量器写同一本账。传输层由 MeteredClient 在 SDK 调用点记；操作层
        # 由下面两个闭包各开一个 operation，说明这次最后有没有产出能用的东西。
        # 续命状态属于这个世界、只挂在生成线路的 client 上（COST-2）：研究会话和
        # bench 的 client 不经过这里，所以永远不会续命。W/I 在这里从冻结的冷配置
        # 里取定，worker 不再回头读环境变量。
        warmer = (
            CacheWarmer(
                window_seconds=self._autonomy.warm_window_seconds,
                interval_seconds=self._autonomy.warm_interval_seconds,
                protocol=generation.api_format,
            )
            if self._autonomy.warm_window_seconds > 0 and generation.api_format != "openai_siwc"
            else None
        )
        def multiplier_of(line) -> Optional[str]:
            account = registry.accounts.get(line.account)
            return account.multiplier if account is not None else None

        breaker = self._breaker_for(generation, judge_line)
        meter = UsageMeter(
            self._usage_ledger,
            world_id=world_id,
            protocol=generation.api_format,
            prices=registry.price_table(),
            warmer=warmer,
            line=generation.name,
            account=generation.account,
            host=generation.host,
            multiplier=multiplier_of(generation),
            card=generation.card,
            source=SOURCE_WORLD,
            breaker=breaker if generation.api_format == "openai_siwc" else None,
        )
        judge_meter = UsageMeter(
            self._usage_ledger,
            world_id=world_id,
            protocol=judge_line.api_format,
            prices=registry.price_table(),
            line=judge_line.name,
            account=judge_line.account,
            host=judge_line.host,
            multiplier=multiplier_of(judge_line),
            card=judge_line.card,
            source=SOURCE_WORLD,
            breaker=breaker if judge_line.api_format == "openai_siwc" else None,
        )
        client = MeteredClient(raw_client, meter)
        judge_client = MeteredClient(raw_judge_client, judge_meter)
        if warmer is not None:
            # 续命用一份关掉 SDK 自动重试的 client：它的超时就是总时长上限，
            # 时钟不会被一次续命的重试拖住。同一个 meter：同一本账、同一把锁。
            # 第一次真要续命时才建，建 adapters 本身不碰 provider client。
            warmer.attach(
                None, meter,
                client_factory=lambda: MeteredClient(_without_retries(raw_client), meter),
            )

        def judge(request: AuditRequest) -> object:
            with judge_meter.operation(
                PATH_JUDGE, request.character_id, models.evaluator_model
            ) as op:
                result = _judge(request)
                # 能用的判分 = 世界会接受的判分：有分数、七维完整（audit.py 的
                # RouterAuditor 对不完整的一律不接受）。router.judge 把调用失败、
                # 解析失败、结构残缺的 JSON 都变成了"不完整"，这些都没判出东西，
                # 世界照样在等。
                op.settle(
                    isinstance(result, Mapping)
                    and "drift_score" in result
                    and result.get("dimensions_complete") is True
                )
                return result

        def _judge(request: AuditRequest) -> object:
            # `recent_lines` 是这个角色生成前自己看到的几行，只进判分提示，
            # 不进事件、观察或记忆（见 audit.py 的 AuditRequest）。
            return router_mod.judge(
                judge_client,
                request.character_id,
                request.text,
                # 自主路径上没有"第几轮"这个概念；它只出现在判分提示的措辞里。
                0,
                recent_history=[
                    {"role": "assistant", "content": line}
                    for line in request.recent_lines
                ],
                original_request="\n".join(request.task_instructions),
                situation_facts=list(request.situation_facts),
                grounded_evidence=(
                    {
                        "picshare_target_snapshot": (
                            request.grounded_evidence.to_dict()["picshare_target_snapshot"]
                        ),
                        "rumor_lines": list(request.grounded_evidence.rumor_lines),
                        # 生成时进了提示词的那几行。判分看不到，角色提起真事就会被
                        # 当成编的。
                        "recalled_memories": list(
                            request.grounded_evidence.recalled_memories
                        ),
                    }
                    if request.grounded_evidence is not None
                    else None
                ),
                registry=registry,
            )

        # 地点图与频道表是**冻结内容**（cold），只用来把 id 渲染成显示名。
        # 每个世界拿一份新的，不跨世界共享可变对象。
        locations = registry.new_location_graph()
        channels = registry.new_channel_registry()

        def call_model(character_id: str, view, history: List[Dict]) -> object:
            with meter.operation(
                PATH_GENERATION, character_id, models.generator_model
            ) as op:
                result = _call_model(op, character_id, view, history)
                op.settle(True)
                return result

        def _call_model(op, character_id: str, view, history: List[Dict]) -> object:
            # `view` 是角色作用域的世界投影（pns/runtime/autonomy/prompt.py），
            # **不是** WorldState：问它别人在哪，它抛错而不是回答。
            try:
                return call_character(
                    client,
                    character_id,
                    history,
                    view,
                    models.generator_model,
                    self._autonomy.max_tokens,
                    self._autonomy.temperature,
                    registry=registry,
                )
            except GenerationTruncated as e:
                op.outcome = OPERATION_TRUNCATED
                # 拿到了半句话。它长得跟一句完整的话一模一样，所以必须在这里
                # 就拦掉：提交下去就是让角色说了一句它没说完的话。可重试 ——
                # 下一次采样很可能就说得完。消息是我们自己的话，不含 provider
                # 那侧的任何东西。
                raise _LocalGenerationError(
                    _FailureReason.TRUNCATED, retryable=True
                ) from e
            except GenerationError as e:
                # 来自实际 provider 的异常，即便使用内部异常类也不信任消息。
                raise _LocalGenerationError(
                    _FailureReason.PROVIDER, retryable=e.retryable
                ) from e

        # 显示名整份从冻结内容包取一次：生成上下文里出现的每一个名字都来自
        # 这里，绝不来自模型输出。
        names = {
            cid: registry.character_name(cid) for cid in sorted(registry.characters)
        }
        # 记忆里存的是地点 / 频道 ID，召回渲染时换成同一份内容包里的显示名。
        location_names = {loc.location_id: loc.display for loc in locations}
        channel_names = {ch.channel_id: ch.display for ch in channels}
        generator = PromptedLineGenerator(
            call_model, locations=locations, channels=channels, names=names
        )

        def policy_factory(state: SessionState) -> AuthoredLinePolicy:
            # 召回绑在**这一份**状态上，所以每个角色只可能召回自己的记忆
            # （收窄那一行在 AuthoredLinePolicy._generation_context 里）。
            # 显示名来自冻结内容包，绝不来自模型输出。
            return AuthoredLinePolicy(
                generator,
                recall=MemoryRecall(state),
                names=names,
                location_names=location_names,
                channel_names=channel_names,
                generator_model=models.generator_model,
            )

        return RuntimeAdapters(
            auditor=RouterAuditor(
                judge,
                threshold=models.ooc_threshold,
                evaluator_model=models.evaluator_model,
                evaluator_provider=judge_line.provider,
                generator_model=models.generator_model,
                generator_provider=generation.provider,
            ),
            policy_factory=policy_factory,
            # 世界一生的动作上限。P9 的默认 128 是给研究会话定的，用在一个
            # 持久世界上等于给它设了个定时哑火（见 AutonomySettings）。
            budget=self._autonomy.agency_budget(),
            # 日常作息表来自**这一份**冻结的内容快照，跟提示词、显示名同一条
            # 规矩：世界打开的那一刻锁定，之后重载内容动不了已经打开的世界。
            rhythm=RhythmDirector(registry.rhythms()),
            content_revision=registry.revision,
            # WORLD-2 的维护入口用同一份冻结快照（新居民的作息、授予、冷图）。
            content=registry,
            seed=seed,
            allowance_renewal=allowance_renewal,
            warmer=warmer,
            usage_breaker=breaker,
        )

    # ── 生命周期操作 ────────────────────────────────────────────────────
    #
    # 这些方法只做组装和转交。所有权、修订号、dirty、running 的判断一律在
    # `WorldLifecycleService` 那一侧，这里不复制、不缓存、不预判。
    # 三个世界入口在闸门里从头跑到尾：读 registry、建 adapters、登记、起 worker 都
    # 在里面，保存不会插进"拿了旧快照、还没登记"的窗口。
    def create(
        self, *, world_id: str, scene_id: str, character_ids: Sequence[str]
    ) -> Dict:
        with self._switch_gate.world_entry():
            return self._create(world_id=world_id, scene_id=scene_id, character_ids=character_ids)

    def _create(
        self, *, world_id: str, scene_id: str, character_ids: Sequence[str]
    ) -> Dict:
        # 先过 ID：不合法的 ID 不该先把一份初始世界造出来再被拒。
        name = validate_world_id(world_id)
        if formal_world(name) is not None:
            raise ContentUnavailable(
                f"'{name}' 是正式世界，只能走正式开局（bootstrap），不能从遗留场景建"
            )
        registry = self.registry()

        def seed(bound: SessionState) -> None:
            # 开局排期。它在第一份存档写下去**之前**跑，所以要么这个世界带着
            # 排期诞生，要么它根本没诞生 —— 不存在"建好了但永远不会动"的世界。
            try:
                seed_character_activations(
                    bound.scheduler, bound.characters, self._autonomy.cadence
                )
            except SeedingError as e:
                raise ContentUnavailable(f"这个世界的开局排期播不下去：{e}") from e

        # 适配器先造：它失败时还没有任何所有权被拿走，也还没有白造一份初始
        # 世界出来。
        adapters = self.build_adapters(registry, world_id=name, seed=seed)
        state = self.new_session_state(
            world_id=name,
            scene_id=scene_id,
            character_ids=character_ids,
            registry=registry,
        )
        world = self._service.create(
            name,
            state,
            adapters=adapters,
            checkpoint_policy=self._policy,
            clock=self._autonomy.clock,
        )
        # 新世界的时间从此刻开始走，认知却是"还没 Start"：自动模型调用必须
        # 由操作者显式开启。
        return self._with_driver(world.status())

    def create_formal(self, world_id: str, *, operator: Optional[str] = None) -> Dict:
        with self._switch_gate.world_entry():
            return self._create_formal(world_id, operator=operator)

    def _create_formal(self, world_id: str, *, operator: Optional[str] = None) -> Dict:
        """按正式世界的规则开局（WORLD-1「夜明け前」）。

        开局时刻、时区、resident 都来自代码里的正式世界定义；位置、活动、频道
        在场取自作息表在开局那一刻所在的那一段；来源写进世界的 origin。
        跟普通创建一样走 P12：拿所有权、写第 1 版存档、起时钟 worker；认知是
        "还没 Start"。
        """
        name = validate_world_id(world_id)
        spec = formal_world(name)
        if spec is None:
            raise ContentUnavailable(f"'{name}' 不是已定义的正式世界")
        start_mode = os.environ.get(FORMAL_START_ENV, "").strip()
        if start_mode == "now":
            spec = dataclasses.replace(spec, start=None)
        elif start_mode:
            raise ContentUnavailable(
                f"{FORMAL_START_ENV} 只认 'now' 或不设，收到 {start_mode!r}"
            )
        registry = self.registry()

        def seed(bound: SessionState) -> None:
            try:
                seed_character_activations(
                    bound.scheduler, bound.characters, self._autonomy.cadence
                )
            except SeedingError as e:
                raise ContentUnavailable(f"这个世界的开局排期播不下去：{e}") from e

        # 续额策略来自代码里的正式世界定义（COG-1 §5），不来自存档。
        adapters = self.build_adapters(
            registry,
            world_id=name,
            seed=seed,
            allowance_renewal=spec.allowance_renewal,
        )
        # 开局状态和时钟锚点必须用**同一个**现实时刻。"now" 模式下模拟端是按下
        # 那一分钟的整分，现实端也截到同一个整分：否则按在 02:01:15 的世界会
        # 永远晚 15 秒走到每一分钟（WEB-2 F5）。"跟东京对齐"只在 1:1 时有意义；
        # 别的倍率下截掉的那几秒会被放大成模拟里的几小时，所以不截。
        pressed = utc_now()
        aligned = spec.start is None and self._autonomy.clock.rate == 1
        anchor_wall = pressed.replace(second=0, microsecond=0) if aligned else pressed
        try:
            state = formal_session_state(
                spec,
                registry,
                session_id=_new_session_id(name),
                wall=pressed,
                operator=operator,
            )
        except FormalWorldError as e:
            raise ContentUnavailable(str(e)) from e
        world = self._service.create(
            name,
            state,
            adapters=adapters,
            checkpoint_policy=self._policy,
            clock=self._autonomy.clock,
            anchor_wall=anchor_wall,
        )
        return self._with_driver(world.status())

    def decide_content_conflict(self, world_id: str, conflict_id: str, decision: str) -> Dict:
        """项目所有者对一条内容冲突的决定：adopted / declined / deferred。

        写进这个世界的内容账本并立即存盘；采用在下一次打开世界时生效。刻意
        没有 HTTP 入口与界面（WORLD-1 非目标），只给服务器侧的维护脚本用。
        """
        world = self._require_open(world_id)
        world.runtime.decide_content(conflict_id, decision)
        return self._with_driver(world.checkpoint("content_decision"))

    def restore(self, world_id: str) -> Dict:
        with self._switch_gate.world_entry():
            return self._restore(world_id)

    def _restore(self, world_id: str) -> Dict:
        name = validate_world_id(world_id)
        # 恢复不带播种器：存档里已经有这个世界自己的排期队列了。续额策略按世界
        # 名查代码里的正式世界定义，旧存档在下一次 Start 起续额（COG-1 §5）。
        spec = formal_world(name)
        adapters = self.build_adapters(
            self.registry(),
            world_id=name,
            allowance_renewal=spec.allowance_renewal if spec is not None else None,
        )
        world = self._service.restore(
            name,
            adapters=adapters,
            checkpoint_policy=self._policy,
            clock=self._autonomy.clock,
        )
        # 这个世界上一次可能是"Start 着"被关掉/被杀掉的，但恢复之后认知仍然
        # 是"还没 Start"：一次进程重启不该自己接着烧 API 额度。时间照走——
        # 离线那段由时钟 worker 逐边界补跑。
        return self._with_driver(world.status())

    def checkpoint(self, world_id: str) -> Dict:
        return self._with_driver(self._service.checkpoint(world_id, "manual"))

    def set_activity(self, world_id: str, character_id: str, activity) -> Dict:
        """由操作者把一名角色的当前活动作为类型化事件提交并立即存盘。"""
        world = self._require_open(world_id)
        try:
            kind = ActivityKind(activity)
        except ValueError:
            raise ContentUnavailable(f"未知的角色活动: {activity!r}") from None
        if character_id not in world.state.world_state.known_characters():
            raise EventCommitError(f"世界里不存在角色 '{character_id}'")
        current = world.state.world_state.activity_of(character_id)
        if current.kind is kind:
            status = world.status()
            # 上一次可能已经提交成功、只在 checkpoint 处失败。原样重试必须
            # 能把那笔内存状态补存下来，而不是卡在“已经是这个值”的冲突里。
            if status["dirty"]:
                status = world.checkpoint("activity_retry")
            return {
                "world": self._with_driver(status),
                "character_id": character_id,
                "activity": current.kind.value,
                "since": current.since.isoformat(),
                "changed": False,
                "event_id": None,
            }
        event = Event(
            event_id=new_event_id("activity"),
            type=EventType.CHARACTER_ACTIVITY_CHANGED,
            occurred_at=world.state.world_state.clock,
            scope=EventScope.PRIVATE,
            actor_id=character_id,
            payload={"activity": kind.value},
            correlation_id=world.state.session_id,
        )
        committed = world.runtime.commit_external_event(event)
        # 后台明确改状态是一笔操作者事务，不等自动 checkpoint 的节拍。
        world.checkpoint("activity_changed")
        record = world.state.world_state.activity_of(character_id)
        return {
            "world": self._with_driver(world.status()),
            "character_id": character_id,
            "activity": record.kind.value,
            "since": record.since.isoformat(),
            "changed": True,
            "event_id": committed["event_id"],
        }

    def close(self, world_id: str) -> Dict:
        # 刻意不透出 force：`close(force=True)` 会在最后一次 checkpoint 失败时
        # 照样归还所有权，代价是丢掉上一次成功 checkpoint 之后的全部工作。
        # 那是一次明确的人为放弃决定，不该做成一个后台按钮。
        #
        # 时钟 worker 由关闭本身先停：等不到它退出（多半卡在一次模型调用上）时
        # 关闭会被拒绝，世界仍开着，操作者稍后重试。
        return self._with_driver(self._service.close(validate_world_id(world_id), "closed"))

    def status(self, world_id: str) -> Dict:
        return self._with_driver(self._service.status(world_id))

    def list_worlds(self) -> Tuple[Dict, ...]:
        return tuple(self._with_driver(item) for item in self._service.list_worlds())

    # ── 认知开关（WORLD-1）──────────────────────────────────────────────
    #
    # Start/Stop 跟生命周期是**两件事**：P12 的 `running` 说的是"这个世界的
    # 运行时还接不接受写入"，`autonomy.state` 说的是"服务器会不会替这些角色
    # 花模型调用"。时间不归它们管——世界开着，时钟 worker 就一直在推。
    def start_autonomy(self, world_id: str, allowance: Optional[int] = None) -> Dict:
        """认知从下一个完整模拟分钟起可用。这是**唯一**会让服务器花 API 额度的入口。

        `allowance` 是这次 Start 的额度 N；None 时用配置的默认值。
        """
        world = self._require_open(world_id)
        self._worker(world).start_cognition(allowance)
        return self._with_driver(world.status())

    def stop_autonomy(self, world_id: str, reason: str = "operator") -> Dict:
        """认知从此刻起不可用。时间、作息照走；到期以 operator_paused 收尾。"""
        world = self._require_open(world_id)
        self._worker(world).stop_cognition()
        return self._with_driver(world.status())

    def set_quiet_time_events(self, world_id: str, record: bool) -> Dict:
        """拨「记录安静的分钟」，并立即存盘：运维决定不等自动 checkpoint 的节拍。"""
        world = self._require_open(world_id)
        try:
            result = world.runtime.set_quiet_time_events(record)
        except AutonomyError as e:
            # 运行时已经不接受写入（正在关闭、已停）：这是"此刻不许拨"，不是服务坏了。
            raise LifecycleError(f"世界 '{world_id}' 此刻不接受拨动: {e}") from e
        if result["changed"] or world.status()["dirty"]:
            # 上一次可能拨成功了、只在 checkpoint 处失败；原样重试要把它补存下来。
            return self._with_driver(world.checkpoint("quiet_time_events"))
        return self._with_driver(world.status())

    def autonomy_status(self, world_id: str) -> Optional[Dict]:
        world = self._service.opened(validate_world_id(world_id))
        if world is None or world.clock_worker is None:
            return None
        return world.clock_worker.status()

    # ── 世界概览（只读）─────────────────────────────────────────────────
    #
    # 给「世界」页看的：时钟、每位居民此刻的客观状态、最近的世界历史。它读的
    # 是 World History 这一层（客观记录），**不是**任何居民的经历或记忆——
    # 观察、曝光、记忆一概不读。provenance 也不透出：那是审计链路的内部结构。
    def overview(self, world_id: str, limit: int = 200) -> Dict:
        world = self._require_open(world_id)
        registry = self.registry()

        def resident_meta(character_id: str) -> Dict:
            try:
                meta = registry.character_metadata(character_id)
            except ValueError:
                # 内容包里已经没有这个角色：照实显示 ID，不猜名字。
                meta = {}
            name = str(meta.get("name") or character_id)
            return {"name": name, "unit": meta.get("unit")}

        with world.state.snapshot_boundary(timeout=OVERVIEW_SNAPSHOT_TIMEOUT) as state:
            ws = state.world_state
            residents = []
            for character_id in ws.known_characters():
                activity = ws.activity_of(character_id)
                residents.append(
                    {
                        "id": character_id,
                        **resident_meta(character_id),
                        "location_id": ws.location_of(character_id),
                        "activity": {
                            "kind": activity.kind.value,
                            "since": activity.since.isoformat(),
                        },
                        "availability": ws.availability_of(character_id).value,
                        "channels": ws.channels_for(character_id),
                    }
                )
            locations = [
                {"id": loc.location_id, "name": loc.name, "parent_id": loc.parent_id}
                for loc in ws.locations
            ]
            channels = [{"id": ch.channel_id, "name": ch.name} for ch in ws.channels]
            # 最近 limit 条非时间推进事件。时间推进会刷屏，而且"这段时间没发生事"
            # 本来就能从相邻两条事件的间隔里看出来。走 EventStore 的索引，不拷整份历史。
            recent = [
                {
                    "seq": seq,
                    "event_id": event.event_id,
                    "type": event.type.value,
                    "at": event.occurred_at.isoformat(),
                    "scope": event.scope.value,
                    "actor": event.actor_id,
                    "participants": list(event.participants),
                    "location_id": event.location_id,
                    "channel_id": event.channel_id,
                    "payload": event.to_dict()["payload"],
                }
                for seq, event in state.events.recent_non_clock(limit)
            ]
            clock = ws.clock.isoformat()
            total_events = len(state.events)
            first = state.events.first()
            first_event_at = first.occurred_at.isoformat() if first is not None else None
            occupancy_checked_from = ws.metadata.get(SPEECH_OCCUPANCY_CHECKED_FROM)

        return {
            "world_id": world.world_id,
            "clock": clock,
            "revision": world.revision,
            "autonomy": self.autonomy_status(world.world_id),
            "residents": residents,
            "locations": locations,
            "channels": channels,
            "events": recent,
            "total_events": total_events,
            "first_event_at": first_event_at,
            # 从这个序号（含）起的台词，在场名单在提交时核对过；之前的没有。None = 从未核对。
            "speech_occupancy_checked_from": occupancy_checked_from,
        }

    @staticmethod
    def _worker(world):
        worker = world.clock_worker
        if worker is None:
            raise LifecycleError(f"世界 '{world.world_id}' 没有时钟 worker（不按现实时间走）")
        return worker

    def world_admission(self, world_id: str, *, operator: str):
        """这个已打开世界的 WORLD-2 维护入口（地点扩展、居民入住）。

        经当前拥有世界的 PersistentWorld 与它的提交闸门执行；节律取本进程的
        服务器侧开局节律，跟开局播种同一份。
        """
        from pns.runtime.admission import WorldAdmission

        return WorldAdmission(
            self._require_open(world_id), cadence=self._autonomy.cadence, operator=operator
        )

    def _require_open(self, world_id: str):
        name = validate_world_id(world_id)
        world = self._service.opened(name)
        if world is None:
            raise LifecycleError(
                f"世界 '{name}' 没有在本进程里开着 —— 先创建或恢复它"
            )
        return world

    def _with_driver(self, status: Dict) -> Dict:
        """把时钟 worker 与认知的状态挂到一份世界状态上。

        `null` 的意思很具体：**这个世界没有在本进程里开着**。开着的世界一定有
        时钟 worker，它是停着还是在走、认知为什么不可用，都在这份状态里。
        """
        status["autonomy"] = self.autonomy_status(status["world_id"])
        return status

    # ── 进程收尾 ────────────────────────────────────────────────────────
    def shutdown(self, reason: str = "server shutdown") -> List[Dict]:
        """对本进程打开的每个世界尝试一次安全关闭，并如实报告结果。

        失败的那个**不**被 release：release() 会把锁记录写成 "released"，
        下一个拥有者于是看不到 `recovered_from`，也就是被告知"上一个是干净
        走的"。最后一次 checkpoint 都没成的世界不配这句话。锁本来就跟进程
        同生死，让内核收走它、让下一个拥有者看见真相，比一句好听的假话好。

        这里不额外承诺什么：进程被强杀时能恢复到的仍然只有最后一次成功的
        checkpoint（P12 的恢复边界，WEB-1 不加 WAL）。

        顺序是刻意的：**先请所有时钟 worker 停下**，再逐个关世界。等待是有界的
        （`shutdown_timeout_seconds`），因为一次慢模型调用不该把整个停机拖住；
        停不下来的那个世界关闭会失败，如实报告，不 release。正在写的存档不受这个
        上限管，会等它写完（见 PersistentWorld.stop_clock）。
        """
        with self._shutdown_lock:
            # 先关门再点名：点完名之后不会再冒出一个没人管的世界。
            self._service.seal()
            worlds = [
                world
                for world in map(self._service.opened, self._service.open_world_ids())
                if world is not None
            ]
            # 先全部发出停止请求，再逐个等：等前一个写盘时，后面的不再开新的一轮。
            for world in worlds:
                if world.clock_worker is not None:
                    world.clock_worker.stop(0)
            for world in worlds:
                world.stop_clock(self._autonomy.shutdown_timeout_seconds)
            reports: List[Dict] = []
            for world in worlds:
                name = world.world_id
                if self._service.opened(name) is None:
                    continue
                try:
                    status = self._service.close(name, reason)
                except Exception as e:
                    reports.append(
                        {
                            "world_id": name,
                            "closed": False,
                            "clean": False,
                            # 现读：等 worker 期间它可能又写完了一版。
                            "revision": world.revision,
                            "error": f"{type(e).__name__}: {e}",
                        }
                    )
                    continue
                reports.append(
                    {
                        "world_id": name,
                        "closed": bool(status["closed"]),
                        "clean": bool(status["clean"]),
                        "revision": status["revision"],
                        "error": status["last_error"],
                    }
                )
            return reports


__all__ = [
    "ACTIVATIONS_PER_RUN_ENV",
    "ACTIVATION_INTERVAL_ENV",
    "DEFAULT_WORLD_ROOT",
    "FIRST_DELAY_ENV",
    "INTERVAL_SECONDS_ENV",
    "MAX_GENERATION_TOKENS",
    "MAX_TOKENS_ENV",
    "MAX_WORLD_ACTION_CAP",
    "STAGGER_ENV",
    "STOP_TIMEOUT_ENV",
    "TEMPERATURE_ENV",
    "CLOCK_RATE_ENV",
    "WORLD_ACTION_CAP_ENV",
    "WORLD_ROOT_ENV",
    "AdaptersUnavailable",
    "AutonomySettings",
    "CompositionError",
    "ContentUnavailable",
    "WorldControlPlane",
    "default_world_root",
]
