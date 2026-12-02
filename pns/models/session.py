import threading
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, FrozenSet, Iterator, List, Mapping, Optional, Sequence, Tuple

from pns.models.activation import ActivationError
from pns.models.activation_outbox import ActivationOutbox, ActivationOutboxError
from pns.models.activation_queue import ActivationQueue, ActivationQueueError
from pns.models.arrangement import ArrangementBook, sim, verify_arrangements
from pns.models.action import ActionEventMismatch, verify_agency_event
from pns.models.agency import AgencyError, AgencyLog, AgencyOutcome
from pns.models.clock_anchor import ClockAnchor, ClockAnchorError
from pns.models.content_ledger import ContentLedger, ContentLedgerError, genesis_from_origin
from pns.models.time_events import TimeEventPolicy, TimeEventPolicyError, time_gaps
from pns.models.cognition import (
    CognitionCause,
    CognitionTimeline,
    CognitionTimelineError,
    TransitionKind,
    allowance_used_on_day,
    consumes_allowance,
    day_end,
    next_boundary,
    unavailable_causes,
)
from pns.models.authored import AuthoredTextError, GenerationAudit
from pns.models.event import MOVE_ORIGIN_KEY, EventType
from pns.models.event_store import EventStore
from pns.models.exposure import ExposureDecision, ExposureLog, ExposureReason
from pns.models.memory import (
    MEMORY_ARCHIVE_VERSION,
    READABLE_MEMORY_ARCHIVE_VERSIONS,
    MemoryError,
    MemoryMismatch,
    MemoryRecord,
    MemoryStore,
    verify_memory_against_observation,
)
from pns.models.observation import (
    DEPARTED_PERCEIVED_TYPE,
    Observation,
    ObservationLog,
    event_type_for_perceived,
)
from pns.models.world_state import ActivityKind, WorldState


class SessionStateError(ValueError):
    """会话存档不自洽（各部分来自不同时刻、引用对不上、形状损坏等）。"""


class SessionFencedError(RuntimeError):
    """这份状态已经被关上了（世界关闭/放弃之后），或者此刻在只读快照块里。

    它存在的理由是：世界关闭并归还所有权之后，任何还握着旧引用的线程（例如
    一个醒得太晚的 worker）都不能再改这份内存状态。检查放在 SessionState 最底层
    的每一个受支持的写方法里，调用方拿不拿协调器闸门都绕不过去。
    """


class TransactionBoundaryError(RuntimeError):
    """拿不到这份状态的独占边界，因此现在取不到一致快照。

    它跟 SessionStateError 是两回事：那个说"这份数据本身有问题"，这个说
    "这一刻不能看"。两种原因：本线程正处在自己的事务里（看到的必然是半截），
    或者别人的事务占了太久（等超时了）。
    """


# 快照等一次事务让路的上限。事务里只有确定性的内存工作 —— 慢调用（生成、
# 判分）按设计都在事务之外 —— 所以正常情况下这个上限碰都碰不到。它防的是
# 另一件事：某条路径违反了锁顺序（拿着这份状态的边界，回头去拿别人的锁），
# 那本该是一次死锁，而这里把它变成一次**响亮的、能定位的失败**：等不到就
# 放手，把边界还给对方，让系统自己解开。
DEFAULT_SNAPSHOT_TIMEOUT = 30.0


@dataclass
class Turn:
    """A completed, persisted simulation turn with compatible projections."""

    turn_number: int
    character: str
    prompt: str
    response: str
    timestamp: str
    char_name: str = ""
    score: float = 0
    is_ooc: bool = False
    confidence: float = 0.0
    drift_type: str = ""
    reason: str = ""
    correction: Optional[str] = None
    correction_applied: Optional[str] = None
    needs_human_review: bool = False
    dimensions: Dict = field(default_factory=dict)
    dimensions_complete: bool = False
    methodology_version: str = ""
    scene_id: str = ""
    lore_tag: str = ""
    router_reference_status: str = ""
    generator_provider: str = ""
    generator_model: str = ""
    evaluator_provider: str = ""
    evaluator_model: str = ""

    def to_wire_dict(self) -> Dict:
        """Return the established WebSocket/history turn shape."""
        return {
            "turn": self.turn_number,
            "character": self.character,
            "char_name": self.char_name,
            "reply": self.response,
            "score": self.score,
            "is_ooc": self.is_ooc,
            "drift_type": self.drift_type,
            "reason": self.reason,
            "correction": self.correction,
            "needs_human_review": self.needs_human_review,
            # 深拷贝：投影不能把 Turn 的内部字典按引用交出去。
            "dimensions": deepcopy(self.dimensions),
            "dimensions_complete": self.dimensions_complete,
            "methodology_version": self.methodology_version,
            "generator_provider": self.generator_provider,
            "generator_model": self.generator_model,
            "evaluator_provider": self.evaluator_provider,
            "evaluator_model": self.evaluator_model,
        }

    def to_drift_record(self, session_id: str) -> Dict:
        """Return the established drift JSONL record shape."""
        return {
            "session_id": session_id,
            "turn": self.turn_number,
            "character": self.character,
            "char_name": self.char_name,
            "text": self.response,
            "drift_score": self.score,
            "confidence": self.confidence,
            "drift_type": self.drift_type,
            "reason": self.reason,
            "needs_human_review": self.needs_human_review,
            "correction": self.correction,
            "scene_id": self.scene_id,
            "lore_tag": self.lore_tag,
            "router_reference_status": self.router_reference_status,
            "dimensions": deepcopy(self.dimensions),
            "dimensions_complete": self.dimensions_complete,
            "methodology_version": self.methodology_version,
            "generator_provider": self.generator_provider,
            "generator_model": self.generator_model,
            "evaluator_provider": self.evaluator_provider,
            "evaluator_model": self.evaluator_model,
            "original_request": self.prompt,
            "correction_applied": self.correction_applied,
            "timestamp": self.timestamp,
        }

    def to_dict(self) -> Dict:
        """Serialize the complete authoritative turn state."""
        return {
            **self.to_wire_dict(),
            "prompt": self.prompt,
            "response": self.response,
            "timestamp": self.timestamp,
            "confidence": self.confidence,
            "correction_applied": self.correction_applied,
            "scene_id": self.scene_id,
            "lore_tag": self.lore_tag,
            "router_reference_status": self.router_reference_status,
        }

    @classmethod
    def from_dict(cls, payload: Dict) -> "Turn":
        """Rebuild a turn from to_dict(); the wire projection alone is not enough."""
        if not isinstance(payload, dict):
            raise SessionStateError("轮次记录必须是字典")
        for required in ("turn", "character", "prompt", "response", "timestamp"):
            if required not in payload:
                raise SessionStateError(f"轮次记录缺少必填字段: {required}")
        return cls(
            turn_number=payload["turn"],
            character=payload["character"],
            prompt=payload["prompt"],
            response=payload["response"],
            timestamp=payload["timestamp"],
            char_name=payload.get("char_name", ""),
            score=payload.get("score", 0),
            is_ooc=payload.get("is_ooc", False),
            confidence=payload.get("confidence", 0.0),
            drift_type=payload.get("drift_type", ""),
            reason=payload.get("reason", ""),
            correction=payload.get("correction"),
            correction_applied=payload.get("correction_applied"),
            needs_human_review=payload.get("needs_human_review", False),
            dimensions=deepcopy(payload.get("dimensions", {})),
            dimensions_complete=payload.get("dimensions_complete", False),
            methodology_version=payload.get("methodology_version", ""),
            scene_id=payload.get("scene_id", ""),
            lore_tag=payload.get("lore_tag", ""),
            router_reference_status=payload.get("router_reference_status", ""),
            generator_provider=payload.get("generator_provider", ""),
            generator_model=payload.get("generator_model", ""),
            evaluator_provider=payload.get("evaluator_provider", ""),
            evaluator_model=payload.get("evaluator_model", ""),
        )


