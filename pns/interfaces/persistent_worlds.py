# pns/interfaces/persistent_worlds.py — 持久世界的 HTTP 边界
#
#     GET  /api/persistent-worlds
#     GET  /api/persistent-worlds/{world_id}
#     POST /api/persistent-worlds
#     POST /api/persistent-worlds/{world_id}/restore
#     POST /api/persistent-worlds/{world_id}/checkpoint
#     POST /api/persistent-worlds/{world_id}/activity
#     POST /api/persistent-worlds/{world_id}/close
#     POST /api/persistent-worlds/{world_id}/autonomy/start
#     POST /api/persistent-worlds/{world_id}/autonomy/stop
#     GET  /api/persistent-worlds/{world_id}/overview
#
# 这一层只做三件事：把请求翻译成一次生命周期调用、把 P12 的状态词汇原样交出去、
# 把失败翻译成一个稳定的类别 + 一句安全的话。它**不**判断一个世界能不能被
# checkpoint、归谁所有、是不是脏的 —— 那些判断只有一处，在
# `WorldLifecycleService` 里，而且必须只有一处：接口层复制一份，就会出现两个
# 都自称权威的答案，而浏览器看到的那个还慢一拍。
#
# 三条硬约束：
#
#   1. **绝不 `except Exception` 之后返回 200。** 每一档失败都有自己的 HTTP
#      状态和类别；认不出来的那一档是 500 `internal_error`，配一句不带堆栈、
#      不带内部结构的话。生命周期的确切失败必须**穿过**这层边界，而不是在
#      这里被抹平成"操作失败"。
#   2. **返回的是脱钩的数据。** P12 的 status() 每次返回全新结构，模型再拷一遍；
#      浏览器改自己那份，改不到进程里的任何状态。
#   3. **请求作用在服务器此刻的状态上。** 浏览器的判断可能已经过期，那就让它
#      拿到 409/404，然后重新拉一次权威状态 —— 而不是把过期的假设强推下去。
#
# 存档根是服务器配置。这里没有任何一条路径来自请求体，world_id 也只经过 P12
# 的 `validate_world_id`，不在这一层另写一套 ID 或路径规则。
from contextlib import contextmanager
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StrictBool, StrictInt

from pns.runtime.agency.policy import AgencyPolicyError
from pns.runtime.autonomy.audit import AuditError
from pns.runtime.autonomy.coordinator import AllowanceSpentToday, AutonomyError
from pns.runtime.autonomy.clock_worker import MAX_ACTIVATIONS_PER_RUN, ClockWorkerError
from pns.runtime.event_commit import EventCommitError
from pns.models.session import SessionFencedError, TransactionBoundaryError
from pns.models.world_state import ActivityKind
from pns.runtime.persistence import (
    ArchiveCorrupt,
    ArchiveError,
    ArchiveNotDurable,
    ArchiveNotFound,
    CheckpointError,
    ContentNotAdopted,
    LifecycleError,
    OwnershipError,
    OwnershipUnsupported,
    StorageError,
    WorldAlreadyOwned,
    WorldIdError,
)
from pns.runtime.provider_switch import ProviderSwitchBusy
from pns.runtime.reload import SettingsQuarantined

from .authz import (
    BREAK_GLASS_PRINCIPAL_ID,
    VIA_BEARER,
    RequestPrincipal,
    current_principal,
    principal_of,
)
from .composition import AdaptersUnavailable, ContentUnavailable, WorldControlPlane

router = APIRouter(prefix="/api/persistent-worlds", tags=["persistent-worlds"])

# 错误正文的长度上限。存档层的报错会带上出错位置和片段，敌对存档可以把它撑得
# 很长；截断让"一份坏存档"不能变成一条能撑爆后台的响应。
MAX_DETAIL_CHARS = 400


# ── 响应模型 ────────────────────────────────────────────────────────────
#
# 字段名沿用 P12 的状态词汇，一个都不为了 UI 好看而改名：后台和这一层对同一
# 件事必须用同一个词，否则读代码的人要在两套词汇之间做翻译。
class OwnerRecordModel(BaseModel):
    world_id: str
    pid: int
    host: str
    acquired_at: str
    renewed_at: str
    state: str


class CheckpointPolicyModel(BaseModel):
    every_boundaries: Optional[int] = None
    min_interval_seconds: float = 0.0
    on_close: bool = True