@dataclass
class SessionState:
    """Authoritative mutable state for one simulation session."""

    session_id: str
    scene: str
    characters: List[str]
    turns: List[Turn] = field(default_factory=list)
    current_character_index: int = 0
    histories: Dict[str, List[Dict]] = field(default_factory=dict)
    pending_corrections: Dict[str, Optional[str]] = field(default_factory=dict)
    world_state: Optional[WorldState] = None
    # 客观世界历史。它不是 turns 的另一种写法：turns 是生成审计记录，
    # events 是"世界上发生过什么"。两者由 atomic_commit() 绑在一起提交。
    events: EventStore = field(default_factory=EventStore)
    # 角色主观感知。世界历史 ≠ 角色观察：一条事件只在角色确实感知得到时
    # 才会在这里留下一条投影，绝不按会话名单群发。
    observations: ObservationLog = field(default_factory=ObservationLog)
    # 曝光判定的解释日志，含拒绝。系统侧数据，只给测试和调试 UI 看，
    # 任何渲染角色上下文的路径都不许读它。
    exposures: ExposureLog = field(default_factory=ExposureLog)
    # 调度状态。它归会话所有，不归调度器所有：调度器是这份状态之上的服务，
    # 一个会话只能有一份。放在这里，会话存档就不可能出现"存了世界时钟却把
    # 队列和到期记录丢了"——那种存档恢复出来的世界是残缺的。
    activations: ActivationQueue = field(default_factory=ActivationQueue)
    activation_outbox: ActivationOutbox = field(default_factory=ActivationOutbox)
    # Agency 审计：每条到期资格被评估之后的结论，含"评估过但决定不动"。
    # 跟排期状态同一种归属 —— 它归会话所有，引擎只是它上面的服务。它是审计
    # 记录而不是世界真相：世界真相只有 events。
    agency: AgencyLog = field(default_factory=AgencyLog)
    arrangements: ArrangementBook = field(default_factory=ArrangementBook)
    catch_up_target: Optional[datetime] = None
    catch_up_operations: tuple = field(default_factory=tuple)
    # 角色主观记忆。它跟观察是两件事：观察是"感知到了什么"，记忆是"留下了
    # 什么"。同一种归属 —— 存储归会话所有，编码器只是它上面的服务。世界真相
    # 仍然只有 events，记忆改不动它，也改不动观察。
    memories: MemoryStore = field(default_factory=MemoryStore)
    # 认知时间线（WORLD-1）：Agency 日志第 p 条提交时，认知可不可用、为什么。
    # None 表示这个会话不区分"认知可用"——研究模式的场景会话就是这样。它是
    # 运维记录（Article XIII），不是世界真相，也不进任何角色的上下文。
    cognition: Optional[CognitionTimeline] = None
    # 作息段的耐久处置（WORLD-1 设计 §12.5）：记下"走不到"的段（segment_key），
    # 之后不再规划、也不再重复记。运维记录，不是世界事件。
    rhythm_dispositions: FrozenSet[str] = field(default_factory=frozenset)
    # 模拟时间与现实时间的锚点（WORLD-1 设计 §2）。只有持久世界有它；运维记录，
    # 不进 WorldState、不进任何角色的上下文。它总是跟认知时间线一起出现。
    anchor: Optional[ClockAnchor] = None
    # 正式世界采用了哪一版内容、以及冲突待决记录（WORLD-1 计划 §4.3）。只有
    # 正式世界有它；运维记录，不进任何角色的上下文。
    content: Optional[ContentLedger] = None
    # 安静的分钟记不记成世界事件（WORLD-1 存档增长设计 §3）。None 等于从没拨过
    # （record）。运维记录，不进任何角色的上下文。
    time_events: Optional[TimeEventPolicy] = None
    # WORLD-3 S2 §7.1：Picshare 浏览唤醒的已消费全局观察下标与每角色单槽在途租约。
    # 持久化进存档，确保并发与重启下同一浏览仅唤醒一次、且新观察不覆盖在途槽位。
    consumed_browse_obs_index: Dict[str, int] = field(default_factory=dict)
    claimed_browse_wake: Dict[str, Tuple[int, str]] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    status: str = "created"  # created / active / completed / paused / cancelled
    last_error: Optional[str] = None
    metadata: Dict = field(default_factory=dict)
    # 绑定在本会话上的调度器实例。类型刻意不写死：models 不许 import runtime，
    # 而"一个会话只有一份调度器"这件事必须由会话自己来判定，不能靠调用方自觉。
    # 它是运行时服务，不是状态，因此不进 to_dict()——存档里存的是 activations
    # 和 activation_outbox。
    scheduler: Optional[object] = field(default=None, repr=False, compare=False)
    # 同理，绑定在本会话上的 Agency 引擎实例。类型同样不写死：models 不许
    # import runtime，而"一个会话只有一个引擎"必须由会话自己判定。
    agency_engine: Optional[object] = field(default=None, repr=False, compare=False)
    # 同理，绑定在本会话上的记忆编码器实例。两个编码器各自带着自己的预算和
    # 别名表往同一份存储里写，"这条观察记过没有"就有两个都自称权威的答案。
    memory_encoder: Optional[object] = field(default=None, repr=False, compare=False)
    # 同理，绑定在本会话上的自主运行时协调器。它编排调度 → Agency → 生成 →
    # 判分 → 提交 → 曝光 → 记忆这条链，但不拥有其中任何一份状态：那些仍然
    # 归各自的服务和这个会话所有。
    autonomy: Optional[object] = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        # 这份状态的**独占边界**。一次事务和一次快照互斥，而且互斥由这一把锁
        # 线性化 —— 不是靠"先查一下有没有人在事务里"。查是**一个时刻的观察**，
        # 观察完到动手之间那一段窗口，别人照样可以开事务，于是快照和提交重叠，
        # 存下去的就是一份半截世界。
        #
        # 用可重入锁：一次提交里会嵌套另一次提交（协调器的外层事务里套着
        # Agency 的提交），同一个线程再进来必须放行。
        #
        # 刻意**不**做成 dataclass 字段：它不是会话状态的一部分，不进存档、
        # 不参与相等性比较，也不该出现在 repr 里。
        self._commit_gate = threading.RLock()
        # 记账：谁在事务里、嵌了几层。只在持着边界时改。可重入锁会放行同一个
        # 线程，所以"我自己是不是正在事务里"必须另外记 —— 否则事务内部取快照
        # 会畅通无阻地拿到一份半截世界。
        self._commit_thread: Optional[int] = None
        self._commit_depth = 0
        # 生命周期阶段，只能前进：building → live → fenced。
        #   building  组装期：可以恢复存档、绑定服务。
        #   live      已发布：只能通过受支持的写方法改；不能再整段换存档。
        #   fenced    已关上：任何受支持的写方法都失败。
        self._phase = "building"
        self._fence_reason: Optional[str] = None
        # 只读快照块的嵌套深度（本线程）。块内任何写方法都失败。
        self._read_only_thread: Optional[int] = None
        self._read_only_depth = 0
        # 时钟有主（持久世界）：只有调度器的推进事务能改世界时钟。
        self._clock_claimed = False
        self._clock_mover: Optional[int] = None

    # ── 生命周期阶段与写栅栏 ────────────────────────────────────────────
    @property
    def phase(self) -> str:
        return self._phase

    @property
    def fenced(self) -> bool:
        return self._phase == "fenced"

    def publish(self) -> None:
        """组装完成：从此不能再整段恢复存档或重新绑定服务。"""
        with self._commit_gate:
            if self._phase == "fenced":
                raise SessionFencedError(f"会话 '{self.session_id}' 已经关上，不能发布")
            if self._phase == "building":
                self._validate_assembled()
            self._phase = "live"

    def _validate_assembled(self) -> None:
        """发布前把各分区之间的约束整体再查一遍。

        三组 restore 各自只对照调用那一刻的其它分区；换个顺序调用（先恢复 Agency、
        再恢复投递箱），每一步都通过，拼出来的却是一份加载时会被拒绝的状态。发布
        是进入 live 的唯一入口，所以在这里按加载的同一套校验兜底。
        """
        clock = self.world_state.clock if self.world_state is not None else None
        _validate_history_against_clock(self, clock)
        _validate_schedule_against_clock(self.activations, self.activation_outbox, clock)
        _validate_agency_against_session(self, self.agency, clock)
        _validate_memories_against_session(self, self.memories, clock)
        _validate_cognition(self)
        _validate_time_gaps(self)
        _validate_browse_wake(self)
        verify_arrangements(self)
        if self.content is not None:
            try:
                self.content.check_genesis(
                    genesis_from_origin(self.world_state.metadata.get("origin"))
                )
            except ContentLedgerError as e:
                raise SessionStateError(f"内容账本不合法：{e}") from e

    def fence(self, reason: str) -> None:
        """不可逆地关上这份状态。等在跑的事务结束；事务内部调用直接拒绝。"""
        if not isinstance(reason, str) or not reason:
            raise SessionStateError("fence 的理由必须是非空字符串")
        if self.transaction_is_mine:
            raise TransactionBoundaryError("不能在自己的提交事务内部关上这份状态")
        with self._commit_gate:
            if self._phase != "fenced":
                self._phase = "fenced"
                self._fence_reason = reason

    # ── 时钟归属 ────────────────────────────────────────────────────────
    def claim_clock(self) -> None:
        """声明这份会话的世界时钟有主：此后只有调度器的推进事务能改它。

        持久世界在绑定服务的第一步就声明（见 RuntimeAdapters.bind）。之后直接调
        WorldState.advance_time()、从外部提交一条 world.time_advanced，都会在状态
        效果那一步被拒绝、整个事务回滚 —— 时钟不会绕过调度器（到期）、协调器
        （作息）与时间事件链往前走（第三方反向测试 B）。只能打开，不能关回。
        """
        self._clock_claimed = True

    @property
    def clock_claimed(self) -> bool:
        return self._clock_claimed

    @contextmanager
    def _moving_clock(self):
        """调度器推进事务内部：本线程此刻被允许改时钟。"""
        previous = self._clock_mover
        self._clock_mover = threading.get_ident()
        try:
            yield
        finally:
            self._clock_mover = previous

    def _check_clock_move(self) -> None:
        if self._clock_claimed and self._clock_mover != threading.get_ident():
            raise SessionStateError(
                "这个世界的时钟只能由调度器推进（runtime.advance / 时钟 worker），"
                "不能直接改 WorldState，也不能从外部提交时间事件"
            )

    def require_writable(self) -> None:
        """每个受支持的写方法的第一行。"""
        if self._phase == "fenced":
            raise SessionFencedError(
                f"会话 '{self.session_id}' 已经关上（{self._fence_reason}），不能再写"
            )
        if self._read_only_depth and self._read_only_thread == threading.get_ident():
            raise SessionFencedError("快照块内是只读的：不能在取快照的同时改状态")

    def _require_building(self, what: str) -> None:
        if self._phase != "building":
            raise SessionStateError(
                f"{what} 只能在会话组装期做；会话 '{self.session_id}' 已经是 {self._phase}"
            )

    @property
    def in_transaction(self) -> bool:
        """此刻有没有**任何**线程正处在一次 atomic_commit() 的中途。

        这是一次**瞬时读取**，只用来回答状态面上"现在忙不忙"，**不是**取快照
        的判据：读完的下一纳秒别人就可以开事务。真正的判据是
        snapshot_boundary()，它拿的是同一把锁。
        """
        return self._commit_depth > 0

    @property
    def transaction_is_mine(self) -> bool:
        """本线程是不是正处在自己开的事务里面。"""
        return self._commit_depth > 0 and self._commit_thread == threading.get_ident()

    @contextmanager
    def snapshot_boundary(
        self, timeout: Optional[float] = None
    ) -> Iterator["SessionState"]:
        """独占这份状态，直到块结束。块内不可能有任何事务在跑。

        它跟 atomic_commit() 抢的是**同一把锁**，所以这两件事真正互斥：块内
        取的 to_dict() 不可能跟一次提交重叠，也不可能撞上一次刚要开始的提交。
        只查一次 `in_transaction` 是不够的 —— 查完到动手之间那段窗口正是这条
        边界要消灭的东西。

        事务**内部**调用一律拒绝。可重入锁会放行同一个线程，而那一刻的世界是
        半截的（时钟推了、激活出队了、到期记录还没落箱），放行等于允许存下一份
        不存在过的世界。

        等不到就抛 TransactionBoundaryError，绝不无限期挂着：见
        DEFAULT_SNAPSHOT_TIMEOUT 的说明。

        锁顺序（全局唯一一条，写在这里也写在协调器里）：
        **协调器闸门 → 这条边界**。反过来拿会死锁。所以任何在事务内部回头去
        拿协调器闸门的代码，必须是那个已经持着闸门的线程自己（P11 的"事务内部
        stop()"就是这一种，它拿的是自己手上那把可重入锁）。
        """
        if self.transaction_is_mine:
            raise TransactionBoundaryError(
                "不能在自己的提交事务内部取快照：那一刻的世界是半截的"
                "（比如事件已经写了、记忆还没落地）"
            )
        wait = DEFAULT_SNAPSHOT_TIMEOUT if timeout is None else timeout
        if isinstance(wait, bool) or not isinstance(wait, (int, float)) or wait < 0:
            raise TransactionBoundaryError(f"快照等待上限必须是非负数字，收到 {wait!r}")
        if not self._commit_gate.acquire(timeout=wait):
            raise TransactionBoundaryError(
                f"等了 {wait} 秒也没能独占会话 '{self.session_id}' —— 有一次提交"
                "一直占着它。这一刻取不到一致快照，什么都没写。"
            )
        try:
            if self._phase == "fenced":
                raise SessionFencedError(
                    f"会话 '{self.session_id}' 已经关上（{self._fence_reason}），不再取快照"
                )
            # 块内只读：它持着跟事务同一把锁，所以若不设这道标记，块里的写入
            # 能绕过 atomic_commit() 的一切检查。
            self._read_only_thread = threading.get_ident()
            self._read_only_depth += 1
            try:
                yield self
            finally:
                self._read_only_depth -= 1
                if not self._read_only_depth:
                    self._read_only_thread = None
        finally:
            self._commit_gate.release()

    def attach_world_state(self, world_state: WorldState) -> None:
        """绑定本会话唯一一份权威 WorldState（只允许一次）。

        运行时和 SessionState 拿到的必须是同一个对象，不允许各存一份副本。
        """
        self._require_building("绑定世界状态")
        if not isinstance(world_state, WorldState):
            raise TypeError("world_state 必须是 WorldState 实例")
        if self.world_state is not None:
            raise RuntimeError("SessionState 已经绑定过 WorldState")
        if world_state._write_guard is not None:
            raise RuntimeError("这份 WorldState 已经挂在另一个会话上")
        # 世界状态的每个写方法都先问这份会话还能不能写（fence / 只读快照块）。
        world_state._write_guard = self.require_writable
        # 位置图与频道表是随存档走的静态结构。挂上会话就冻结，让它们各自的
        # add() 不再是一条绕过栅栏的写入口。运行期唯一的改法是 WORLD-2 的地点
        # 扩展：离线建好一张新图、提交时整体换引用（WorldState._replace_locations），
        # 回滚快照记着旧引用。
        world_state.locations._freeze()
        world_state.channels._freeze()
        self.world_state = world_state
        # 时间事件链从这一刻起算（WORLD-1 存档增长 / 全量审查 F3）。
        self.time_events = TimeEventPolicy(world_state.clock)
        world_state._clock_guard = self._check_clock_move

    def attach_scheduler(self, scheduler) -> None:
        """绑定本会话唯一一份调度器（只允许一次）。

        第二次绑定必须失败。两个调度器各自持有一份队列、却推进同一个时钟，
        产生的是两份互相看不见的"权威"排期：一份里的一次性激活触发之后，
        另一份仍然认为它还没触发。恢复存档也走同一个实例（就地替换它管理的
        队列与投递箱），不产生第二个并列实例。
        """
        self._require_building("绑定调度器")
        if self.scheduler is not None:
            raise RuntimeError("SessionState 已经绑定过调度器")
        for required in ("schedule", "advance_by", "acknowledge"):
            if not callable(getattr(scheduler, required, None)):
                raise TypeError(f"调度器必须提供 {required}()")
        self.scheduler = scheduler

    def attach_agency(self, engine) -> None:
        """绑定本会话唯一一份 Agency 引擎（只允许一次）。

        第二次绑定必须失败。两个引擎会对同一条到期资格给出两个互相看不见的
        结论，而先落地的那个已经把到期记录确认掉了 —— 于是"这条到期是怎么
        处理的"有两个都自称权威的答案。
        """
        self._require_building("绑定 Agency 引擎")
        if self.agency_engine is not None:
            raise RuntimeError("SessionState 已经绑定过 Agency 引擎")
        for required in ("propose", "commit", "evaluate"):
            if not callable(getattr(engine, required, None)):
                raise TypeError(f"Agency 引擎必须提供 {required}()")
        self.agency_engine = engine

    def attach_memory(self, encoder) -> None:
        """绑定本会话唯一一份记忆编码器（只允许一次）。

        第二次绑定必须失败。两个编码器会用各自的预算和别名表往同一份存储里
        写，于是"这条观察记过没有""这个会话还能记多少条"都有两个互相看不见的
        答案，而先落地的那个已经把记忆写进去了。
        """
        self._require_building("绑定记忆编码器")
        if self.memory_encoder is not None:
            raise RuntimeError("SessionState 已经绑定过记忆编码器")
        if not callable(getattr(encoder, "encode", None)):
            raise TypeError("记忆编码器必须提供 encode()")
        self.memory_encoder = encoder

    def attach_autonomy(self, coordinator) -> None:
        """绑定本会话唯一一份自主运行时协调器（只允许一次）。

        第二次绑定必须失败。两个协调器会各自从同一个投递箱里取到期资格、
        各自跑生成与判分、各自往同一份世界历史里提交，于是"这条到期是怎么
        处理的""现在到底在不在跑"都有两个都自称权威的答案 —— 跟绑第二个
        调度器 / 引擎 / 编码器是同一种错。
        """
        self._require_building("绑定自主运行时")
        if self.autonomy is not None:
            raise RuntimeError("SessionState 已经绑定过自主运行时协调器")
        for required in ("start", "stop", "status", "process_due"):
            if not callable(getattr(coordinator, required, None)):
                raise TypeError(f"自主运行时协调器必须提供 {required}()")
        self.autonomy = coordinator

    def initialize_runtime(self, scene_trigger: str) -> None:
        """Initialize per-character runtime state exactly once."""
        self.require_writable()
        if self.histories or self.pending_corrections:
            raise RuntimeError("SessionState runtime state has already been initialized")
        self.histories = {
            cid: [
                {
                    "role": "user",
                    "content": f"【场景】{scene_trigger}"
                    + ("\n请开始对话。" if index == 0 else ""),
                }
            ]
            for index, cid in enumerate(self.characters)
        }
        self.pending_corrections = {cid: None for cid in self.characters}

    def start(self) -> None:
        self.require_writable()
        if self.status != "created":
            raise RuntimeError("SessionRuntime.run() 只能调用一次")
        self.status = "active"

    @property
    def current_character(self) -> str:
        return self.characters[self.current_character_index]

    def history_for(self, character: str) -> List[Dict]:
        """这个角色的提示历史的副本。

        交出内部列表的话，拿着它的人在 fence 之后、只读快照块里照样能写会话。
        """
        return deepcopy(self.histories[character])

    def correction_for(self, character: str) -> Optional[str]:
        return self.pending_corrections[character]

    def record_observations(
        self,
        decisions: Sequence[ExposureDecision],
        observations: Sequence[Observation],
    ) -> None:
        """记录一次曝光判定的全部结果（判定日志 + 通过者的观察）。

        只应该由提交边界调用：观察必须和它所投影的那条事件同生共死，绕开
        atomic_commit() 单独写进来的观察回滚不掉。
        """
        self.require_writable()
        for decision in decisions:
            self.exposures._append(decision)
        for observation in observations:
            self.observations._append(observation)

    def record_memories(self, records: Sequence[MemoryRecord]) -> None:
        """把一批已经构造好的记忆写进存储。

        只应该由编码事务调用：记忆必须和它所依据的那条观察同生共死，绕开
        atomic_commit() 单独写进来的记忆回滚不掉。
        """
        self.require_writable()
        for record in records:
            if record.corrects_memory_id is not None and not self.memories.has(
                record.corrects_memory_id
            ):
                raise MemoryError(
                    f"更正记忆 '{record.memory_id}' 指向的原记忆 "
                    f"'{record.corrects_memory_id}' 已不存在"
                )
            self.memories._append(record)

    def record_turn(
        self, turn: Turn, observations: Optional[Sequence[Observation]] = None
    ) -> None:
        """Commit a persisted turn and all session-level consequences.

        observations 给出的是这次发言真正被谁感知到了，角色历史按它投影。
        只有不带运行时历史的纯记录状态（`histories` 为空）可以不给：那种状态
        只追加 turn，不投影任何东西。带着运行时历史却不给观察会直接报错——
        以前这里会退回"把这句话抄进每个角色的历史"的全知投影，那条路已经
        没有生产调用方了，留着只会让漏传观察的新代码悄悄变成全知。
        """
        self.require_writable()
        if turn.character not in self.characters:
            raise ValueError(f"Turn character is not part of session: {turn.character}")
        if bool(self.histories) != bool(self.pending_corrections):
            raise RuntimeError("SessionState runtime state is only partially initialized")
        if self.histories and observations is None:
            raise ValueError(
                "record_turn on a runtime session needs observations; "
                "the omniscient fallback was removed"
            )
        expected_turn = len(self.turns) + 1
        if turn.turn_number != expected_turn:
            raise ValueError(
                f"Turn number must be {expected_turn}, got {turn.turn_number}"
            )
        self.turns.append(turn)

        # A SessionState may also be used as a simple persisted record without
        # live LLM histories. Runtime-created states initialize both mappings
        # and therefore continue through the live-state updates below.
        if not self.histories:
            return

        if turn.is_ooc:
            self.pending_corrections[turn.character] = turn.correction
        else:
            self.pending_corrections[turn.character] = None


        # 新路径：角色历史是**观察的投影**，不是按会话名单复制文本。
        # 没有观察的角色，历史里就不会多出这一行。
        for observation in observations:
            line = observation.render_line()
            if line is None:
                continue
            observer = observation.observer_id
            # 观察可能来自世界里存在、但不属于这个会话生成名单的角色。
            # 他们确实感知到了（观察日志里有记录），只是这个会话不为他们
            # 生成台词，所以没有对应的历史。用 characters 判断而不是用
            # histories 有没有这个键 —— 后者会把"状态被改坏了"一起吞掉。
            if observer not in self.characters:
                continue
            role = "assistant" if observer == turn.character else "user"
            self.histories[observer].append({"role": role, "content": line})

    def add_turn(self, turn: Turn) -> None:
        """Backward-compatible alias for the pre-Phase-3 public API."""
        self.require_writable()
        self.record_turn(turn)

    def register_catch_up_target(self, target):
        """登记或扩大总目标；追加证据与快照在同一事务中更新。"""
        if not self.transaction_is_mine:
            raise SessionStateError("补跑目标登记必须在事务内")
        target = sim(target)
        old = self.catch_up_target
        if target < self.world_state.clock or (old is not None and target < old):
            raise SessionStateError("不能缩小未完成补跑目标")
        if target == old:
            return
        self._append_catch_up_operation("registered" if old is None else "expanded", target)
        self.catch_up_target = target

    def complete_catch_up_target(self):
        if not self.transaction_is_mine:
            raise SessionStateError("补跑完成必须在事务内")
        target = self.catch_up_target
        if (
            target is None
            or target != self.world_state.clock
            or self.activation_outbox.pending()
        ):
            raise SessionStateError("补跑尚未完成")
        self._append_catch_up_operation("completed", target)
        self.catch_up_target = None

    def _append_catch_up_operation(self, action, target):
        self.catch_up_operations += (
            {
                "sequence": len(self.catch_up_operations) + 1,
                "action": action,
                "at": self.world_state.clock.isoformat(),
                "target": target.isoformat(),
            },
        )

    @contextmanager
    def atomic_commit(self) -> Iterator["SessionState"]:
        """把一次提交里的会话可变状态绑成一个整体。

        覆盖：世界状态、事件历史、观察、曝光判定、轮次、角色历史、待纠正，
        调度器的排期队列与到期投递箱、Agency 审计日志，以及角色记忆。块内
        任何一步抛异常，它们会一起回到进入时的样子：不会出现"世界改了但事件
        没记下"、"事件记下了但轮次没落地"、"时间走了但队列没动"、"队列摘了但
        到期记录没落箱"、"动作提交了但审计没写"、"记忆写了一半而观察没留下"
        这些半提交状态中的任何一种。

        整段持有这份状态的独占边界（见 snapshot_boundary）：从记账那一刻起，
        直到回滚做完为止。所以两件事同时成立 ——

        * 一次快照绝不会跟一次提交重叠，**也不会跟一次刚要开始的提交重叠**：
          边界是在建立回滚快照**之前**拿的，不是之后。晚一步的话，"已经决定
          要提交、快照正在建"这段时间里状态看起来还是空闲的。
        * 两个线程不可能同时在同一份状态上开事务。以前它们会各自建一份回滚
          快照、再互相覆盖对方的回滚 —— 那不是竞态，是两份都不成立的事务。
        """
        with self._commit_gate:
            # 取锁之后、建回滚快照之前检查：fence 也拿这把锁，所以这里看到的
            # 阶段不会在事务中途变。
            self.require_writable()
            self._commit_depth += 1
            self._commit_thread = threading.get_ident()
            try:
                yield from self._atomic_commit_locked()
            finally:
                self._commit_depth -= 1
                if self._commit_depth == 0:
                    self._commit_thread = None

    @contextmanager
    def maintenance_boundary(self):
        """事务后写盘的维护边界。调用方须持有协调器闸门。"""
        if self.transaction_is_mine:
            raise TransactionBoundaryError("维护必须从最外层进入")
        with self._commit_gate:
            self.require_writable()
            yield from self._atomic_commit_locked()

    def _atomic_commit_locked(self) -> Iterator["SessionState"]:
        """atomic_commit() 的本体。调用方已经持着这份状态的独占边界。"""
        world = self.world_state
        world_snapshot = (
            world.snapshot_mutable_state() if world is not None else None
        )
        events_length = len(self.events)
        observations_length = len(self.observations)
        exposures_length = len(self.exposures)
        agency_length = len(self.agency)
        turns_length = len(self.turns)
        history_lengths = {cid: len(items) for cid, items in self.histories.items()}
        corrections = dict(self.pending_corrections)
        # 名单与轮转位置（WORLD-2）：入住在事务里给名单追加一人，失败时名单必须一起
        # 回到原样，否则会留下一个没有槽位、没有作息的"居民"。引用和内容都记。
        characters = self.characters
        characters_snapshot = list(characters)
        character_index = self.current_character_index
        # 引用和内容都要记：块内如果发生了存档恢复（restore_scheduler_archive
        # 和 restore_agency_archive 会整个换掉这几个容器），只回滚内容会留下
        # 换过之后的那一份。
        agency = self.agency
        memories = self.memories
        # 记内容而不是长度：编码腾位置时会从中间拿掉记录，截回原长度还原不了。
        memories_snapshot = memories._snapshot()
        activations = self.activations
        activations_snapshot = activations._snapshot()
        outbox = self.activation_outbox
        outbox_snapshot = outbox._snapshot()
        # 时间线是不可变值，记引用就够了：块内的转换只会换引用，不会改旧值。
        cognition = self.cognition
        dispositions = self.rhythm_dispositions
        anchor = self.anchor
        content = self.content
        arrangements = self.arrangements
        catch_up_target = self.catch_up_target
        catch_up_operations = self.catch_up_operations
        time_events = self.time_events
        consumed_browse = dict(self.consumed_browse_obs_index)
        claimed_browse = dict(self.claimed_browse_wake)
        try:
            yield self
        except BaseException:
            self.content = content
            self.arrangements = arrangements
            self.catch_up_target = catch_up_target
            self.catch_up_operations = catch_up_operations
            self.time_events = time_events
            self.consumed_browse_obs_index = consumed_browse
            self.claimed_browse_wake = claimed_browse
            self.cognition = cognition
            self.rhythm_dispositions = dispositions
            self.anchor = anchor
            if world_snapshot is not None:
                world._restore_mutable_state(world_snapshot)
            self.events._rollback_to(events_length)
            self.observations._rollback_to(observations_length)
            self.exposures._rollback_to(exposures_length)
            self.agency = agency
            agency._rollback_to(agency_length)
            self.memories = memories
            memories._restore(memories_snapshot)
            self.activations = activations
            activations._restore(activations_snapshot)
            self.activation_outbox = outbox
            outbox._restore(outbox_snapshot)
            del self.turns[turns_length:]
            for cid in list(self.histories):
                if cid in history_lengths:
                    del self.histories[cid][history_lengths[cid]:]
                else:
                    del self.histories[cid]
            self.pending_corrections.clear()
            self.pending_corrections.update(corrections)
            characters[:] = characters_snapshot
            self.characters = characters
            self.current_character_index = character_index
            raise

    def set_cognition(self, timeline: CognitionTimeline) -> None:
        """在**当前事务内**把认知时间线换成它的下一个版本。

        只能向后追加区间：新时间线必须以旧时间线为前缀，而且新区间的起点不能
        超过 Agency 日志此刻的长度。放在事务里，是为了让转换与 Agency 记录的
        追加共用同一把锁（全序），并随事务一起回滚。
        """
        self.require_writable()
        if not self.transaction_is_mine:
            raise SessionStateError("认知时间线只能在本线程的提交事务里修改")
        if not isinstance(timeline, CognitionTimeline):
            raise SessionStateError("只能设置 CognitionTimeline")
        previous = self.cognition
        if previous is not None and (
            timeline.intervals[: len(previous.intervals)] != previous.intervals
        ):
            raise SessionStateError("认知时间线只能追加区间，不能改写已有区间")
        if timeline.current.from_log > len(self.agency):
            raise SessionStateError("认知区间不能从一条还不存在的 Agency 记录开始")
        self.cognition = timeline

    def _admit_character(self, character_id: str) -> None:
        """把一位新居民加进名单（WORLD-2 入住事件的会话侧效果）。

        只在本线程的提交事务里调用（随事务回滚）。旧居民的位置与轮转顺序不变，
        新人排在末尾。会话若维护着逐角色的历史槽位，给她开一个**空的**：入住不是
        一个场景开场，不塞开场白（设计 D2）。
        """
        self.require_writable()
        if not self.transaction_is_mine:
            raise SessionStateError("新居民只能在本线程的提交事务里加入")
        if not isinstance(character_id, str) or not character_id:
            raise SessionStateError("character_id 必须是非空字符串")
        if character_id in self.characters:
            raise SessionStateError(f"'{character_id}' 已经在名单里")
        self.characters.append(character_id)
        # 存档规则：两张表要么都空、要么都覆盖整个名单（from_dict 校验）。
        if self.histories or self.pending_corrections:
            self.histories[character_id] = []
            self.pending_corrections[character_id] = None

    def set_anchor(self, anchor: ClockAnchor) -> None:
        """在当前事务内换锚点（开世界、换倍率）。随事务回滚。"""
        self.require_writable()
        if not self.transaction_is_mine:
            raise SessionStateError("锚点只能在本线程的提交事务里修改")
        if not isinstance(anchor, ClockAnchor):
            raise SessionStateError("只能设置 ClockAnchor")
        if self.cognition is None:
            raise SessionStateError("没有认知时间线的会话不走锚点时间")
        self.anchor = anchor

    def set_content(self, ledger: ContentLedger) -> None:
        """在当前事务内换内容账本（开局、记冲突、记决定）。随事务回滚。"""
        self.require_writable()
        if not self.transaction_is_mine:
            raise SessionStateError("内容账本只能在本线程的提交事务里修改")
        if not isinstance(ledger, ContentLedger):
            raise SessionStateError("只能设置 ContentLedger")
        previous = self.content
        try:
            if previous is None:
                # 开局那一版：只能在组装期、没有任何冲突记录，而且必须正是开局
                # 来源里记下的那几份作息。
                self._require_building("设置开局内容账本")
                if ledger.conflicts:
                    raise ContentLedgerError("开局内容账本不能带冲突记录")
                if self.world_state is None:
                    raise ContentLedgerError("先绑定世界状态，再设内容账本")
                ledger.check_genesis(
                    genesis_from_origin(self.world_state.metadata.get("origin"))
                )
            else:
                ledger.check_successor_of(previous)
                ledger.check_genesis(
                    genesis_from_origin(self.world_state.metadata.get("origin"))
                )
        except ContentLedgerError as e:
            raise SessionStateError(str(e)) from e
        self.content = ledger

    def set_time_events(self, policy: TimeEventPolicy) -> None:
        """在当前事务内换安静分钟策略（一次拨动）。只追加，随事务回滚。"""
        self.require_writable()
        if not self.transaction_is_mine:
            raise SessionStateError("时间事件策略只能在本线程的提交事务里修改")
        if not isinstance(policy, TimeEventPolicy):
            raise SessionStateError("只能设置 TimeEventPolicy")
        if self.time_events is None:
            raise SessionStateError("没有世界状态的会话没有时间事件策略")
        previous = self.time_events.records
        if policy.epoch != self.time_events.epoch:
            raise SessionStateError("时间事件链的起点不能改")
        if policy.records[: len(previous)] != previous or len(policy.records) != len(
            previous
        ) + 1:
            raise SessionStateError("时间事件策略一次只能追加一条拨动记录")
        if self.world_state is None or policy.records[-1].from_sim != self.world_state.clock:
            raise SessionStateError("拨动记录的 from_sim 必须是此刻的世界时钟")
        self.time_events = policy

    def add_rhythm_dispositions(self, keys) -> None:
        """在当前事务内记下新的"走不到"的作息段。只增不减。"""
        self.require_writable()
        if not self.transaction_is_mine:
            raise SessionStateError("作息处置只能在本线程的提交事务里记")
        keys = frozenset(keys)
        if not all(isinstance(key, str) and key for key in keys):
            raise SessionStateError("作息处置的键必须是非空字符串")
        self.rhythm_dispositions = self.rhythm_dispositions | keys

    # ── Picshare 浏览唤醒单槽原子租约（WORLD-3 S2 §7.1） ────────────────
    def claim_browse_wake(
        self, character_id: str, obs_index: int, due_id: str
    ) -> bool:
        """原子领取某角色的 Picshare 浏览唤醒单槽。

        每角色至多一个在途租约：
          - 已被同一 due_id 持有 → 返回 True，绝不覆盖原 obs_index；
          - 已被另一 due_id 持有 → 返回 False，绝不覆盖或抢占；
          - 当前空闲 → 原子写入 (obs_index, due_id) 并返回 True。
        """
        if not isinstance(character_id, str) or not character_id:
            raise SessionStateError("character_id 必须是非空字符串")
        if isinstance(obs_index, bool) or not isinstance(obs_index, int) or obs_index < 0:
            raise SessionStateError(f"obs_index 必须是非负整数，收到 {obs_index!r}")
        if not isinstance(due_id, str) or not due_id:
            raise SessionStateError("due_id 必须是非空字符串")
        with self._commit_gate:
            self.require_writable()
            existing = self.claimed_browse_wake.get(character_id)
            if existing is not None:
                return existing[1] == due_id
            self.claimed_browse_wake[character_id] = (obs_index, due_id)
            return True

    def settle_browse_wake(self, character_id: str, due_id: str) -> None:
        """在终局提交事务内推进已消费浏览下标并释放该 due_id 持有的租约。"""
        self.require_writable()
        if not self.transaction_is_mine:
            raise SessionStateError("浏览唤醒结算必须在本线程的提交事务里执行")
        existing = self.claimed_browse_wake.get(character_id)
        if existing is None or existing[1] != due_id:
            return
        claimed_index, _ = self.claimed_browse_wake.pop(character_id)
        previous = self.consumed_browse_obs_index.get(character_id, -1)
        self.consumed_browse_obs_index[character_id] = max(previous, claimed_index)

    def advance_character(self) -> None:
        self.require_writable()
        self.current_character_index = (
            self.current_character_index + 1
        ) % len(self.characters)

    def record_error(self, message: str) -> None:
        self.require_writable()
        self.last_error = message

    def complete(self) -> None:
        self.require_writable()
        self.status = "completed"

    def cancel(self) -> None:
        self.require_writable()
        if self.status == "active":
            self.status = "cancelled"

    def final_stats(self) -> Dict:
        scores = [turn.score for turn in self.turns]
        avg_score = sum(scores) / len(scores) if scores else 0
        return {
            "total_turns": len(self.turns),
            "ooc_count": sum(turn.is_ooc for turn in self.turns),
            "corrections": sum(
                bool(turn.correction) for turn in self.turns if turn.is_ooc
            ),
            "avg_score": round(avg_score, 2),
            "max_score": max(scores) if scores else 0,
        }

    def get_conversation(self) -> str:
        return "\n".join(
            f"{turn.character}: {turn.response}" for turn in self.turns
        )

    # ── 调度存档 ────────────────────────────────────────────────────────
    def scheduler_archive(self) -> Dict:
        """调度状态的持久化形状：队列、到期投递箱，以及它们对应的那一刻时钟。

        这是**唯一**一处定义调度存档形状的地方 —— PersistentScheduler.to_dict()
        直接返回它。同一份状态有两种写法，迟早会出现一种存得下、另一种读不回来。
        """
        return {
            "session_id": self.session_id,
            "clock": (
                self.world_state.clock.isoformat()
                if self.world_state is not None
                else None
            ),
            "queue": self.activations.to_dict(),
            "outbox": self.activation_outbox.to_dict(),
        }

    def restore_scheduler_archive(self, payload) -> None:
        """按存档就地恢复队列与投递箱。

        就地替换而不是新建一份：会话是这两样东西的权威所有者，绑在它上面的
        调度器读的始终是 self.activations / self.activation_outbox，所以恢复
        之后不会出现"调度器还抱着旧队列"这种两份权威并存的状态。

        三类不自洽一律拒绝：会话对不上、时钟对不上、队列/投递箱与那一刻的
        时钟对不上（排期不在未来、到期记录发生在未来）。
        """
        self._require_building("恢复调度存档")
        if not isinstance(payload, Mapping):
            raise SessionStateError("调度存档必须是字典")
        if payload.get("session_id") != self.session_id:
            raise SessionStateError(
                f"调度存档属于会话 '{payload.get('session_id')}'，不能恢复进会话 "
                f"'{self.session_id}'"
            )

        clock = _parse_clock(payload.get("clock"), "调度存档的 clock")
        world_clock = (
            self.world_state.clock if self.world_state is not None else None
        )
        if clock != world_clock:
            raise SessionStateError(
                f"调度存档的时钟 {clock} 与世界时钟 {world_clock} 不一致"
            )

        raw_queue = payload.get("queue")
        raw_outbox = payload.get("outbox")
        if not isinstance(raw_queue, Mapping):
            # 少了就当空的，等于一份丢了内容的存档能安静地恢复成"什么都没排"。
            raise SessionStateError("调度存档缺少 queue")
        if not isinstance(raw_outbox, Mapping):
            raise SessionStateError("调度存档缺少 outbox")
        try:
            activations = ActivationQueue.from_dict(dict(raw_queue))
            outbox = ActivationOutbox.from_dict(dict(raw_outbox))
        except (ActivationQueueError, ActivationOutboxError, ActivationError) as e:
            raise SessionStateError(str(e)) from e

        _validate_schedule_against_clock(activations, outbox, clock)
        self.activations = activations
        self.activation_outbox = outbox

    # ── Agency 存档 ─────────────────────────────────────────────────────
    def agency_archive(self) -> Dict:
        """Agency 审计状态的持久化形状：日志，以及它对应的那一刻时钟。

        跟调度存档同一条规矩 —— 这是**唯一**一处定义这个形状的地方。
        """
        return {
            "session_id": self.session_id,
            "clock": (
                self.world_state.clock.isoformat()
                if self.world_state is not None
                else None
            ),
            "log": self.agency.to_dict(),
        }

    def restore_agency_archive(self, payload) -> None:
        """按存档就地恢复 Agency 日志。

        跨部分的一致性在这里判，因为只有会话同时看得见日志、投递箱和事件
        历史。四类不自洽一律拒绝：会话对不上、时钟对不上、记录引用了这个
        会话里不存在的到期资格（或那条到期根本没被确认过）、已行动的记录
        指向一条世界历史里没有的事件。

        少了任何一条都能拼出一份"每一部分单独看都合法、合起来自相矛盾"的
        存档：审计说某个角色在某一刻做了某件事，而世界历史里没有这件事。
        """
        self._require_building("恢复 Agency 存档")
        if not isinstance(payload, Mapping):
            raise SessionStateError("Agency 存档必须是字典")
        if payload.get("session_id") != self.session_id:
            raise SessionStateError(
                f"Agency 存档属于会话 '{payload.get('session_id')}'，不能恢复进会话 "
                f"'{self.session_id}'"
            )

        clock = _parse_clock(payload.get("clock"), "Agency 存档的 clock")
        world_clock = self.world_state.clock if self.world_state is not None else None
        if clock != world_clock:
            raise SessionStateError(
                f"Agency 存档的时钟 {clock} 与世界时钟 {world_clock} 不一致"
            )

        raw_log = payload.get("log")
        if not isinstance(raw_log, Mapping):
            # 少了就当空的，等于一份丢了内容的存档能安静地恢复成"什么都没评估过"。
            raise SessionStateError("Agency 存档缺少 log")
        try:
            log = AgencyLog.from_dict(dict(raw_log))
        except AgencyError as e:
            raise SessionStateError(str(e)) from e

        _validate_agency_against_session(self, log, clock)
        self.agency = log

    # ── 记忆存档 ────────────────────────────────────────────────────────
    def memory_archive(self) -> Dict:
        """角色记忆的持久化形状：存储、格式版本，以及它对应的那一刻时钟。

        跟调度/Agency 存档同一条规矩 —— 这是**唯一**一处定义这个形状的地方。
        version 是必需的：恢复时会拿当前的推导规则去核对记忆内容，所以推导
        规则本身就属于存档格式，换了规则就必须换版本号（迁移说明见
        docs/ARCHITECTURE.md）。
        """
        return {
            "session_id": self.session_id,
            "version": MEMORY_ARCHIVE_VERSION,
            "clock": (
                self.world_state.clock.isoformat()
                if self.world_state is not None
                else None
            ),
            "store": self.memories.to_dict(),
        }

    def restore_memory_archive(self, payload) -> None:
        """按存档就地恢复记忆存储。

        跨部分的一致性在这里判，因为只有会话同时看得见记忆、观察和事件历史。
        六类不自洽一律拒绝：会话对不上、版本不认识、时钟对不上、记忆晚于时钟、
        记忆指向一条本会话不存在的观察（或那条观察属于别人）、记忆内容与它
        自称的源观察对不上。

        少了任何一条都能拼出一份"每一部分单独看都合法、合起来自相矛盾"的存档：
        角色记得一件它从没感知过的事。
        """
        self._require_building("恢复记忆存档")
        if not isinstance(payload, Mapping):
            raise SessionStateError("记忆存档必须是字典")
        if payload.get("session_id") != self.session_id:
            raise SessionStateError(
                f"记忆存档属于会话 '{payload.get('session_id')}'，不能恢复进会话 "
                f"'{self.session_id}'"
            )
        version = payload.get("version")
        if version not in READABLE_MEMORY_ARCHIVE_VERSIONS:
            # 不认识的版本宁可响亮失败：旧版本的记忆内容可能是按另一套规则
            # 推导出来的，静默放行等于把校验关掉。
            raise SessionStateError(
                f"记忆存档版本 {version!r} 不受支持，本运行时只认 "
                f"{sorted(READABLE_MEMORY_ARCHIVE_VERSIONS)}"
            )

        clock = _parse_clock(payload.get("clock"), "记忆存档的 clock")
        world_clock = self.world_state.clock if self.world_state is not None else None
        if clock != world_clock:
            raise SessionStateError(
                f"记忆存档的时钟 {clock} 与世界时钟 {world_clock} 不一致"
            )

        raw_store = payload.get("store")
        if not isinstance(raw_store, Mapping):
            # 少了就当空的，等于一份丢了内容的存档能安静地恢复成"什么都没记住"。
            raise SessionStateError("记忆存档缺少 store")
        try:
            store = MemoryStore.from_dict(
                dict(raw_store), require_dimensions=(version >= 3)
            )
        except MemoryError as e:
            raise SessionStateError(str(e)) from e

        _validate_memories_against_session(self, store, clock)
        self.memories = store

    @classmethod
    def from_dict(cls, payload: Dict) -> "SessionState":
        """从 to_dict() 的形状恢复一份权威会话状态。

        这是会话存档的生产路径：世界、事件历史、观察、曝光判定、排期队列、
        到期投递箱和 Agency 审计一起存、一起恢复、一起校验。刻意不允许缺件
        恢复 —— 少了 scheduler 或 agency 段就直接失败，而不是"世界时钟还在、
        队列却没了"地安静恢复成一份残缺的世界。

        跨部分的一致性也在这里判：事件/观察/判定不能发生在世界时钟之后，
        排期必须严格在时钟之后，到期记录必须不晚于时钟。把不同时刻的世界、
        事件和调度状态拼在一起，会得到一份每一部分单独看都合法、合起来却
        自相矛盾的存档。
        """
        if not isinstance(payload, Mapping):
            raise SessionStateError("会话存档必须是字典")
        for required in (
            "session_id",
            "scene",
            "characters",
            "scheduler",
            "agency",
            "memory",
            "arrangements",
            "catch_up_target",
            "catch_up_operations",
        ):
            if required not in payload:
                if required == "memory":
                    # P10 之前的存档没有这一段。兼容策略是**明确拒绝**，不是
                    # 静默当成"什么都没记住"：后者会让一份真的丢了记忆的存档
                    # 安静地恢复成一个失忆的角色，而这跟"这个角色本来就没记过
                    # 任何东西"看起来一模一样。跟 scheduler / agency 两段同一
                    # 条规矩。升级方式是显式补一段空的（见下面的形状），这件事
                    # 必须由人做一次决定，而不是由恢复路径替他决定。
                    raise SessionStateError(
                        "会话存档缺少 memory 段（P10 之前的存档会这样）。"
                        '升级方式：补上 {"session_id": <本会话>, "version": '
                        f'{MEMORY_ARCHIVE_VERSION}, "clock": <世界时钟>, '
                        '"store": {"records": []}}'
                    )
                raise SessionStateError(f"会话存档缺少必填字段: {required}")

        characters = payload["characters"]
        if not isinstance(characters, (list, tuple)) or not characters:
            raise SessionStateError("characters 必须是非空数组")
        characters = list(characters)
        if not all(isinstance(cid, str) and cid for cid in characters):
            raise SessionStateError("characters 必须由非空角色 ID 组成")
        if len(set(characters)) != len(characters):
            raise SessionStateError("characters 不能包含重复角色")

        state = cls(
            session_id=payload["session_id"],
            scene=payload["scene"],
            characters=characters,
        )

        world_payload = payload.get("world_state") or {}
        if world_payload:
            state.attach_world_state(WorldState.from_dict(dict(world_payload)))
        clock = state.world_state.clock if state.world_state is not None else None

        entries = payload.get("turns", [])
        if not isinstance(entries, list):
            raise SessionStateError("turns 必须是数组")
        for expected, entry in enumerate(entries, start=1):
            turn = Turn.from_dict(entry)
            if turn.turn_number != expected:
                raise SessionStateError(
                    f"轮次编号不连续：第 {expected} 条是 {turn.turn_number}"
                )
            if turn.character not in characters:
                raise SessionStateError(
                    f"轮次引用了不属于本会话的角色: {turn.character}"
                )
            state.turns.append(turn)

        index = payload.get("current_character_index", 0)
        if isinstance(index, bool) or not isinstance(index, int):
            raise SessionStateError("current_character_index 必须是整数")
        if not 0 <= index < len(characters):
            raise SessionStateError(f"current_character_index 越界: {index}")
        state.current_character_index = index

        histories = payload.get("histories", {})
        corrections = payload.get("pending_corrections", {})
        if not isinstance(histories, Mapping) or not isinstance(corrections, Mapping):
            raise SessionStateError("histories 和 pending_corrections 必须是字典")
        if histories and set(histories) != set(characters):
            raise SessionStateError("histories 的角色集合与会话角色不一致")
        if corrections and set(corrections) != set(characters):
            raise SessionStateError("pending_corrections 的角色集合与会话角色不一致")
        if bool(histories) != bool(corrections):
            raise SessionStateError("histories 与 pending_corrections 必须同时存在")
        state.histories = {cid: list(deepcopy(items)) for cid, items in histories.items()}
        state.pending_corrections = dict(corrections)

        state.events = EventStore.from_dict(dict(payload.get("events", {})))
        state.observations = ObservationLog.from_dict(
            dict(payload.get("observations", {}))
        )
        state.exposures = ExposureLog.from_dict(dict(payload.get("exposures", {})))
        _validate_observation_order(state)
        _validate_history_against_clock(state, clock)

        state.arrangements = ArrangementBook(payload["arrangements"])
        state.catch_up_target = sim(payload["catch_up_target"]) if payload["catch_up_target"] is not None else None
        if not isinstance(payload["catch_up_operations"], list):
            raise SessionStateError("补跑操作必须是列表")
        state.catch_up_operations = tuple(deepcopy(payload["catch_up_operations"]))
        state.restore_scheduler_archive(payload["scheduler"])
        # Agency 审计放在后面恢复：它的校验要同时看得见投递箱和事件历史。
        state.restore_agency_archive(payload["agency"])
        # 记忆放在最后：它的校验要看得见观察日志和事件历史。
        state.restore_memory_archive(payload["memory"])
        # 认知时间线要看得见 Agency 日志与投递箱：每条记录的判定都要能从存档本身
        # 重新推出来。
        cognition = payload.get("cognition")
        if cognition is not None:
            try:
                state.cognition = CognitionTimeline.from_dict(cognition)
            except CognitionTimelineError as e:
                raise SessionStateError(f"认知时间线不合法：{e}") from e
        _validate_cognition(state)
        anchor = payload.get("anchor")
        if anchor is not None:
            try:
                state.anchor = ClockAnchor.from_dict(anchor)
            except ClockAnchorError as e:
                raise SessionStateError(f"时钟锚点不合法：{e}") from e
            if state.cognition is None:
                raise SessionStateError("有时钟锚点的存档必须带认知时间线")
        content = payload.get("content")
        if content is not None:
            try:
                state.content = ContentLedger.from_dict(content)
                state.content.check_genesis(
                    genesis_from_origin(
                        state.world_state.metadata.get("origin")
                        if state.world_state is not None
                        else None
                    )
                )
            except ContentLedgerError as e:
                raise SessionStateError(f"内容账本不合法：{e}") from e
        time_events = payload.get("time_events")
        if state.world_state is not None:
            # 有世界就必须有时间事件链的起点；缺了它，删光时间事件就无从发现。
            if time_events is None:
                raise SessionStateError("有世界状态的会话缺少 time_events（时间事件链的起点）")
            try:
                state.time_events = TimeEventPolicy.from_dict(time_events)
            except TimeEventPolicyError as e:
                raise SessionStateError(f"时间事件策略不合法：{e}") from e
        elif time_events is not None:
            raise SessionStateError("没有世界状态的会话不该有 time_events")
        _validate_time_gaps(state)
        dispositions = payload.get("rhythm_dispositions", [])
        if not isinstance(dispositions, list) or not all(
            isinstance(key, str) and key for key in dispositions
        ):
            raise SessionStateError("rhythm_dispositions 必须是非空字符串数组")
        state.rhythm_dispositions = frozenset(dispositions)

        raw_consumed = payload.get("consumed_browse_obs_index", {})
        if not isinstance(raw_consumed, Mapping):
            raise SessionStateError("consumed_browse_obs_index 必须是字典")
        consumed_map: Dict[str, int] = {}
        for cid, idx in raw_consumed.items():
            if not isinstance(cid, str) or not cid:
                raise SessionStateError("consumed_browse_obs_index 的键必须是非空字符串")
            if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
                raise SessionStateError(f"consumed_browse_obs_index[{cid!r}] 必须是非负整数")
            consumed_map[cid] = idx
        state.consumed_browse_obs_index = consumed_map

        raw_claimed = payload.get("claimed_browse_wake", {})
        if not isinstance(raw_claimed, Mapping):
            raise SessionStateError("claimed_browse_wake 必须是字典")
        claimed_map: Dict[str, Tuple[int, str]] = {}
        for cid, entry in raw_claimed.items():
            if not isinstance(cid, str) or not cid:
                raise SessionStateError("claimed_browse_wake 的键必须是非空字符串")
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                raise SessionStateError(f"claimed_browse_wake[{cid!r}] 必须是 [obs_index, due_id]")
            idx, due_id = entry
            if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
                raise SessionStateError(f"claimed_browse_wake[{cid!r}][0] 必须是非负整数")
            if not isinstance(due_id, str) or not due_id:
                raise SessionStateError(f"claimed_browse_wake[{cid!r}][1] 必须是非空字符串")
            claimed_map[cid] = (idx, due_id)
        state.claimed_browse_wake = claimed_map
        _validate_browse_wake(state)

        created_at = payload.get("created_at")
        if created_at is not None:
            state.created_at = created_at
        state.status = payload.get("status", "created")
        state.last_error = payload.get("last_error")
        state.metadata = deepcopy(dict(payload.get("metadata", {})))
        verify_arrangements(state)
        return state

    def to_dict(self, *, events_from: int = 0) -> Dict:
        """`events_from` 见 EventStore.to_dict：只给分卷存档的 checkpoint 用。"""
        return {
            "session_id": self.session_id,
            "scene": self.scene,
            "characters": list(self.characters),
            "turns": [turn.to_dict() for turn in self.turns],
            "current_character_index": self.current_character_index,
            "current_character": self.current_character,
            # 全部深拷贝：序列化结果不能是内部可变状态的引用，否则调用方改一下
            # 返回的字典就等于改了权威状态。
            "histories": deepcopy(self.histories),
            "pending_corrections": dict(self.pending_corrections),
            "stats": self.final_stats(),
            "world_state": self.world_state.to_dict() if self.world_state else {},
            "events": self.events.to_dict(events_from),
            "observations": self.observations.to_dict(),
            "exposures": self.exposures.to_dict(),
            "arrangements": self.arrangements.to_dict(),
            "catch_up_target": self.catch_up_target.isoformat() if self.catch_up_target else None,
            "catch_up_operations": deepcopy(list(self.catch_up_operations)),
            "scheduler": self.scheduler_archive(),
            "agency": self.agency_archive(),
            "memory": self.memory_archive(),
            "cognition": self.cognition.to_dict() if self.cognition else None,
            "rhythm_dispositions": sorted(self.rhythm_dispositions),
            "anchor": self.anchor.to_dict() if self.anchor else None,
            "content": self.content.to_dict() if self.content else None,
            "time_events": self.time_events.to_dict() if self.time_events else None,
            "consumed_browse_obs_index": dict(self.consumed_browse_obs_index),
            "claimed_browse_wake": {
                cid: [idx, due_id]
                for cid, (idx, due_id) in sorted(self.claimed_browse_wake.items())
            },
            "created_at": self.created_at,
            "status": self.status,
            "last_error": self.last_error,
            "metadata": deepcopy(self.metadata),
        }


# ── 存档校验辅助 ────────────────────────────────────────────────────────
def _validate_browse_wake(state: "SessionState") -> None:
    """校验 Picshare 浏览唤醒的游标与单槽租约不越界、角色一致且租约指向待处理到期。"""
    all_obs = state.observations.observations()
    obs_len = len(all_obs)
    for cid, idx in state.consumed_browse_obs_index.items():
        if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0 or idx >= obs_len:
            raise SessionStateError(
                f"consumed_browse_obs_index[{cid!r}]={idx!r} 超出观察日志范围 [0, {obs_len})"
            )
        obs = all_obs[idx]
        if obs.observer_id != cid or obs.perceived.get("type") != EventType.PICSHARE_BROWSED.value:
            raise SessionStateError(
                f"consumed_browse_obs_index[{cid!r}]={idx!r} 未指向该角色的 picshare.browsed 观察"
            )
    for cid, (idx, due_id) in state.claimed_browse_wake.items():
        if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0 or idx >= obs_len:
            raise SessionStateError(
                f"claimed_browse_wake[{cid!r}] 下标 {idx!r} 超出观察日志范围 [0, {obs_len})"
            )
        obs = all_obs[idx]
        if obs.observer_id != cid or obs.perceived.get("type") != EventType.PICSHARE_BROWSED.value:
            raise SessionStateError(
                f"claimed_browse_wake[{cid!r}] 下标 {idx!r} 未指向该角色的 picshare.browsed 观察"
            )
        if idx <= state.consumed_browse_obs_index.get(cid, -1):
            raise SessionStateError(
                f"claimed_browse_wake[{cid!r}] 下标 {idx!r} 已在 consumed_browse_obs_index 之内"
            )
        if not state.activation_outbox.has(due_id):
            raise SessionStateError(
                f"claimed_browse_wake[{cid!r}] 指向了投递箱中不存在的到期记录 {due_id!r}"
            )
        due = state.activation_outbox.get(due_id)
        if due.character_id != cid:
            raise SessionStateError(
                f"claimed_browse_wake[{cid!r}] 指向了属于 '{due.character_id}' 的到期记录 {due_id!r}"
            )
        if state.agency.has(due_id):
            raise SessionStateError(
                f"claimed_browse_wake[{cid!r}] 指向了已终局的到期记录 {due_id!r}"
            )