class DriverCadenceModel(BaseModel):
    """时钟 worker 的节拍与单次 Start 的额度。服务器侧配置，浏览器只能读。"""

    interval_seconds: float
    rate: float
    max_steps_per_iteration: int
    fault_threshold: int
    stop_timeout_seconds: float
    max_activations_per_run: int


class RunBudgetModel(BaseModel):
    """**这一份**授权的额度。不续额时一次 Start 一份，用完再按 Start。

    带续额策略（`renewal` 非空）时是"每个世界日最多 limit 次"：`used` /
    `remaining` 是这一天的，`renews_at` 到了续满，直到 Stop 或重启（COG-1）。
    它跟"这个世界一生做过多少"是两件事 —— 后者是 `world_actions`，跨重启、
    跨恢复都成立。
    """

    # 三个都为 null = 不限额（一次 Start 没给上限）。还没 Start 时是 Start 会给的配置值。
    limit: Optional[int] = None
    used: Optional[int] = None
    remaining: Optional[int] = None
    # 续额策略 id；null = 这份额度不续。
    renewal: Optional[str] = None
    # 下一次续满的模拟时刻。Stop / 还没 Start / 不续额时为 null。有值不承诺
    # 到时候能调用模型：故障、世界上限续额后仍在。
    renews_at: Optional[str] = None
    # 这一天额度的起点（Start 或上一次续额）。
    day_start: Optional[str] = None


class WorldActionsModel(BaseModel):
    """这个世界**一生**的动作用量与上限。

    用量从耐久的 Agency 日志推导，所以重启和恢复都换不来新的额度。`cap`
    为 null 表示读不出上限（不知道），不表示没有上限 —— 硬闸始终在引擎里。
    """

    committed: Optional[int] = None
    cap: Optional[int] = None
    remaining: Optional[int] = None


class DriverTickModel(BaseModel):
    """上一次 tick 的样子。失败的那次只有 `failed`。"""

    failed: bool = False
    from_clock: Optional[str] = None
    to_clock: Optional[str] = None
    minutes: Optional[int] = None
    due: Optional[int] = None
    processed: Optional[int] = None
    outcomes: Dict[str, int] = Field(default_factory=dict)
    checkpoint_revision: Optional[int] = None


class QuotaReadingModel(BaseModel):
    """单独的容器读来的 ChatGPT 套餐额度。`control=observe` 时只展示。"""

    state: str
    control: str
    read_at: Optional[str] = None
    five_hour_percent: Optional[float] = None
    weekly_percent: Optional[float] = None


class UsagePaceModel(BaseModel):
    """今天安排说几次（COG-2）。`control=observe`、没 Start 时没有。"""

    # 今天一共几次；深夜（世界时间 23:00）之前最多几次；到此刻放出几次；已经用了几次。
    target: int
    daytime: int
    released: int
    used: int
    night: bool
    # 放出的用完了，在等下一段、深夜或明天；resumes_at 是等到什么时候（世界时间）。
    holding: bool
    resumes_at: Optional[str] = None
    # quota = 按周额度算的；fallback = 没有可信读数，用固定次数。
    source: str


class UsagePauseModel(BaseModel):
    """ChatGPT 套餐线路的闸门：open / paused / probing，为什么停、下次何时试。"""

    state: str
    reason: Optional[str] = None
    since: Optional[str] = None
    next_probe_at: Optional[str] = None
    # 暂停状态文件读不出来或写不进去：重启后可能记不住这次暂停。
    state_error: bool = False
    quota: Optional[QuotaReadingModel] = None
    pace: Optional[UsagePaceModel] = None


class DriverStatusModel(BaseModel):
    """时钟 worker 与认知此刻的样子。

    它跟 P12 的 `running` 是**两件事**，而且这个区分必须保住：`running` 说的
    是"这个世界的运行时还接不接受写入"，`state` 说的是"服务器会不会替这些
    角色花模型调用"。一个 running=True 而 state=stopped 的世界就是"时间在走、
    没人在做决定"——那正是新建和恢复之后的默认状态，因为自动模型调用是
    opt-in 的。时间本身走没走看 `clock_state`。
    """

    world_id: str
    # running / stopped。Stop 只是一次认知时间线转换，不等任何线程，所以不再
    # 有 stopping 这一档；字段保留，恒为 false。
    state: str
    running: bool
    stopping: bool
    stopped: bool
    stop_reason: Optional[str] = None
    # 认知因花费边界关闭的原因：run_budget_exhausted / world_action_cap。
    exit_reason: Optional[str] = None
    ticks: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    last_error: Optional[str] = None
    last_tick_at: Optional[str] = None
    last_tick: Optional[DriverTickModel] = None
    # 下一条排期到期的**模拟**时刻。
    next_due_at: Optional[str] = None
    cadence: DriverCadenceModel
    # 两道花费边界，分开报，因为它们是两件不同的事：一道按 Start 重置，
    # 一道跟着这个世界一辈子。
    run_budget: RunBudgetModel
    world_actions: WorldActionsModel
    # 时钟（WORLD-1 设计 §7.1）。时钟 worker 跟着世界开关，不跟着 Start/Stop。
    worker_alive: bool = False
    worker_exit_reason: Optional[str] = None
    # catching_up / healthy / faulted
    clock_state: Optional[str] = None
    # 锚点换算出的此刻比世界时钟超前多少模拟分钟（负数：现实时钟落后）。
    clock_lag_minutes: Optional[int] = None
    last_clock_progress: Optional[str] = None
    fault_since: Optional[str] = None
    last_clock_error: Optional[str] = None
    # 认知此刻可不可用，为什么（全部原因，不选"主因"）。
    cognition_available: bool = False
    cognition_causes: List[str] = Field(default_factory=list)
    # ChatGPT 套餐线路的闸门（COG-2）；不走套餐线路的世界是 null。
    usage_pause: Optional[UsagePauseModel] = None


class ArchiveFootprintModel(BaseModel):
    """存档在磁盘上占了多少、分成了几卷（WORLD-1 存档增长设计 §2.5）。"""

    total_bytes: int
    # world.json 的字节数；还没有存档时是 null。
    world_bytes: Optional[int] = None
    segments: int
    sealed_events: int
    sealed_bytes: int
    active_events: int


class QuietTimeEventsModel(BaseModel):
    """「记录安静的分钟」开关（WORLD-1 存档增长设计 §3）。"""

    # true = 每个时钟步都记一条 world.time_advanced（默认）；false = 安静的步不记。
    record: bool
    # 当前值从哪一刻起生效（最近一次拨动的模拟时刻 / 现实时刻）；从没拨过是 null。
    since_sim: Optional[str] = None
    since_wall: Optional[str] = None
    flips: int = 0


class QuietTimeEventsRequest(BaseModel):
    # 严格布尔：一个拨了就影响整份世界历史的开关，不接受 "no" / 0 这类猜测。
    record: StrictBool


class AutonomyStartRequest(BaseModel):
    # 这次 Start 的额度 N。不给就用服务器配置的默认值。严格整数：一个决定花多少钱的
    # 数字，不接受 "300" / 300.5 / true 这类猜测。
    allowance: Optional[StrictInt] = Field(default=None, ge=1, le=MAX_ACTIVATIONS_PER_RUN)


class HeldSubjectModel(BaseModel):
    """一个登记过作息、此刻不能被作息驱动的居民，以及原因。"""

    subject: str
    character_id: str
    # pending / declined / deferred / missing_definition / adopted_absent
    reason: str
    # 针对此刻已采用版本的那条冲突记录。adopted_absent 没有可决定的记录。
    conflict_id: Optional[str] = None
    conflict_status: Optional[str] = None


class HeldModel(BaseModel):
    """世界打开着、却因为作息内容待决而不运行（CONTENT-4 过渡设计 v2）。"""

    reason: str
    subjects: List[HeldSubjectModel] = Field(default_factory=list)