def _validate_time_gaps(state: "SessionState") -> None:
    """时间事件之间的每一段空档，都必须整个落在 skip 生效的范围里。

    这是"没记"与"丢了"的分界（WORLD-1 存档增长设计 §3.3）：record 生效时每个
    时钟步都写一条时间事件，所以那里出现空档只能是存档缺了事件。
    """
    world = state.world_state
    if world is None:
        return
    policy = state.time_events
    if policy.records and policy.records[-1].from_sim > world.clock:
        raise SessionStateError("时间事件策略的拨动时刻晚于世界时钟")
    # 起点跟着存档走，所以能拿到别的独立记录就交叉核对：正式世界的开局时刻、
    # 认知时间线开张的那一刻，都是绑定世界时的时钟。
    origin = world.metadata.get("origin") if isinstance(world.metadata, dict) else None
    if isinstance(origin, dict) and origin.get("start") is not None:
        try:
            start = datetime.fromisoformat(origin["start"])
        except (TypeError, ValueError):
            raise SessionStateError("开局来源的 start 不是 ISO 时间") from None
        if start != policy.epoch:
            raise SessionStateError("时间事件链的起点与正式世界的开局时刻不一致")
    timeline = state.cognition
    if timeline is not None:
        first = timeline.intervals[0]
        if first.opened_by is TransitionKind.OPENED and first.opened_at_sim != policy.epoch:
            raise SessionStateError("时间事件链的起点与认知时间线开张的时刻不一致")
    steps = (
        (event.occurred_at, int(event.payload["minutes"]))
        for event in state.events.by_type(EventType.WORLD_TIME_ADVANCED)
    )
    try:
        gaps = time_gaps(steps, world.clock, policy.epoch)
    except TimeEventPolicyError as e:
        raise SessionStateError(str(e)) from e
    # 到期只会在一次**记下来**的推进里触发，而那条时间事件带着它：每条到期记录
    # 的触发时刻都必须有一条时间事件正好推到那里、并列出它。于是在 skip 生效的
    # 范围里删掉一条不安静的时间事件，也不会被当成"没记"（第三方反向测试 B）。
    reached = {}
    for event in state.events.by_type(EventType.WORLD_TIME_ADVANCED):
        moment = event.occurred_at + timedelta(minutes=int(event.payload["minutes"]))
        reached.setdefault(moment, set()).update(
            event.provenance.get("due_activations", ()) if event.provenance else ()
        )
    for due in state.activation_outbox.records():
        if due.fired_at > policy.epoch and due.activation_id not in reached.get(due.fired_at, ()):
            raise SessionStateError(
                f"到期记录 '{due.due_id}' 在 {due.fired_at.isoformat()} 触发，却没有时间事件"
                "推到那一刻 —— 存档缺了事件"
            )
    for start, end in gaps:
        if not policy.covers(start, end):
            raise SessionStateError(
                f"世界历史在 {start.isoformat()} 到 {end.isoformat()} 之间没有时间事件，"
                "而这段时间里安静的分钟是要记录的 —— 存档缺了事件"
            )