class WorldStatusModel(BaseModel):
    """一个世界此刻的样子。字段含义与 P12 `PersistentWorld.status()` 一致。

    `null` 与 `false` 不是一回事，而且这个区分是本模型的要害：本进程没开着的
    世界，它的 running / dirty / clean 是**不知道**（null），不是"否"。
    """

    world_id: str
    session_id: Optional[str] = None
    revision: Optional[int] = None
    # 能恢复到的那一版。正常情况下等于 revision。
    durable_revision: Optional[int] = None
    dirty: Optional[bool] = None
    closed: Optional[bool] = None
    clean: Optional[bool] = None
    # 「本进程此刻持有这个世界的所有权」。它不回答"别的进程是不是拥有它"——
    # 那个问题只能靠去抢一次锁来回答，而状态查询不该有副作用。
    owned: bool = False
    owner: Optional[OwnerRecordModel] = None
    # 上一个拥有者**崩掉**时留下的记录。干净释放过的世界这里是 null。
    recovered_from: Optional[OwnerRecordModel] = None
    last_saved_at: Optional[str] = None
    last_checkpoint_reason: Optional[str] = None
    # 磁盘上那一版的耐久性。false = 在那儿、读得回来，但掉电之后可能回到上一版；
    # null = 这份句柄由存档恢复而来，没有携带可验证的目录同步证据。
    durable: Optional[bool] = None
    directory_synced: Optional[bool] = None
    last_error: Optional[str] = None
    # 只读这个世界的状态时发生的错误（比如存档读不出来）。它不代表操作失败。
    error: Optional[str] = None
    residue: List[str] = Field(default_factory=list)
    running: Optional[bool] = None
    stop_reason: Optional[str] = None
    # 作息内容待决、运行时已终局停止。正常世界和没开着的世界都是 null。
    held: Optional[HeldModel] = None
    clock: Optional[str] = None
    archive_path: Optional[str] = None
    boundaries_since_checkpoint: Optional[int] = None
    policy: Optional[CheckpointPolicyModel] = None
    quiet_time_events: Optional[QuietTimeEventsModel] = None
    archive: Optional[ArchiveFootprintModel] = None
    # 本进程有没有在推这个世界。`null` 的意思是**从来没为它起过驱动**，
    # 跟"起过、现在停着"不是一回事 —— 后者还带着上一次 tick 的错误。
    autonomy: Optional[DriverStatusModel] = None


class WorldListModel(BaseModel):
    worlds: List[WorldStatusModel]


class CreateWorldRequest(BaseModel):
    """建一个新世界需要的、而且**只需要**的东西。

    这里刻意收得很紧：只有 ID 和一份能被当前内容包校验的冷起始内容。模型凭据、
    模型客户端、可调用策略、锁、存档路径、会话身份一律是服务器侧的东西 ——
    它们既不该从浏览器进来，也不该进存档。
    """

    # 长度上限在这里就收掉：这三样都会变成报错文本里的字面量，不设上限的话
    # 一个巨大的请求体就能变成一条巨大的响应。真正的合法性判断仍然在服务器侧
    # （P12 的 validate_world_id、内容包查表），这里只是不让废话走那么远。
    world_id: str = Field(min_length=1, max_length=64)
    scene: str = Field(min_length=1, max_length=128)
    characters: List[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        min_length=1, max_length=32
    )


class ActivityUpdateRequest(BaseModel):
    character_id: Annotated[str, Field(min_length=1, max_length=64)]
    activity: ActivityKind


class OverviewActivityModel(BaseModel):
    kind: str
    since: str


class OverviewResidentModel(BaseModel):
    """一位居民此刻的**客观**状态。不是她感知到或记得的东西。"""

    id: str
    name: str
    unit: Optional[str] = None
    # 没有物理位置（只挂在频道上）时是 null。
    location_id: Optional[str] = None
    activity: OverviewActivityModel
    availability: str
    # 远程在场的频道。不是第二个物理位置。
    channels: List[str] = Field(default_factory=list)


class OverviewLocationModel(BaseModel):
    id: str
    name: str
    parent_id: Optional[str] = None


class OverviewChannelModel(BaseModel):
    id: str
    name: str


class OverviewEventModel(BaseModel):
    # 在世界历史里的序号（含被略去的时间推进事件），所以两条之间可以有空号。
    seq: int
    event_id: str
    type: str
    at: str
    scope: str
    actor: Optional[str] = None
    participants: List[str] = Field(default_factory=list)
    location_id: Optional[str] = None
    channel_id: Optional[str] = None
    payload: Dict[str, Any] = Field(default_factory=dict)


class WorldOverviewModel(BaseModel):
    """「世界」页：时钟、居民此刻的状态、最近的世界历史（World History 层）。

    只有开着的世界才有概览：关着的世界没有权威的"此刻"，读存档拼一个出来
    会把一份可能已经过时的快照当成现在。
    """

    world_id: str
    clock: str
    revision: int
    autonomy: Optional[DriverStatusModel] = None
    residents: List[OverviewResidentModel]
    locations: List[OverviewLocationModel]
    channels: List[OverviewChannelModel]
    # 最近的非时间推进事件，旧的在前。
    events: List[OverviewEventModel]
    # 整份世界历史的条数（含时间推进），和最早一条的时刻。
    total_events: int
    first_event_at: Optional[str] = None
    # 从这个序号（含）起的台词，在场名单在提交时核对过；之前的没有。None = 从未核对。
    speech_occupancy_checked_from: Optional[int] = None


class ActivityUpdateModel(BaseModel):
    world: WorldStatusModel
    character_id: str
    activity: ActivityKind
    since: str
    changed: bool
    event_id: Optional[str] = None


# ── 依赖 ────────────────────────────────────────────────────────────────
def get_control_plane(request: Request) -> WorldControlPlane:
    plane = getattr(request.app.state, "world_control_plane", None)
    if plane is None:  # pragma: no cover - create_app 总会装上一个
        raise _error(503, "control_plane_unavailable", "本进程没有装配持久世界组装边界")
    return plane


# ── 错误翻译 ────────────────────────────────────────────────────────────
def _safe(message: object) -> str:
    text = " ".join(str(message).split())
    if len(text) > MAX_DETAIL_CHARS:
        return text[: MAX_DETAIL_CHARS - 1] + "…"
    return text


def _error(status: int, category: str, message: object) -> HTTPException:
    return HTTPException(status, {"category": category, "message": _safe(message)})


def _translate(
    e: Exception, plane: WorldControlPlane, world_id: Optional[str], op: str
) -> HTTPException:
    """把一次生命周期失败翻译成一个稳定的类别。

    顺序是按继承关系排的，子类在前：`ArchiveNotFound` 和 `ArchiveNotDurable`
    都是 `StorageError`，`ArchiveCorrupt` 是 `ArchiveError`，`CheckpointError`
    是 `LifecycleError`。排错了就会把一次 404 说成 500。
    """
    if isinstance(e, WorldIdError):
        return _error(400, "invalid_world_id", e)
    if isinstance(e, ProviderSwitchBusy):
        return _error(409, "provider_switch_in_progress", e)
    if isinstance(e, SettingsQuarantined):
        return _error(503, "settings_quarantined", e)
    if isinstance(e, ContentUnavailable):
        return _error(400, "invalid_content", e)
    if isinstance(e, ContentNotAdopted):
        # 一个确定的结果，不是故障：冲突已经存盘、世界已经关闭并释放。逐主体的
        # 原因随错误一起给出，操作者照着它去记决定。
        return HTTPException(
            409,
            {
                "category": "content_not_adopted",
                "message": _safe(e),
                "subjects": [subject.to_dict() for subject in e.gate.blocked()],
            },
        )
    if isinstance(e, AdaptersUnavailable):
        return _error(503, "adapters_unavailable", e)
    if isinstance(e, AllowanceSpentToday):
        # 同一世界日里再 Start，这一天的 N 次已经用完：不是服务坏了，是不再白送一份。
        return _error(409, "allowance_spent_today", e)
    if isinstance(e, ClockWorkerError):
        return _error(409, "autonomy_refused", e)
    if isinstance(e, EventCommitError):
        return _error(409, "event_refused", e)
    if isinstance(e, TransactionBoundaryError):
        # 一次提交一直占着会话：只读请求等不到一致快照。暂时的，稍后再拉。
        return _error(503, "world_busy", "世界正在提交一次变更，稍后再试")
    if isinstance(e, SessionFencedError):
        return _error(409, "world_not_open", e)
    if isinstance(e, WorldAlreadyOwned):
        return _error(409, "world_already_open", e)
    if isinstance(e, OwnershipUnsupported):
        return _error(503, "ownership_unsupported", e)
    if isinstance(e, OwnershipError):
        return _error(409, "ownership_lost", e)
    if isinstance(e, ArchiveNotFound):
        return _error(404, "archive_not_found", e)
    if isinstance(e, ArchiveNotDurable):
        # 这一档方向特殊：那一版**已经在磁盘上**了，只是耐久性证实不了。
        # 所以它不是"没保存"，而是"保存了但保证不到"。
        return _error(500, "archive_not_durable", e)
    if isinstance(e, CheckpointError) and isinstance(e.__cause__, ArchiveNotDurable):
        # P12 会把这一档包进 CheckpointError（它必须抛，否则会被当成一次干净的
        # checkpoint），但包装不该把区分也一起吃掉：后台要知道该重试，还是该去
        # 确认那块盘。判据取自 `__cause__` 的类型，不是错误文本。
        return _error(500, "archive_not_durable", e)
    if isinstance(e, ArchiveCorrupt):
        return _error(422, "archive_corrupt", e)
    if isinstance(e, ArchiveError):
        return _error(422, "archive_unusable", e)
    if isinstance(e, CheckpointError):
        return _error(500, "checkpoint_failed", e)
    if isinstance(e, StorageError):
        return _error(500, "storage_failed", e)
    if isinstance(e, (AutonomyError, AgencyPolicyError, AuditError)):
        # 所有权已经拿到、状态也恢复出来了，但服务绑不上去或起不来。
        # P12 已经把所有权还回去了，所以这里不需要善后，只需要说清楚。
        return _error(500, "adapter_binding_failed", e)
    if isinstance(e, LifecycleError):
        # `LifecycleError` 是 P12 的"这次操作不被允许"，它涵盖几种含义完全不同
        # 的拒绝，而它们都不带自己的类型。分类用**已经发生的事实**（存档在不在、
        # 世界开没开着），不去猜错误文本 —— 文本会改，事实不会。判据取自
        # store / service，不是这一层自己记的账。
        if world_id is not None:
            try:
                if op in ("create", "bootstrap") and plane.store.exists(world_id):
                    return _error(409, "archive_already_exists", e)
                if op in (
                    "checkpoint",
                    "close",
                    "autonomy_start",
                    "autonomy_stop",
                    "quiet_time_events",
                    "overview",
                ) and (
                    plane.service.opened(world_id) is None
                ):
                    return _error(409, "world_not_open", e)
            except Exception:  # pragma: no cover - 分类失败不该盖住原始错误
                pass
        return _error(409, "lifecycle_refused", e)
    # 认不出来的那一档：对外只给一句不带内部结构的话，真相留在服务器日志里。
    print(f"[persistent-worlds] 未预期的失败: {type(e).__name__}: {e}", flush=True)
    return _error(500, "internal_error", "服务器内部错误，详情见服务器日志")