def _validate_cognition(state: "SessionState") -> None:
    """每条 Agency 记录的认知判定，都必须能从这份存档本身重新推出来。

    时间线开始之前的记录不受约束（那时世界还不区分认知可用）；之后的每一条：
    按日志位置找到区间（最右边界），用与运行时同一个函数算出不可用原因；
    非空 ⇔ 记录是 REJECTED_UNAVAILABLE 且原因、区间序号一致。
    """
    timeline = state.cognition
    records = state.agency.records()
    if timeline is None:
        for record in records:
            if record.outcome is AgencyOutcome.REJECTED_UNAVAILABLE:
                raise SessionStateError(
                    f"Agency 记录 '{record.due_id}' 声称认知不可用，但这个会话没有认知时间线"
                )
        return
    if timeline.current.from_log > len(records):
        raise SessionStateError("认知时间线的区间起点超过了 Agency 日志长度")
    outbox = state.activation_outbox
    for position, record in enumerate(records):
        interval = timeline.locate(position)
        if interval is None:
            if record.outcome is AgencyOutcome.REJECTED_UNAVAILABLE:
                raise SessionStateError(
                    f"Agency 记录 '{record.due_id}' 早于认知时间线，却声称认知不可用"
                )
            continue
        due = outbox.get(record.due_id)
        causes = unavailable_causes(interval, due.fired_at)
        unavailable = record.outcome is AgencyOutcome.REJECTED_UNAVAILABLE
        if record.outcome is AgencyOutcome.LAPSED:
            if record.detail.get("cognition_interval") != interval.index:
                raise SessionStateError("LAPSED 认知区间不匹配")
            continue
        if bool(causes) != unavailable:
            raise SessionStateError(
                f"Agency 记录 '{record.due_id}'（位置 {position}）与认知时间线区间 "
                f"{interval.index} 的判定不一致"
            )
        if unavailable and (
            list(record.detail["causes"]) != sorted(cause.value for cause in causes)
            or record.detail["interval"] != interval.index
        ):
            raise SessionStateError(
                f"Agency 记录 '{record.due_id}' 的不可用原因或区间序号与时间线不一致"
            )
        if not unavailable and record.detail.get("cognition_interval") != interval.index:
            raise SessionStateError(
                f"Agency 记录 '{record.due_id}' 没有写明它所在的认知区间 {interval.index}"
            )
        if interval.run_allowance is not None and consumes_allowance(record):
            used = sum(
                1
                for earlier in records[interval.allowance_since_log : position + 1]
                if consumes_allowance(earlier)
            )
            if used > interval.run_allowance:
                raise SessionStateError(
                    f"Agency 记录 '{record.due_id}' 超出了单次额度 {interval.run_allowance}"
                )
            if (
                used == interval.run_allowance
                and CognitionCause.RUN_BUDGET_EXHAUSTED not in interval.causes
                and not _opens_exhaustion(timeline, interval, position + 1)
            ):
                raise SessionStateError(
                    f"Agency 记录 '{record.due_id}' 用完了单次额度，紧随其后却没有"
                    f"额度耗尽的区间"
                )
    # 同一世界日再 Start（TODO 43）：写明了每日上限的 Start，装的必须正是 N 减去
    # 那一刻之前这一天已用掉的。少记已用就等于白送额度，所以按日志重算、对不上就拒。
    # 没写每日上限的旧 Start（字段出现之前的存档）按旧规则，不追溯。
    seen_day_allowance = False
    for interval in timeline.intervals[1:]:
        if interval.opened_by is not TransitionKind.STARTED:
            continue
        if interval.day_allowance is None:
            # 新规则出现之后再出现没写每日上限的有限 Start（续额或不续额的形状都算），
            # 只可能是删了字段想要回整份额度（ena 复审 P3：收窄，不是根治——整段改回
            # 旧形状仍挡不住）。
            if seen_day_allowance and interval.run_allowance is not None:
                raise SessionStateError(
                    f"认知区间 {interval.index} 的有限 Start 没写每日上限，"
                    f"但之前的 Start 已经写过"
                )
            continue
        seen_day_allowance = True
        # 这次 Start 付账的世界日不能早于它之前已经提交的时钟证据：之前的续额边界、
        # 之前写明每日上限的 Start 所付的那一天、之前每条记录所在的那一天。往前挪
        # 就能把同一个边界再续一次（ena 复审 P2）。运行时按时钟定日，天然满足。
        floor = _committed_day_floor(
            timeline.intervals[: interval.index],
            records[: interval.from_log],
            outbox,
            interval.renewal,
        )
        if floor is not None and interval.allowance_from_sim < floor:
            raise SessionStateError(
                f"认知区间 {interval.index} 的 Start 把额度记在 "
                f"{interval.allowance_from_sim.isoformat()} 那一天，早于此前已提交的 "
                f"{floor.isoformat()}"
            )
        used = allowance_used_on_day(
            timeline.intervals[: interval.index],
            records[: interval.from_log],
            lambda record: outbox.get(record.due_id).fired_at,
            renewal=interval.renewal,
            end=next_boundary(interval.renewal, interval.allowance_from_sim),
        )
        if interval.run_allowance != interval.day_allowance - used:
            raise SessionStateError(
                f"认知区间 {interval.index} 的 Start 装了 {interval.run_allowance} 次额度，"
                f"但这一天之前已用 {used} 次、每日上限 {interval.day_allowance}"
            )
    _validate_renewals(
        timeline,
        records,
        outbox,
        state.world_state.clock if state.world_state is not None else None,
    )
    # 额度耗尽区间只能开在"用完最后一次额度的那条记录"之后，不能挪早也不能挪晚。
    for interval in timeline.intervals[1:]:
        if interval.opened_by is not TransitionKind.RUN_BUDGET_EXHAUSTED:
            continue
        previous = timeline.intervals[interval.index - 1]
        spent = [
            consumes_allowance(record)
            for record in records[previous.allowance_since_log : interval.from_log]
        ]
        if sum(spent) != previous.run_allowance or not spent or not spent[-1]:
            raise SessionStateError(
                f"认知区间 {interval.index} 声称额度耗尽，但 Agency 日志在那里并没有"
                f"恰好用完额度 {previous.run_allowance}"
            )