@contextmanager
def _translated(plane: WorldControlPlane, op: str, world_id: Optional[str] = None):
    try:
        yield
    except HTTPException:
        raise
    except Exception as e:
        raise _translate(e, plane, world_id, op) from e


def _status(payload: Dict[str, Any]) -> WorldStatusModel:
    return WorldStatusModel.model_validate(payload)


# ── 路由 ────────────────────────────────────────────────────────────────
@router.get("", response_model=WorldListModel)
def list_persistent_worlds(plane: WorldControlPlane = Depends(get_control_plane)):
    """磁盘上已知的世界，加上本进程开着的那些。"""
    with _translated(plane, "list"):
        return WorldListModel(worlds=[_status(item) for item in plane.list_worlds()])


@router.get("/{world_id}", response_model=WorldStatusModel)
def get_persistent_world(
    world_id: str, plane: WorldControlPlane = Depends(get_control_plane)
):
    """一个世界此刻的样子。

    状态面刻意不因为存档**读不出来**而失败：回答"这个世界怎么了"正是它的用处，
    一份坏存档要能在列表里显示成"坏了"。真去恢复它仍然会响亮失败。

    "根本没有这个世界"是另一回事，而且这个区分要保住：坏存档是一个存在的、
    出了问题的资源（200 + error），没有存档也没开着的 ID 是一个不存在的资源
    （404）。把后者也报成 200，后台就分不清"这个世界坏了"和"我打错了字"。
    """
    with _translated(plane, "status", world_id):
        status = plane.status(world_id)
        if not status["owned"]:
            try:
                known = plane.store.exists(world_id)
            except Exception:
                # 说不清就不说"没有"：宁可把一个存疑的世界如实报成"读不出来"，
                # 也不要宣布一个可能存在的世界不存在。
                known = True
            if not known:
                raise _error(404, "archive_not_found", f"世界 '{world_id}' 还没有存档")
        return _status(status)


@router.get("/{world_id}/overview", response_model=WorldOverviewModel)
def get_world_overview(
    world_id: str,
    limit: int = Query(200, ge=1, le=1000),
    plane: WorldControlPlane = Depends(get_control_plane),
):
    """一个开着的世界此刻的样子，外加最近 `limit` 条世界事件（不含时间推进）。

    这是客观记录，不是任何居民的经历或记忆。没开着的世界是 409 `world_not_open`。
    """
    with _translated(plane, "overview", world_id):
        return WorldOverviewModel.model_validate(plane.overview(world_id, limit))


@router.post("", response_model=WorldStatusModel, status_code=201)
def create_persistent_world(
    payload: CreateWorldRequest, plane: WorldControlPlane = Depends(get_control_plane)
):
    """建一个新世界，并当场写下第 1 版存档。绝不覆盖已经存在的存档。"""
    with _translated(plane, "create", payload.world_id):
        return _status(
            plane.create(
                world_id=payload.world_id,
                scene_id=payload.scene,
                character_ids=payload.characters,
            )
        )


@router.post(
    "/{world_id}/bootstrap", response_model=WorldStatusModel, status_code=201
)
def bootstrap_formal_world(
    world_id: str,
    request: Request,
    plane: WorldControlPlane = Depends(get_control_plane),
):
    """按正式世界的规则开局（WORLD-1「夜明け前」）。

    请求体里什么都不收：世界身份、时区、开局时刻、resident 全部来自服务器侧的
    正式世界定义，初始状态由已校验的内容推出。操作者身份记进世界的开局来源。
    已经有存档的世界不会被覆盖（409 `archive_already_exists`）。
    """
    principal = principal_of(request)
    with _translated(plane, "bootstrap", world_id):
        return _status(
            plane.create_formal(
                world_id, operator=principal.username if principal is not None else None
            )
        )


@router.post("/{world_id}/restore", response_model=WorldStatusModel)
def restore_persistent_world(
    world_id: str, plane: WorldControlPlane = Depends(get_control_plane)
):
    """把最后一次成功 checkpoint 的那个世界拿回来。没有空世界兜底。"""
    with _translated(plane, "restore", world_id):
        return _status(plane.restore(world_id))


@router.post("/{world_id}/checkpoint", response_model=WorldStatusModel)
def checkpoint_persistent_world(
    world_id: str, plane: WorldControlPlane = Depends(get_control_plane)
):
    """在一个安全边界上完整存一次。

    2xx 的含义很具体：这一版**真的**写下去了。写不下去是 500 `checkpoint_failed`，
    而且磁盘上仍然是上一版。目录同步证实不了时是 500 `archive_not_durable`——
    那一版在磁盘上，但掉电之后可能回到上一版。两者都不算成功。
    """
    with _translated(plane, "checkpoint", world_id):
        return _status(plane.checkpoint(world_id))


@router.post("/{world_id}/activity", response_model=ActivityUpdateModel)
def set_character_activity(
    world_id: str,
    payload: ActivityUpdateRequest,
    plane: WorldControlPlane = Depends(get_control_plane),
):
    """把角色当前活动作为世界事件提交并立即 checkpoint。"""
    with _translated(plane, "activity", world_id):
        return ActivityUpdateModel.model_validate(
            plane.set_activity(world_id, payload.character_id, payload.activity)
        )


@router.post("/{world_id}/quiet-time-events", response_model=WorldStatusModel)
def set_quiet_time_events(
    world_id: str,
    payload: QuietTimeEventsRequest,
    plane: WorldControlPlane = Depends(get_control_plane),
):
    """拨「记录安静的分钟」。只影响之后，已经写下的时间事件一条都不动。

    拨动本身作为一条策略记录进运维账本（随存档走，重启不会拨回去），并立即
    checkpoint。值与当前相同时什么都不记。
    """
    with _translated(plane, "quiet_time_events", world_id):
        return _status(plane.set_quiet_time_events(world_id, payload.record))


@router.post("/{world_id}/autonomy/start", response_model=WorldStatusModel)
def start_world_autonomy(
    world_id: str,
    payload: Optional[AutonomyStartRequest] = None,
    plane: WorldControlPlane = Depends(get_control_plane),
):
    """让认知从下一个完整模拟分钟起可用，并装满单次额度。

    请求体可选：`{"allowance": N}` 指定这次 Start 的额度，不给就用服务器配置的
    默认值。带续额策略的世界之后每天续满的也是这个 N。

    这是**唯一**一个会让服务器自己开始花 API 额度的入口，所以它是显式的：
    建世界、恢复世界、重启进程都不会替操作者按下它。时间不归它管——世界
    开着，时钟就在走。

    故障、现实时钟落后、世界上限还在时，Start 照样成功，但 `autonomy`
    如实报告认知仍不可用及原因（`cognition_causes`）。
    """
    with _translated(plane, "autonomy_start", world_id):
        allowance = payload.allowance if payload is not None else None
        return _status(plane.start_autonomy(world_id, allowance=allowance))


@router.post("/{world_id}/autonomy/stop", response_model=WorldStatusModel)
def stop_world_autonomy(
    world_id: str, plane: WorldControlPlane = Depends(get_control_plane)
):
    """认知从此刻起不可用。

    它是**可重启的暂停**，不是关闭：世界仍然开着，时间、作息照走，到期以
    operator_paused 收尾、不调模型。正在进行的那次模型调用回来之后，提交时
    按新区间判为不可用，世界不受影响。稍后可以再 Start。
    """
    with _translated(plane, "autonomy_stop", world_id):
        return _status(plane.stop_autonomy(world_id))