def _committed_day_floor(intervals, records, outbox, renewal) -> Optional[datetime]:
    """一次写明每日上限的 Start 之前，时钟至少已经走到了哪一天（那一天的起始边界）。

    证据只取"按时钟"的东西：续额边界（续额发生在离开边界时，之后就是新的一天）、
    之前写明每日上限的 Start 所付的那一天（它本身按时钟定日）、每条已处理记录的
    触发时刻。旧规则 Start 的 allowance_from_sim 是锚点分钟，可能领先时钟，不算。
    """
    floor = None

    def raise_to(moment):
        nonlocal floor
        if floor is None or moment > floor:
            floor = moment

    for interval in intervals:
        if interval.opened_by is TransitionKind.ALLOWANCE_RENEWED:
            raise_to(interval.opened_at_sim)
        elif interval.opened_by is TransitionKind.STARTED and interval.day_allowance is not None:
            raise_to(interval.allowance_from_sim)
    for record in records:
        due = outbox.get(record.due_id)
        if due is not None:
            raise_to(day_end(renewal, due.fired_at) - timedelta(days=1))
    return floor


# 按时钟盖 sim 的转换：它们的 opened_at_sim 就是转换那一刻的世界时钟。
_CLOCK_STAMPED = frozenset(
    {
        TransitionKind.STOPPED,
        TransitionKind.RUN_BUDGET_EXHAUSTED,
        TransitionKind.WORLD_ACTION_CAP,
        TransitionKind.FAULT_BEGAN,
        TransitionKind.WALL_CLOCK_BEHIND,
        TransitionKind.ALLOWANCE_RENEWED,
    }
)


def _validate_renewals(timeline, records, outbox, clock) -> None:
    """把续额钉到 Agency 日志和世界时钟上（COG-1 §6）。

    时间线重放已经保证续额链本身（前提、一天接一天、时刻在受信边界上）。这里
    再查四条，拒绝任何一次判定或计费所依赖的续额被删、多出、挪动：

      (a) 还会续额的区间里，记录的触发时刻不晚于下一个边界；
      (b) 额度起点来自续额 b 的区间里，记录的触发时刻晚于 b（沿用这个起点的
          后续区间也算，不只看续额区间本身）；
      (c) 还会续额的区间之后紧接的按时钟转换，不晚于下一个边界；
      (d) 续额不晚于世界时钟；当前区间若还会续额，下一个边界不早于时钟
          （时钟停在边界、还没离开时相等）。

    夹在两次按锚点转换之间、没有任何记录或按时钟转换依赖的续额被删掉，
    这里发现不了；它也不影响任何一次判定或计费（设计 §6 的明确边界）。
    """
    intervals = timeline.intervals
    renewed_from: Optional[datetime] = None
    for position, interval in enumerate(intervals):
        if interval.opened_by is TransitionKind.ALLOWANCE_RENEWED:
            renewed_from = interval.allowance_from_sim
            if clock is None or interval.opened_at_sim > clock:
                raise SessionStateError(
                    f"认知区间 {interval.index} 的续额晚于世界时钟"
                )
        elif (
            interval.opened_by is TransitionKind.STARTED
            and interval.day_allowance is not None
        ):
            # 写明每日上限的 Start 付的是 allowance_from_sim 起的那一天：记录不能早于
            # 那一天（否则就是把旧日的到期挪进一份新的额度里）。TODO 43。
            renewed_from = interval.allowance_from_sim
        elif (
            interval.opened_by is TransitionKind.STARTED
            or interval.allowance_from_sim is None
        ):
            renewed_from = None
        boundary = interval.renews_at
        following = intervals[position + 1] if position + 1 < len(intervals) else None
        end = following.from_log if following is not None else len(records)
        for record in records[interval.from_log : end]:
            fired_at = outbox.get(record.due_id).fired_at
            if boundary is not None and fired_at > boundary:
                raise SessionStateError(
                    f"Agency 记录 '{record.due_id}' 在 {fired_at.isoformat()} 触发，越过了"
                    f"认知区间 {interval.index} 的续额边界 {boundary.isoformat()}"
                )
            if renewed_from is not None and fired_at <= renewed_from:
                raise SessionStateError(
                    f"Agency 记录 '{record.due_id}' 在 {fired_at.isoformat()} 触发，属于"
                    f"{renewed_from.isoformat()} 续额之前的那一天，却记在续额之后"
                )
        if (
            boundary is not None
            and following is not None
            and following.opened_by in _CLOCK_STAMPED
            and following.opened_at_sim > boundary
        ):
            raise SessionStateError(
                f"认知区间 {following.index} 在 {following.opened_at_sim.isoformat()} 按时钟"
                f"转换，越过了续额边界 {boundary.isoformat()}"
            )
    boundary = timeline.current.renews_at
    if boundary is not None and clock is not None and boundary < clock:
        raise SessionStateError(
            f"世界时钟已越过续额边界 {boundary.isoformat()}，时间线上却没有那次续额"
        )


def _opens_exhaustion(timeline, interval, log_position: int) -> bool:
    """interval 之后紧接着的是不是一个从 log_position 开始的额度耗尽区间。"""
    following = timeline.intervals[interval.index + 1 : interval.index + 2]
    return bool(following) and (
        following[0].opened_by is TransitionKind.RUN_BUDGET_EXHAUSTED
        and following[0].from_log == log_position
    )


def _parse_clock(value, label: str) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        clock = value
    elif isinstance(value, str):
        try:
            clock = datetime.fromisoformat(value)
        except ValueError:
            raise SessionStateError(f"无法解析的{label}: {value!r}") from None
    else:
        raise SessionStateError(f"{label}必须是 ISO 时间字符串")
    if clock.tzinfo is not None:
        raise SessionStateError(f"{label}必须是 timezone-naive 的模拟时间")
    return clock


def _validate_schedule_against_clock(activations, outbox, clock) -> None:
    """排期与到期记录必须跟这一刻的时钟自洽。"""
    if clock is None:
        # 没有世界就没有模拟时间，也就不可能有排过的期或触发过的到期。
        if len(activations) or len(outbox):
            raise SessionStateError("没有世界状态的会话不能持有排期或到期记录")
        return
    for activation in activations.pending():
        if not activation.is_recurring and any(record.activation_id == activation.activation_id and record.next_due_at is None for record in outbox.records()):
            raise SessionStateError("已触发的一次性 activation 不能再次排队")
        if activation.due_at <= clock:
            raise SessionStateError(
                f"排期 '{activation.activation_id}' 的到期时间 "
                f"{activation.due_at.isoformat()} 不晚于世界时钟 "
                f"{clock.isoformat()}"
            )
    for record in outbox.records():
        if record.fired_at > clock:
            raise SessionStateError(
                f"到期记录 '{record.due_id}' 的触发时间 "
                f"{record.fired_at.isoformat()} 晚于世界时钟 {clock.isoformat()}"
            )


def _validate_history_against_clock(state: "SessionState", clock) -> None:
    """世界历史、观察和曝光判定都不能发生在世界时钟之后。"""
    if clock is None:
        if len(state.events) or len(state.observations) or len(state.exposures):
            raise SessionStateError("没有世界状态的会话不能持有事件、观察或曝光判定")
        return
    latest = state.events.latest()
    if latest is not None and latest.occurred_at > clock:
        raise SessionStateError(
            f"事件 '{latest.event_id}' 发生在世界时钟 {clock.isoformat()} 之后"
        )
    for observation in state.observations.observations():
        if observation.observed_at > clock:
            raise SessionStateError(
                f"观察 '{observation.source_event_id}' 晚于世界时钟 "
                f"{clock.isoformat()}"
            )
    for decision in state.exposures.decisions():
        if decision.evaluated_at > clock:
            raise SessionStateError(
                f"曝光判定 '{decision.event_id}' 晚于世界时钟 {clock.isoformat()}"
            )
    _validate_activity_history(state)


def _validate_activity_history(state: "SessionState") -> None:
    """有活动变更历史时，当前活动必须等于最后一条已提交变更。"""
    latest = {}
    for event in state.events.events():
        if event.type is not EventType.CHARACTER_ACTIVITY_CHANGED:
            continue
        try:
            kind = ActivityKind(event.payload["activity"])
        except (KeyError, ValueError):
            raise SessionStateError(
                f"活动事件 '{event.event_id}' 引用了未知活动"
            ) from None
        latest[event.actor_id] = (kind, event.occurred_at, event.event_id)
    for character_id, (kind, occurred_at, event_id) in latest.items():
        current = state.world_state.activity_of(character_id)
        if current.kind is not kind:
            raise SessionStateError(
                f"角色 '{character_id}' 的当前活动与最后一条活动事件 "
                f"'{event_id}' 不一致"
            )
        if kind is ActivityKind.UNSPECIFIED:
            # "回到未指定"在世界状态里不留记录（没有条目就是未指定），于是
            # activity_of() 交回来的 since 是**此刻**这个合成值，不是一个存下来
            # 的事实。拿它跟事件时间比，会让一个完全正常的世界在时钟往前走一分钟
            # 之后就再也恢复不了 —— 比的是一个不存在的字段。
            continue
        if current.since != occurred_at:
            raise SessionStateError(
                f"角色 '{character_id}' 的当前活动与最后一条活动事件 "
                f"'{event_id}' 不一致"
            )