@router.post("/{world_id}/close", response_model=WorldStatusModel)
def close_persistent_world(
    world_id: str, plane: WorldControlPlane = Depends(get_control_plane)
):
    """按 P12 的固定顺序干净关闭：停准入 → 等事务落定 → 存 → 归还所有权。

    最后一次 checkpoint 失败时既不宣布干净关闭，也不归还所有权 —— 归还等于
    宣布"磁盘上那一份是安全的"。那种情况下这里返回 500，世界仍然开着、仍然
    属于本进程。
    """
    with _translated(plane, "close", world_id):
        return _status(plane.close(world_id))


# ── WORLD-2：地点扩展与居民入住（break-glass bearer 专用） ─────────────────
#
# 三个接口（实施单 §4.8；一扩展 + 四入住是五个独立原子结果，接口上逐笔可区分）：
#
#   POST /{world_id}/world2/preflight              只读：提议、指纹、可行与否、下一个窗口
#   POST /{world_id}/world2/operations             执行一笔；同 id 同请求的重试**可能补存**
#   GET  /{world_id}/world2/operations/{op_id}     从已提交历史查这一笔与它此刻的耐久档；不补存
#
# 鉴权（审查 F2）：中间件照旧管 401、operate / read 与跨源边界；这一组路由再加一个
# 主体依赖，只放行 break-glass 主体经 bearer 来的请求。admin 账户的浏览器会话、
# open-development 主体一律 403。不新增 scope：break-glass 的 scope 集合是固定的
# ALL_SCOPES，新 scope 会在中间件那一步把合法 bearer 也拦掉。
#
# 请求体在主体依赖**之后**才读：主体依赖挂在路由组上，FastAPI 先跑路由组的依赖、
# 再解端点参数，所以不合格的主体发畸形请求体，先得到的是鉴权拒绝。
def require_break_glass(request: Request) -> RequestPrincipal:
    principal = current_principal(request)
    if principal.principal_id != BREAK_GLASS_PRINCIPAL_ID or principal.via != VIA_BEARER:
        raise _error(
            403, "forbidden", "WORLD-2 维护接口只接受 break-glass bearer 凭据"
        )
    return principal


async def _world2_body(request: Request) -> Any:
    try:
        return await request.json()
    except ValueError:
        raise _error(422, "bad_request", "请求体不是 JSON") from None


def _world2_rejected(e) -> HTTPException:
    status = 422 if e.code == "bad_request" else 409
    return HTTPException(
        status, {"category": "world2_rejected", "outcome": "rejected", "code": e.code, "message": _safe(e)}
    )


@contextmanager
def _world2_translated(plane: WorldControlPlane, op: str, world_id: str):
    from pns.runtime.admission import AdmissionRejected

    try:
        yield
    except AdmissionRejected as e:
        raise _world2_rejected(e) from e
    except HTTPException:
        raise
    except Exception as e:
        raise _translate(e, plane, world_id, op) from e


_world2 = APIRouter(prefix="/{world_id}/world2", dependencies=[Depends(require_break_glass)])


@_world2.post("/preflight")
def world2_preflight(
    world_id: str,
    body: Any = Depends(_world2_body),
    principal: RequestPrincipal = Depends(require_break_glass),
    plane: WorldControlPlane = Depends(get_control_plane),
):
    """只读预检。没有副作用。"""
    with _world2_translated(plane, "world2_preflight", world_id):
        return plane.world_admission(world_id, operator=principal.principal_id).preflight(body)


@_world2.post("/operations")
def world2_execute(
    world_id: str,
    body: Any = Depends(_world2_body),
    principal: RequestPrincipal = Depends(require_break_glass),
    plane: WorldControlPlane = Depends(get_control_plane),
):
    """执行一笔（extension、admission 或 grants）。同 operation_id 同请求的重试只查询或补存。"""
    with _world2_translated(plane, "world2_execute", world_id):
        return plane.world_admission(world_id, operator=principal.principal_id).execute(body)


@_world2.get("/operations/{operation_id}")
def world2_operation(
    world_id: str,
    operation_id: str,
    principal: RequestPrincipal = Depends(require_break_glass),
    plane: WorldControlPlane = Depends(get_control_plane),
):
    """从已提交历史查一笔。不补存；要补存就用同一 operation_id 重发执行请求。"""
    with _world2_translated(plane, "world2_query", world_id):
        return plane.world_admission(world_id, operator=principal.principal_id).query(operation_id)


router.include_router(_world2)