def _validate_agency_against_session(state: "SessionState", log, clock) -> None:
    """Agency 记录必须跟这个会话的时钟、投递箱和世界历史自洽。"""
    if clock is None:
        # 没有世界就没有模拟时间，也就不可能评估过任何到期资格。
        if len(log):
            raise SessionStateError("没有世界状态的会话不能持有 Agency 记录")
        return
    outbox = state.activation_outbox
    # 反过来也必须成立：确认过的到期资格一定有一条 Agency 记录说明它的结局
    # （ack ⇔ record，设计 §13.5）。否则存档可以声称"这条处理过了"却说不出
    # 结果是什么——恢复后它既不待处理、也不会重试，静默丢失。
    for due_id in outbox.acknowledged_ids():
        if not log.has(due_id):
            raise SessionStateError(
                f"到期资格 '{due_id}' 已被确认，却没有任何 Agency 记录说明它的结局"
            )
    observed = state.observations.observations()
    for record in log.records():
        if record.decided_at > clock:
            raise SessionStateError(
                f"Agency 记录 '{record.due_id}' 的决定时间 "
                f"{record.decided_at.isoformat()} 晚于世界时钟 {clock.isoformat()}"
            )
        if not outbox.has(record.due_id):
            raise SessionStateError(
                f"Agency 记录引用了投递箱里不存在的到期资格: {record.due_id}"
            )
        if not outbox.is_acknowledged(record.due_id):
            # 有记录就说明交接完成过，而交接的最后一步就是确认。
            raise SessionStateError(
                f"到期资格 '{record.due_id}' 有 Agency 记录却没有被确认"
            )
        due = outbox.get(record.due_id)
        _require_observation_cursor(observed, record)
        if record.decided_at < due.fired_at:
            # 在这条资格到期之前就"决定"过它 —— 那不是一个更早的决定，
            # 那是两段来自不同时刻的状态被拼在了一起。
            raise SessionStateError(
                f"Agency 记录 '{record.due_id}' 的决定时间 "
                f"{record.decided_at.isoformat()} 早于它的触发时间 "
                f"{due.fired_at.isoformat()}"
            )
        if due.character_id is not None and due.character_id != record.character_id:
            raise SessionStateError(
                f"Agency 记录 '{record.due_id}' 记的是角色 "
                f"'{record.character_id}'，而这条到期资格属于 "
                f"'{due.character_id}'"
            )
        if record.event_id is None:
            continue
        if not state.events.has(record.event_id):
            raise SessionStateError(
                f"Agency 记录 '{record.due_id}' 指向了世界历史里不存在的事件: "
                f"{record.event_id}"
            )
        # 光对上 ID 是不够的：event_id 从 proposal_id 推导，把它保持正确、
        # 却改掉事件的 actor、类型、scope、落点、payload 或 provenance，就能
        # 拼出一份"审计说做了 A、世界历史说发生了 B"而两边 ID 又对得上的存档。
        # 所以这里核对的是**事件的实际内容**，走的是当初构造它的那段声明
        # （pns/models/action.py），不是另写一套更松的规则，也不重放状态效果。
        # 需要台词的动作还多一层：那条事件是靠一份 Router 判分凭据才被接受的，
        # 凭据的唯一存档副本就在这条记录的 detail 里。按它重建 provenance，
        # 两边对不上说明有人动过其中一边 —— 比如把分数改软、或者干脆删掉凭据
        # 却留着那句台词。
        audit = None
        raw_audit = record.detail.get("audit")
        if raw_audit is not None:
            try:
                audit = GenerationAudit.from_dict(raw_audit)
            except AuthoredTextError as e:
                raise SessionStateError(
                    f"Agency 记录 '{record.due_id}' 里的判分凭据不合法: {e}"
                ) from e
        try:
            verify_agency_event(
                state.events.get(record.event_id),
                state.session_id,
                due,
                record.proposal,
                occurred_at=record.decided_at,
                policy=record.policy,
                audit=audit,
            )
        except ActionEventMismatch as e:
            raise SessionStateError(str(e)) from e


def _require_observation_cursor(observed, record) -> None:
    """记录写下的观察游标必须指在这份存档的观察日志里（PLAN-1）。

    游标说的是"这次认知读到了观察日志的哪里"。超过日志长度、或者游标之前
    还有晚于这次决定的观察，都不是一次认知能读到的东西；放过它，前置门会把
    之后的新观察当成已经读过。旧记录没有游标，按 0 兼容。
    """
    if "observation_cursor" not in record.detail:
        return
    cursor = record.detail["observation_cursor"]
    if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
        raise SessionStateError(
            f"Agency 记录 '{record.due_id}' 的观察游标必须是非负整数，收到 {cursor!r}"
        )
    if cursor > len(observed):
        raise SessionStateError(
            f"Agency 记录 '{record.due_id}' 的观察游标 {cursor} 超过了观察日志长度 "
            f"{len(observed)}"
        )
    if cursor and observed[cursor - 1].observed_at > record.decided_at:
        raise SessionStateError(
            f"Agency 记录 '{record.due_id}' 的观察游标指到了晚于这次决定的观察"
        )


def _validate_memories_against_session(
    state: "SessionState", store: MemoryStore, clock
) -> None:
    """记忆必须跟这个会话的时钟、观察日志和世界历史自洽。"""
    if clock is None:
        # 没有世界就没有模拟时间，也就不可能感知过、记住过任何东西。
        if len(store):
            raise SessionStateError("没有世界状态的会话不能持有记忆")
        return
    for record in store.records():
        if record.encoded_at > clock:
            raise SessionStateError(
                f"记忆 '{record.memory_id}' 的编码时间 "
                f"{record.encoded_at.isoformat()} 晚于世界时钟 {clock.isoformat()}"
            )
        if not state.events.has(record.source_event_id):
            raise SessionStateError(
                f"记忆 '{record.memory_id}' 指向了世界历史里不存在的事件: "
                f"{record.source_event_id}"
            )
        observation = state.observations.find(
            record.owner_id, record.source_event_id
        )
        if observation is None:
            # 记住了一件自己从没感知过的事。这是这一层最严重的损坏。
            raise SessionStateError(
                f"记忆 '{record.memory_id}' 指向了本会话不存在的观察: "
                f"{record.source_observation_id}"
            )
        # 光对上 ID 是不够的：ID 由字段推导，把它保持正确、却改掉记忆内容
        # （谁说的、说了什么、事实取值），就能拼出一份"记忆说 A、观察说 B"
        # 而两边 ID 又对得上的存档。所以核对的是内容，走的是当初构造它的
        # 那段声明（pns/models/memory.py 的 memory_content）。
        # 资格是从观察推导出来的，所以只核对"记忆 ↔ 观察"还不够：把伪造往下
        # 挪一层 —— 改掉存档里那条观察的台词，让伪造的类别真的变得"有资格"，
        # 记忆与观察就又自洽了。来源链必须一路核到事件为止。
        #
        # 这里只核对资格规则真正读到的那几样（类型、行动者、台词、被点名的
        # 参与者），而且它们在曝光投影里是原样复制过去的，所以可以精确比对。
        _validate_observation_against_event(
            observation, state.events.get(record.source_event_id)
        )
        try:
            verify_memory_against_observation(record, observation)
        except MemoryMismatch as e:
            raise SessionStateError(str(e)) from e
        if record.corrects_memory_id is not None:
            if not store.has(record.corrects_memory_id):
                raise SessionStateError(
                    f"更正记忆 '{record.memory_id}' 指向的原记忆 "
                    f"'{record.corrects_memory_id}' 不存在于记忆存储中"
                )
            target = store.get(record.corrects_memory_id)
            if target.owner_id != record.owner_id:
                raise SessionStateError(
                    f"更正记忆 '{record.memory_id}' 不能跨角色指向 "
                    f"'{target.owner_id}' 的记忆"
                )
            if record.source_event_id == target.source_event_id:
                raise SessionStateError(
                    f"更正记忆 '{record.memory_id}' 不能用同一条源事件更正原记忆 '{target.memory_id}'"
                )
            if record.observed_at < target.observed_at:
                raise SessionStateError(
                    f"更正记忆 '{record.memory_id}' 的观察时间早于原记忆 '{target.memory_id}'"
                )
            if state.observations.position_of(
                record.owner_id, record.source_event_id
            ) <= state.observations.position_of(
                target.owner_id, target.source_event_id
            ):
                raise SessionStateError(
                    f"更正记忆 '{record.memory_id}' 的源观察顺序不晚于原记忆 '{target.memory_id}'"
                )


def _validate_observation_order(state: "SessionState") -> None:
    """观察日志的顺序必须就是世界历史的顺序。

    观察在提交事务里紧跟着它的事件追加，所以日志里来源事件的序号只会单调
    不减。记忆层拿日志位置判"哪条世界事实更新"（FIX-46）；一份重排过的日志
    会让角色把旧位置当成现在的位置，所以在这里拒绝，而不是让下游各自去猜。
    """
    previous = -1
    for observation in state.observations:
        if not state.events.has(observation.source_event_id):
            # 来源事件不在历史里的观察，这里照旧不管（恢复一向容忍它）。它碍不着
            # 事实排序：记忆恢复要求来源事件存在，指着它的记忆过不了那一关。
            continue
        sequence = state.events.sequence_of(observation.source_event_id)
        if sequence < previous:
            raise SessionStateError(
                f"观察 '{observation.observation_id}' 排在比它更晚的事件的观察之后："
                "观察日志的顺序与世界历史不一致"
            )
        previous = sequence


def _validate_observation_against_event(observation, event) -> None:
    """一条观察里"记忆据以判定资格"的那几个字段，必须与它投影的那条事件一致。

    这不是完整的观察校验（那属于曝光层），而是记忆这条来源链上必需的一段：
    没有它，把存档里那条观察的台词改成一句带承诺标记的话，就能让一条伪造的
    承诺重新变得"有资格"，而记忆与观察之间又完全自洽。
    """
    perceived = observation.perceived
    if event_type_for_perceived(perceived.get("type")) != event.type.value:
        raise SessionStateError(
            f"观察 '{observation.observation_id}' 记的类型 "
            f"{perceived.get('type')!r} 与事件的 '{event.type.value}' 不一致"
        )
    if perceived.get("type") == DEPARTED_PERCEIVED_TYPE:
        # 离场观察的锚点是出发地，必须就是事件里那个出发地；整条观察只许有
        # 这三个键 —— 否则改存档就能伪造"ta 从别处离开"或夹带目的地。
        if observation.reason is not ExposureReason.DEPARTED_FROM:
            raise SessionStateError(
                f"观察 '{observation.observation_id}' 是离场观察，理由码却是 "
                f"{observation.reason.value}"
            )
        if set(perceived) != {"type", "actor_id", "location_id"}:
            raise SessionStateError(
                f"观察 '{observation.observation_id}' 的离场内容多了或少了字段"
            )
        if perceived.get("location_id") != event.payload.get(MOVE_ORIGIN_KEY):
            raise SessionStateError(
                f"观察 '{observation.observation_id}' 记的离开地点与事件的出发地不一致"
            )
    if perceived.get("type", "").startswith("picshare."):
        # WORLD-3 §4.2：Picshare 观察绝不携带 actor_id，改为核对 payload 关键字段一致。
        if "actor_id" in perceived:
            raise SessionStateError(
                f"Picshare 观察 '{observation.observation_id}' 不得携带 actor_id"
            )
        if event.type is EventType.PICSHARE_BROWSED:
            if perceived.get("seen_posts") != event.payload.get("seen_posts"):
                raise SessionStateError(
                    f"观察 '{observation.observation_id}' 的 seen_posts 与事件不一致"
                )
            if perceived.get("own_updates") != event.payload.get("own_updates"):
                raise SessionStateError(
                    f"观察 '{observation.observation_id}' 的 own_updates 与事件不一致"
                )
        elif "text" in perceived and perceived.get("text") != event.payload.get("text"):
            raise SessionStateError(
                f"观察 '{observation.observation_id}' 记的台词与事件里的原文不一致"
            )
        return
    if perceived.get("actor_id") != event.actor_id:
        raise SessionStateError(
            f"观察 '{observation.observation_id}' 记的行动者 "
            f"{perceived.get('actor_id')!r} 与事件的 {event.actor_id!r} 不一致"
        )
    if "text" in perceived and perceived.get("text") != event.payload.get("text"):
        raise SessionStateError(
            f"观察 '{observation.observation_id}' 记的台词与事件里的原文不一致"
        )
    if "participants" in perceived and tuple(
        perceived.get("participants") or ()
    ) != event.participants:
        raise SessionStateError(
            f"观察 '{observation.observation_id}' 记的参与者名单与事件的不一致"
        )
