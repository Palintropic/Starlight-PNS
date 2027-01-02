# pns/runtime/autonomy/coordinator.py — 自主运行时的编排
#
#     调度到期 → 角色作用域的 Agency 提案 → （需要台词就）生成
#              → Router 判分与生成审计 → 校验后的事件提交
#              → 曝光 / 观察 → 主观记忆编码 → 到期资格的终局
#
# 这是 P4–P10 各层之间**唯一**的编排者，而且它刻意只做编排：调度、Agency、
# 事件提交、曝光、记忆仍然是各自独立的服务，各自守着自己的权威和事务边界。
# 协调器不拥有它们中任何一份状态 —— 它一条到期资格都存不下来，存的地方是
# SessionState。
#
# 五条硬约束：
#
#   1. **一个会话一个协调器。** 两个协调器会从同一个投递箱里各自取走到期
#      资格、各自跑生成与判分、各自往同一份世界历史里提交。绑定只允许一次。
#   2. **台词只有一条路。** 提案里的台词必须先拿到一份被接受、且绑定到这一句
#      的 GenerationAudit，才可能进世界历史。这道闸在
#      `pns/models/action.py` 的构造函数里，不是在这里 —— 协调器绕不过它，
#      别的调用方也绕不过。
#   3. **一次处理是一个事务。** Agency 提交（事件 + 曝光 + 观察 + 审计 +
#      交接确认）与记忆编码落在**同一个** atomic_commit() 里。中途任何一步
#      失败，世界回到处理之前的样子，到期记录仍然待处理，可以重来。
#   4. **生命周期状态只在一条线性化边界上变。** start()、stop() 和"这次写入
#      准不准"共用同一把闸门锁，所以不存在"检查通过了、翻转之前被人插进来"
#      的窗口：并发的 start/stop 不会得到一个既在跑、又已经被要求停止的运行时。
#      慢调用（生成、判分）**绝不持锁** —— 一个卡住的模型调用不该让停机也跟着
#      卡住。放手不消耗重试预算，停机不是失败。
#   4b. **停机有两种返回，而且必须分清楚。** 外部线程调用的 stop() 会在闸门上
#      等到在跑的那次提交**整个结束**（含 Agency 记录与交接确认）才返回，所以
#      它返回之后没有任何提交能落地。事务**内部**调用的 stop() 没法等自己跑完，
#      于是它只**登记**：立刻返回，但如实报告 running 仍然是 True、停机尚未
#      生效；它在当前事务结束的那一刻才真正生效。把这两种混成一个"立刻返回
#      且立刻生效"，就会出现"stop() 已经返回、Agency 记录随后才落地"。
#   5. **每条到期都有交代。** 要么留下一条耐久的终局记录（Agency 日志里有它、
#      投递箱里它被确认了），要么明确地仍然待处理。没有第三种状态，也没有
#      "无限期悬着"——重试预算用完就写终局失败记录。
#
# 研究会话的 /ws/run 确定性 round robin 跟这里没有任何关系：那条路上时钟不动，
# 什么都不会到期，而且 session_runtime.py 不 import 这个包（有 AST 测试盯着）。
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Dict, List, Mapping, Optional, Set, Tuple

from pns.models.activation import ActivationDue
from pns.models.agency import AgencyBudget, AgencyOutcome
from pns.models.authored import GenerationAudit
from pns.models.clock_anchor import ClockAnchor, utc_now
from pns.models.cognition import (
    RENEWAL_BLOCKED_BY,
    RENEWAL_POLICIES,
    CognitionCause,
    CognitionTimeline,
    allowance_used_on_day,
    consumes_allowance,
    day_end,
    unavailable_causes,
)
from pns.models.event import Event, EventType
from pns.models.session import SessionState
from pns.models.time_events import QuietTime, quiet_time_report
from pns.models.world_state import WorldState
from pns.runtime.agency.engine import (
    AgencyEngine,
    AgencyEngineError,
    ProposalPlan,
    free_closure_kind,
)
from pns.runtime.autonomy.audit import AuditError, AuditRequest
from pns.runtime.autonomy.context import DIALOGUE_OUTPUT_RULES
from pns.runtime.autonomy.outcome import (
    ActivationOutcome,
    ActivationResult,
    RetryPolicy,
    outcome_for,
)
from pns.runtime.memory.encoder import MemoryEncoder
from pns.runtime.memory.recall import MemoryRecall
from pns.runtime.event_commit import (
    _commit_rhythm_event,
    commit_authority_event,
    commit_session_event,
)
from pns.runtime.formal_world import (
    FormalWorldError,
    check_roster_runnable,
    evaluate_rhythm_gate,
)
from pns.runtime.agency.context import upcoming_routine
from pns.runtime.rhythm import RhythmDirector
from pns.runtime.scheduler import REPLY_ACTIVATION_PREFIX, PersistentScheduler
from pns.runtime.usage_pace import (
    daytime_released,
    daytime_share,
    is_night,
    next_release,
    reply_limit,
)
from pns.world.occasions import describe_today

# 已经是这些原因时 Stop 什么都不写：授权本来就没开，或已经关了。
# 认知时间线上只有一种 fault，但有两个来源会报它：时钟 worker 自己故障，和套餐线路
# 的闸门关了（COG-2）。各记各的，最后一个解除才清。
FAULT_CLOCK = "clock"
FAULT_USAGE = "usage"
FAULT_PACE = "pace"

_STOP_IS_NOOP = frozenset({CognitionCause.NOT_STARTED, CognitionCause.OPERATOR_PAUSED})

# 状态投影里默认回看多少条。
_RECENT = 20
# 前置门在闸门内外的结论不一致时，最多回到闸门里重判几次。每次都不调模型；
# 超过就按一次可重试的失败交回，到期仍待处理（不落任何记录）。
_QUIET_RECHECKS = 3
_AUDIT_RECENT_LINES = 12


def _is_reply(item) -> bool:
    """一条排期或到期是不是回话机会。前缀是保留的，只有系统排得进来。"""
    return item.activation_id.startswith(REPLY_ACTIVATION_PREFIX)


class AllowanceSpentToday(ValueError):
    """同一世界日里再 Start，但给的 N 不比今天已经用掉的多（TODO 43）。

    这不是服务坏了，是"今天的额度已经用完了"：重启或 Stop→Start 不再白送一份。
    """

    def __init__(self, used: int, allowance: int):
        super().__init__(
            f"这个世界日已经用掉 {used} 次认知，额度 {allowance} 不够再开；"
            f"要么填大于 {used} 的额度，要么等下一个续额边界"
        )
        self.used = used
        self.allowance = allowance


class AutonomyError(ValueError):
    """这次调用根本不该发生（绑了第二个协调器、停机后还要推时钟等）。

    它跟 ActivationOutcome 里的失败码是两类东西：失败码是"处理过，结论是
    没成"，会留下可查的结果；AutonomyError 是"这次调用的前提就不成立"。
    """


class _NotQuiet(Exception):
    """按安静的一步走，作息却在这一刻交出了事件：整步回滚，改记录模式重走。"""


class AutonomousRuntime:
    """一个会话里唯一一份自主运行时协调器。

    编排逻辑属于 **cold update**：它是运行时逻辑，不是内容配置。没有任何
    构造它的路径读磁盘配置，ContentRegistry 也没有任何字段能碰到它 ——
    P7 的重载换掉的是配置快照，动不了一个已经在跑的世界。
    """

    def __init__(
        self,
        state: SessionState,
        *,
        policy=None,
        auditor=None,
        budget: Optional[AgencyBudget] = None,
        retry: Optional[RetryPolicy] = None,
        recall_budget=None,
        rhythm: Optional[RhythmDirector] = None,
        allowance_renewal: Optional[str] = None,
        usage_breaker=None,
        name: str = "autonomy",
    ) -> None:
        if not isinstance(state, SessionState):
            raise AutonomyError("自主运行时必须绑定在一个 SessionState 上")
        if not isinstance(state.world_state, WorldState):
            raise AutonomyError("自主运行时绑定的会话还没有权威 WorldState")
        if auditor is None or not callable(getattr(auditor, "audit", None)):
            raise AutonomyError("自主运行时需要一个提供 audit() 的判分器")

        self._state = state
        self._auditor = auditor
        self._name = name
        self._retry = retry if retry is not None else RetryPolicy()
        if not isinstance(self._retry, RetryPolicy):
            raise AutonomyError("retry 必须是 RetryPolicy")
        # 内容作者写下的日常作息表。没有就是没有 —— 绝不在这里造一份默认的：
        # 一份凭空生成的作息表会让"这个角色此刻在做什么"有一个没人写过的答案。
        if rhythm is not None and not isinstance(rhythm, RhythmDirector):
            raise AutonomyError("rhythm 必须是 RhythmDirector")
        self._rhythm = rhythm
        # 有限 Start 记进时间线的续额策略（COG-1）。来自代码里的正式世界定义，
        # 由绑定方交进来，不从存档读：存档决定不了自己的授权怎么续。
        if allowance_renewal is not None and allowance_renewal not in RENEWAL_POLICIES:
            raise AutonomyError(f"未知的续额策略: {allowance_renewal!r}")
        self._allowance_renewal = allowance_renewal
        # 套餐线路的闸门（pns/runtime/usage_breaker.py）。不给就没有这回事。
        self._usage_breaker = usage_breaker
        self._fault_sources: Set[str] = set()
        self._pace: Optional[Dict] = None

        # 已经绑在这个会话上的服务原样复用；没有的才建。协调器不是它们的
        # 拥有者，只是它们的编排者 —— 所以它绝不会造出第二份权威。
        if state.scheduler is not None:
            if not isinstance(state.scheduler, PersistentScheduler):
                raise AutonomyError("会话上绑着的调度器不是 PersistentScheduler")
            self._scheduler = state.scheduler
        else:
            self._scheduler = PersistentScheduler(state)

        if state.agency_engine is not None:
            if policy is not None:
                # 引擎已经绑了策略，再交一个进来会得到两份互相看不见的"谁在
                # 替这些角色做决定"。响亮失败，不静默取其一。
                raise AutonomyError(
                    "这个会话已经绑定过 Agency 引擎，不能再指定策略"
                )
            self._agency = state.agency_engine
        else:
            self._agency = AgencyEngine(state, policy=policy, budget=budget)
        # 引擎从这里读作息（"接下来按习惯要做什么"，FIX-62）。绑的是查询，
        # 入住换掉 self._rhythm 之后引擎自然读到新的那份。
        self._agency.bind_rhythm(self._rhythm_for)

        self._memory = (
            state.memory_encoder
            if state.memory_encoder is not None
            else MemoryEncoder(state)
        )
        self._recall = MemoryRecall(state, recall_budget)

        # 提交许可闸门。它保护三样东西，而且只保护这三样：运行标志的翻转、
        # "这次写入准不准"的判断、以及那次写入本身。慢调用一律在闸门之外 ——
        # 一个卡住的模型调用不该让 stop() 也跟着卡住。
        #
        # 用可重入锁而不是普通锁：提交事务里的代码有可能回头调用 stop()。
        # 同一个线程再进来必须放行，否则那次提交会把自己锁死在半截 ——
        # 而那正是这把锁本来要防的事。
        self._gate = threading.RLock()
        self._agency._proposal_gate = self._gate
        self._started = False
        self._running = False
        self._stop_reason: Optional[str] = None
        # 事务内部请求的停机：登记在这里，事务结束时才翻转 _running。
        self._stop_deferred = False
        # 谁正在事务里、嵌了几层。提交全程持锁，所以同一时刻至多一个线程。
        self._committing_thread: Optional[int] = None
        self._committing_depth = 0
        # 正在走时钟步的线程。挂着作息的世界只让这里推时钟（见 _owns_clock_step）。
        self._clock_step_thread: Optional[int] = None
        # 正在处理中的到期资格。同一条被两个线程同时处理不会重复提交（交接
        # 是一次性的，提案身份也是推导出来的），但会白跑两次生成和两次判分，
        # 而且第二个线程会在提交那一刻拿到一个含义不明的交接错误。响亮拒绝
        # 比两次模型调用便宜得多。
        self._in_flight: Set[str] = set()
        # 每条到期资格已经失败过几次。刻意只活在进程里：跨进程重启的持久化
        # 是 P12 的事。丢掉它的后果是重试预算重新开始数，而不是重复提交 ——
        # 重复提交由推导出来的提案身份和交接的一次性挡着。
        self._attempts: Dict[str, int] = {}
        self._results: List[ActivationResult] = []

        try:
            state.attach_autonomy(self)
        except (RuntimeError, TypeError) as e:
            raise AutonomyError(str(e)) from e

    # ── 读 ──────────────────────────────────────────────────────────────
    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def session_id(self) -> str:
        return self._state.session_id

    @property
    def world(self) -> WorldState:
        return self._state.world_state

    @property
    def clock(self) -> datetime:
        """当前模拟时间。权威值始终在 WorldState 上，这里不另存一份。"""
        return self._state.world_state.clock

    @property
    def scheduler(self) -> PersistentScheduler:
        return self._scheduler

    @property
    def agency(self) -> AgencyEngine:
        return self._agency

    @property
    def memory(self) -> MemoryEncoder:
        return self._memory

    @property
    def recall(self) -> MemoryRecall:
        return self._recall

    @property
    def auditor(self):
        return self._auditor

    @property
    def retry(self) -> RetryPolicy:
        return self._retry

    @property
    def rhythm(self) -> Optional[RhythmDirector]:
        """这个世界打开时锁定的那份作息表集合；没有就是 None。"""
        return self._rhythm

    @property
    def running(self) -> bool:
        """此刻还接不接受新的写入。

        这是一次**瞬时读取**，不是快照：读完的下一纳秒它就可能变了，而且它
        刻意不拿闸门 —— 拿了的话，"提交进行中吗"这个问题就永远问不出来（问的
        人会被那次提交挡住）。需要一致快照的用 status()。
        """
        return self._running

    def warm_admissible(self) -> bool:
        """此刻认知可不可用 —— 给提示词缓存续命（COST-2）问的。

        它跟真实生成的"认知不可用就当场收尾"用的是**同一个**判据
        （`pns.models.cognition.unavailable_causes`），只是没有一条具体的到期，
        `fired_at` 取当前模拟时刻：额度耗尽、故障、现实时钟落后、backlog 盖住
        此刻、没 Start、已 Stop，一律是 False。

        它**不**模拟某个住民的免费收尾、策略签发或要不要判分：它回答的是"一条
        新的认知操作现在能不能进生成路径"，不是"马上会不会有 provider 调用"。
        没有认知时间线的会话（研究会话）一律 False：续命只属于持久世界。
        """
        with self._gate:
            if not self._running or self.stop_requested:
                return False
            timeline = self._state.cognition
            if timeline is None:
                return False
            return not unavailable_causes(timeline.current, self.clock)

    @property
    def stop_requested(self) -> bool:
        """有没有被要求停止过。

        它跟 `running` 不是一回事：事务内部登记的停机会让这个为 True、而
        `running` 暂时仍然是 True，直到那个事务结束。
        """
        return self._stop_reason is not None

    @property
    def stopping(self) -> bool:
        """已经登记、但还没生效的停机。"""
        return self.stop_requested and self._running

    @property
    def stop_reason(self) -> Optional[str]:
        return self._stop_reason

    @property
    def in_transaction(self) -> bool:
        """**本线程**此刻是不是正处在一次提交事务里面。

        它刻意不拿闸门：拿了就永远问不出来（问的人会被那次提交挡住），而这
        个问题的用处正是"我现在能不能做一件需要闸门的事"。不拿锁也是安全的 ——
        只有本线程自己会把这两个字段写成"我"，所以答案对本线程永远是准的；
        别的线程正在事务里时，这里得到 False，随后那次加锁会如实等它结束。

        持久化层用它判断"能不能在这里取快照"：事务内部取快照会拿到一份事件
        写了、记忆还没落地的半截世界，而闸门是可重入的，不会替它挡住。
        """
        return bool(self._committing_depth) and self._committing_thread == (
            threading.get_ident()
        )

    @contextmanager
    def lifecycle_boundary(self, timeout: Optional[float] = None):
        """把一次生命周期操作串到跟 start / stop / 提交**同一条**边界上。

        它拿**两把**锁，顺序固定，而且两把都必须拿：

          1. **协调器闸门。** 持有期间没有任何提交能被准入，也没有 start/stop
             能翻转运行标志。
          2. **会话自己的独占边界**（SessionState.snapshot_boundary）。闸门只
             管得住协调器发起的提交；调度器的时间推进和事件提交层会直接开
             atomic_commit()，闸门看不见它们。而且这里必须是**互斥**，不能是
             "查一下有没有人在事务里"——查完到 to_dict() 之间那段窗口里，一次
             时间推进照样能开起来并跟快照重叠。

        锁顺序是全局唯一一条：**闸门 → 会话边界**。反过来拿会死锁。事务内部
        回头拿闸门只有一种合法情形（P11 的"事务内部 stop()"），那时闸门本来就
        在自己手上，拿的是同一把可重入锁。

        块内只许放确定性的纯内存工作（取快照），绝不放 I/O 或模型调用：两把锁
        都攥着，一次 fsync 会把停机一起堵住。

        事务**内部**进来一律拒绝（两层各拒一次，消息不同好定位）：两把锁都是
        可重入的，会放行同一个线程，而那一刻的世界是半截的 —— 放行等于允许存下
        一份不存在过的世界。
        """
        with self._gate:
            if self.in_transaction:
                raise AutonomyError(
                    "不能在一次提交事务内部进入生命周期边界：那一刻的世界是"
                    "半截的（事件已经写了、记忆还没落地）"
                )
            with self._state.snapshot_boundary(timeout):
                yield self

    def commit_external_event(self, event: Event) -> Dict:
        """在线性化闸门内提交一条由受信接口构造的事件。

        这条入口不给模型，也不接受任意状态字典；调用方必须先构造能通过 Event
        与提交边界校验的类型化事件。它存在是为了让 Dashboard 等操作者入口与
        自主提交共用同一条 stop/事务语义。
        """
        if not isinstance(event, Event):
            raise AutonomyError("外部提交只能接受 Event")
        if event.type is not EventType.CHARACTER_ACTIVITY_CHANGED:
            raise AutonomyError(
                "外部提交目前只允许 character.activity_changed；台词必须经过 "
                "Agency 与 Router 审计路径"
            )
        with self._gate:
            self._require_running("提交外部事件")
            return commit_session_event(self._state, event)

    # ── 启停 ────────────────────────────────────────────────────────────
    def start(self) -> Dict:
        """开始接受到期资格。只能调用一次。

        停过之后不能再启动，**哪怕它根本没启动过**：一个"停了又开"的运行时，
        会让"停机期间发生了什么"这个问题没有单一答案。判据是"有没有被要求
        停止过"，不是"现在跑没跑"——只看后者的话，先 stop 再 start 会得到一个
        既有停机理由、又自称在跑的运行时。要接着跑，就从存档恢复出一个新的
        协调器。

        检查与翻转在**同一次持锁**里完成，跟 stop() 走同一条边界。分开的话，
        两者之间的那一瞬间就是一个竞态：start() 查完发现没停过，stop() 在这时
        落地，start() 接着把 running 翻成 True —— 于是运行时既在跑、又带着一个
        停机理由。两个并发的 start() 也会双双"成功"。
        """
        with self._gate:
            if self._started:
                raise AutonomyError("自主运行时已经启动过了")
            if self._stop_reason is not None:
                raise AutonomyError(
                    f"自主运行时已经被要求停止（{self._stop_reason}），不能启动"
                )
            self._started = True
            self._running = True
            return self._status_locked()

    def stop(self, reason: str = "stopped") -> Dict:
        """请求停止。幂等，而且**保留第一个理由**。

        第一个理由才是真正的原因，后来的都是它的后果。

        返回值有两种，靠 `running` 区分，而且这个区分是本方法的全部要害：

        **已生效**（`running=False`）。外部线程调用一律是这一种。stop() 会在
        闸门上等在跑的那次提交**整个结束**——包括 Agency 记录和交接确认，它们
        都在那个事务里面。于是这句话是真的：*stop() 返回之后，没有任何提交能
        再落地*。

        **已登记、尚未生效**（`running=True`，`stop_requested=True`）。只在
        事务**内部**调用时发生（比如提交路径上的代码发现了必须停机的情况）。
        它没法等自己跑完 —— 那是在等自己，只能死锁 —— 所以它登记下来，在当前
        事务结束的那一刻生效。这时如实报告 running 仍然是 True：谎称已经停了，
        紧接着又把 Agency 记录和确认写下去，正是这条契约要防的事。

        两种都不会打断一个已经进了 atomic_commit() 的事务：撕开它会留下半条
        事件，比晚停一次严重得多。
        """
        if not isinstance(reason, str) or not reason:
            raise AutonomyError("stop 的理由必须是非空字符串")
        with self._gate:
            if self._stop_reason is None:
                self._stop_reason = reason
            if self._committing_depth and self._committing_thread == (
                threading.get_ident()
            ):
                # 拿得到闸门、而且事务是自己开的 —— 只能登记，不能等。
                self._stop_deferred = True
            else:
                # 走到这里说明闸门在手，因此没有任何事务在跑（提交全程持锁）。
                self._running = False
            return self._status_locked()

    @contextmanager
    def _committing(self):
        """标记本线程正处在提交事务里。调用方已经持着闸门。

        它存在只为一件事：让事务内部调用的 stop() 认出"这是我自己"，从而
        登记而不是空等。事务结束（无论成功还是回滚）时，登记过的停机在这里
        真正生效 —— 这一刻已经在 Agency 记录和交接确认之后。
        """
        self._committing_thread = threading.get_ident()
        self._committing_depth += 1
        try:
            yield
        finally:
            self._committing_depth -= 1
            if self._committing_depth == 0:
                self._committing_thread = None
                if self._stop_deferred:
                    self._stop_deferred = False
                    self._running = False

    # ── 处理一条到期资格 ────────────────────────────────────────────────
    def process_due(self, due: ActivationDue) -> ActivationResult:
        """把一条到期资格走完整条链，产出一个结局。

        顺序是刻意的：先在不改任何状态的前提下把提案、生成、判分全做完，
        再一次性进事务。于是慢调用全部发生在事务之外，而事务里只有确定性的
        校验与写入。
        """
        if not isinstance(due, ActivationDue):
            raise AutonomyError("只能处理 ActivationDue")
        with self._gate:
            if not self._running:
                # 还没启动，或者已经停了。什么都不碰 —— 到期记录仍然待处理。
                return self._record(
                    self._stopped_result(
                        due, attempt=self._attempts.get(due.due_id, 0)
                    )
                )
            if due.due_id in self._in_flight:
                raise AutonomyError(
                    f"到期记录 '{due.due_id}' 正在被处理，不能同时处理第二次"
                )
            self._in_flight.add(due.due_id)
            attempt = self._attempts.get(due.due_id, 0) + 1
        try:
            if self._usage_breaker is None:
                return self._process(due, attempt)
            with self._usage_breaker.activation() as granted:
                if not granted:
                    # 别的线程正拿着唯一一条试探。这一条先不动，也不算试过一次。
                    return self._record(self._waiting_result(due, attempt=attempt - 1))
                return self._process(due, attempt)
        finally:
            with self._gate:
                self._in_flight.discard(due.due_id)

    def _process(self, due: ActivationDue, attempt: int) -> ActivationResult:
        """一条到期资格的实际处理。慢调用都在这里，而且都在闸门之外。"""

        for _ in range(_QUIET_RECHECKS):
            # ── 认知不可用：不问策略、不调模型，当场收尾（设计 §5.2） ────
            # 判定与提交在同一次持锁里：时间线的转换也走这把闸门，查完到写入
            # 之间它变不了。
            with self._gate:
                if self._running and self._state.arrangements.lapse(due, self.clock, self._state.catch_up_target or self.clock):
                    closure = self._agency.closure_plan(due)
                    if closure is not None:
                        return self._record(self._commit_admitted(due, closure, attempt))
                self._sync_pace(may_clear=False, due=due)
                closed = self._close_if_unavailable(due, attempt)
                if closed is not None:
                    return closed
                # ── 免费收尾：不问策略就能结案的当场结案（PLAN-1） ───────
                # 前置门收尾、失效回话、角色已不在。同一个理由放在闸门里：这些
                # 条件（同处者、观察、作息、对话媒介）也只经闸门改变，签发与
                # 事务内重判之间插不进别的写入。
                if self._running:
                    closure = self._agency.closure_plan(due)
                    if closure is not None:
                        return self._record(self._commit_admitted(due, closure, attempt))

            # ── 提案（含生成，纯的） ───────────────────────────────────
            plan = self._agency.propose(due)
            closed = self._close_if_usage_paused(due, attempt)
            if closed is not None:
                return closed
            if not self._running:
                # 生成期间被要求停止。模型回来晚了，这句话就不算数 —— 不提交、
                # 不确认、不消耗重试预算。
                #
                # 这次检查是**省事**，不是保证：它让一条注定提交不了的提案不必再
                # 白跑一趟判分。真正挡住提交的是闸门里那次加锁判断（见 _commit），
                # 因为"查完"到"进事务"之间永远有一段窗口。
                return self._record(self._stopped_result(due, attempt=attempt - 1))
            if not self._agency.is_issued(plan):
                break
            # 放开闸门之后条件变了，propose() 签发了一份免费收尾。它是在闸门外
            # 签的，回到闸门里重判，而不是拿它去赌提交时的重判。
        else:
            return self._record(
                self._retry_result(
                    due,
                    self._agency._require_character(due),
                    attempt,
                    "免费收尾的结论在闸门内外反复变化",
                )
            )

        retryable = self._retryable_policy_failure(plan)
        if retryable is not None and not self._retry.exhausted(attempt):
            return self._record(
                self._retry_result(due, plan.character_id, attempt, retryable)
            )
        exhausted = retryable is not None
        if exhausted:
            plan = plan.annotated(retry_budget_exhausted=True, attempts=attempt)

        # ── 判分（纯的） ───────────────────────────────────────────────
        if plan.verdict.acted and plan.requires_audit:
            try:
                audit = self._auditor.audit(self._audit_request(plan))
            except AuditError as e:
                closed = self._close_if_usage_paused(due, attempt)
                if closed is not None:
                    return closed
                return self._record(
                    self._audit_failure(due, plan, attempt, e.retryable, str(e))
                )
            except Exception as e:  # 判分器实现自己的 bug
                return self._record(
                    self._audit_failure(
                        due, plan, attempt, False, f"{type(e).__name__}: {e}"
                    )
                )
            # 判分撞限时 Router 交回的是一份"没判完"的结果，不是异常。先看闸门，
            # 免得把它当成"判了，不接受"。
            closed = self._close_if_usage_paused(due, attempt)
            if closed is not None:
                return closed
            if not isinstance(audit, GenerationAudit):
                # 判分器交回来的不是一份凭据。这不是"判成了不接受"，也不是
                # 一次可以重试的故障 —— 一个返回错类型的判分器不会自己好起来。
                # 不在这里拦的话，它会一路走到审计细节那一行才炸成一个
                # AttributeError，被当成"提交事务被打断"白烧掉重试预算。
                return self._record(
                    self._audit_failure(
                        due,
                        plan,
                        attempt,
                        False,
                        f"判分器返回了 {type(audit).__name__}，不是 GenerationAudit",
                    )
                )
            if not self._running:
                # 判分回来晚了。同上：省事，不是保证 —— 兜底在闸门里。
                return self._record(self._stopped_result(due, attempt=attempt - 1))
            plan = plan.with_audit(audit)

        return self._record(self._commit(due, plan, attempt, as_failure=exhausted))

    def _close_if_unavailable(
        self, due: ActivationDue, attempt: int
    ) -> Optional[ActivationResult]:
        """认知此刻不可用就当场收尾。调用方持着闸门。"""
        if not self._running or not self._agency.unavailable_causes_for(due):
            return None
        return self._record(
            self._commit_admitted(
                due,
                ProposalPlan(
                    due=due,
                    character_id=self._agency._require_character(due),
                    policy="",
                    proposed_at=self.clock,
                    verdict=AgencyOutcome.REJECTED_UNAVAILABLE,
                ),
                attempt,
            )
        )

    def _close_if_usage_paused(
        self, due: ActivationDue, attempt: int
    ) -> Optional[ActivationResult]:
        """慢调用刚回来：闸门要是在这期间关了，这条按认知不可用收尾，不再重试。"""
        if self._usage_breaker is None or self._state.cognition is None:
            return None
        if not self._usage_breaker.paused:
            return None
        with self._gate:
            if not self._running:
                return None
            self._sync_usage_fault()
            return self._close_if_unavailable(due, attempt)

    def _sync_usage_fault(self, wall: Optional[datetime] = None) -> None:
        """让时间线上的 fault 跟闸门一致。调用方持着闸门。"""
        paused = self._usage_breaker.paused
        if paused and FAULT_USAGE not in self._fault_sources:
            self.begin_fault(wall=wall, source=FAULT_USAGE)
        elif not paused and FAULT_USAGE in self._fault_sources:
            self.clear_fault(wall=wall, source=FAULT_USAGE)

    def poll_usage(self, *, wall: Optional[datetime] = None) -> None:
        """时钟 worker 每一轮推进之前调一次：读数、试探时刻、时间线对齐。"""
        breaker = self._usage_breaker
        if breaker is None or self._state.cognition is None:
            return
        with self._gate:
            # 今天的安排先对齐，下面要用。它看的读数是上一轮的，晚几秒没有关系。
            self._sync_pace(wall)
            # 操作员没开、已经停、额度用完、今天的份用完，或者时钟自己在故障：没有
            # 到期会真的去说话，进入试探只会白白把 fault 清掉。
            others = self._state.cognition.current.causes - {CognitionCause.FAULT}
            breaker.poll(may_probe=not others and self._fault_sources <= {FAULT_USAGE})
            self._sync_usage_fault(wall)

    @property
    def pace_status(self) -> Optional[Dict]:
        """最近一轮算出的今天的安排。只读缓存、不拿闸门：存盘时查状态不能被卡住。"""
        return self._pace

    def _plan_pace(self) -> Optional[Dict]:
        """今天安排几次、深夜之前最多几次、到此刻放出几次、是不是该等。没有安排时是 None。"""
        breaker, timeline = self._usage_breaker, self._state.cognition
        pacer = breaker.pacer if breaker is not None else None
        if pacer is None or timeline is None:
            return None
        current = timeline.current
        if current.renewal is None or current.causes & RENEWAL_BLOCKED_BY:
            return None
        end = day_end(current.renewal, self.clock)
        used = current.daily_allowance - self._run_remaining(current)
        pace = pacer.plan(
            self.session_id,
            day_start=end - timedelta(days=1),
            day_end=end,
            clock=self.clock,
            used=used,
            reading=breaker.trusted_reading,
        )
        # 操作员填的 N 是天花板；深夜那一半按压过天花板之后的数算。
        target = min(pace.target, current.daily_allowance)
        daytime = daytime_share(target)
        night = is_night(self.clock, end)
        released = target if night else daytime_released(daytime, self.clock, end)
        holding = used >= released
        resumes = None
        if holding:
            resumes = end if night else next_release(daytime, used, self.clock, end)
        return {
            "target": target,
            "daytime": daytime,
            "released": released,
            "used": used,
            "night": night,
            "holding": holding,
            "resumes_at": resumes.isoformat() if resumes is not None else None,
            "source": pace.source,
        }

    def _sync_pace(
        self,
        wall: Optional[datetime] = None,
        *,
        may_clear: bool = True,
        due: Optional[ActivationDue] = None,
    ) -> None:
        """今天（或白天到此刻放出）的次数用完就停下，到点再开。调用方持着闸门。

        处理每条到期之前也要问一次：一轮里可能连着处理好几条，只在轮初问会超。
        只数已经落账的次数，跟每日上限一样：一个世界只有时钟 worker 一个线程在逐条处理。

        `due` 是正要处理的那一条；None 是轮与轮之间对齐。还能预支时先不停，见
        `_lending()`；那时状态里也不说在等。
        """
        if self._usage_breaker is None or not self._running:
            return
        self._pace = self._plan_pace()
        holding = self._pace is not None and self._pace["holding"]
        if holding and self._lending(due):
            if FAULT_PACE not in self._fault_sources:
                self._pace = {**self._pace, "holding": False, "resumes_at": None}
            return
        if holding and FAULT_PACE not in self._fault_sources:
            self.begin_fault(wall=wall, source=FAULT_PACE)
        elif not holding and may_clear and FAULT_PACE in self._fault_sources:
            self.clear_fault(wall=wall, source=FAULT_PACE)

    def _may_lend(self, moment: datetime) -> bool:
        """到 moment 那一刻，回话还有没有得用（含预支）。用最近一次算出的安排。"""
        pace = self._pace
        if pace is None:
            return False
        end = day_end(self._state.cognition.current.renewal, moment)
        if end != day_end(self._state.cognition.current.renewal, self.clock):
            # 那一刻已经是新的一天，次数从头算。真有没有得用，处理它之前还会再问。
            return True
        if is_night(moment, end):
            return pace["used"] < pace["target"]
        released = daytime_released(pace["daytime"], moment, end)
        return pace["used"] < reply_limit(pace["daytime"], released)

    def _lending(self, due: Optional[ActivationDue]) -> bool:
        """今天的份放到此刻已经用完，但还有回话能用预支：这一次先不停。

        每停一次、开一次，认知时间线就长两段，所以能不停就不停：回话不停，不花次数
        就能结案的节拍不停，轮与轮之间还有回话等着也不停。别的来源正在故障时照常
        登记，免得那边一解除就以为可以说话了。
        """
        if self._fault_sources - {FAULT_PACE}:
            return False
        if due is not None and _is_reply(due):
            return self._may_lend(self.clock)
        if self._fault_sources:
            return False
        if due is None:
            return self._reply_can_go()
        return self._may_lend(self.clock) and self._agency.closes_for_free(due)

    def _reply_can_go(self, by: Optional[datetime] = None) -> bool:
        """有没有一条回话在等（给了 `by` 就得在那之前到期），而且轮到它时还有得用。

        等着的有两种：已经到期、上次没处理成要重试的；和下一个到期时刻的。
        """
        if any(_is_reply(due) for due in self._agency.pending_due()):
            return self._may_lend(self.clock)
        next_at = self._scheduler.next_due_at()
        if next_at is None:
            return False
        moment = _ceil_minute(next_at)
        if by is not None and moment > by:
            return False
        return any(
            _is_reply(item) for item in self._scheduler.preview_due(moment)
        ) and self._may_lend(moment)

    def _lend_to_replies(self, target: datetime) -> None:
        """正等着今天的份、却有回话马上到期：还有得用的话，走下一步之前先放开。

        到期在时钟步里就会按不可用收尾，所以必须赶在那一步之前。按时钟放开，不按
        锚点：时钟落后几分钟时，按锚点会把这条回话也算进停着的那一段。回话办完，
        同一分钟的节拍或下一轮对齐会再停下。调用方持着闸门，投递箱是空的。
        """
        if self._fault_sources != {FAULT_PACE}:
            return
        # 时钟可能已经走过了上一次对齐的那一刻，先按现在重算。
        self._pace = self._plan_pace()
        if not self._reply_can_go(by=target):
            return
        self._ledger(
            lambda state: state.set_cognition(
                self._timeline(state).fault_cleared(
                    log_length=len(state.agency), sim=self.clock, wall=self._wall(None)
                )
            )
        )
        self._fault_sources.discard(FAULT_PACE)
        self._pace = {**self._pace, "holding": False, "resumes_at": None}

    @property
    def usage_breaker(self):
        return self._usage_breaker

    def process_pending(
        self, max_results: Optional[int] = None
    ) -> Tuple[ActivationResult, ...]:
        """把投递箱里还没评估的到期资格按触发顺序处理掉。

        停机之后剩下的那些原样留在待处理 —— 处理它们的是恢复之后的下一个
        协调器，不是这一个。

        已经被别的线程拿在手上的那条会被**跳过**，不会让这一轮抛错中断：
        它没有丢，正有人在处理它，而这一轮的返回值只报告"这次调用真的处理
        了哪些"。`max_results` 只限制本次真正处理的条数，剩余记录继续待办。
        点名处理某一条（process_due）则仍然响亮拒绝 —— 调用方要的就是那一
        条，静默跳过会让它以为处理过了。
        """
        if max_results is not None:
            if (
                isinstance(max_results, bool)
                or not isinstance(max_results, int)
                or max_results < 0
            ):
                raise AutonomyError("max_results 必须是非负整数或 None")
        results = []
        pending = self._agency.pending_due()
        paced = self._usage_breaker is not None and self._usage_breaker.pacer is not None
        if paced:
            # 次数有限时，同一刻到期的先办回话：不让旁人的节拍用掉最后一次。
            pending = sorted(pending, key=lambda due: (due.fired_at, not _is_reply(due)))
        for due in pending:
            if paced and not _is_reply(due) and any(
                _is_reply(other) and other.fired_at <= due.fired_at
                for other in self._agency.pending_due()
            ):
                # 回话没办成、要重试：节拍等它。先办节拍会停下，重试时就没得用了。
                break
            if max_results is not None and len(results) >= max_results:
                break
            with self._gate:
                if not self._running:
                    break
                if due.due_id in self._in_flight:
                    continue
            try:
                results.append(self.process_due(due))
            except AutonomyError:
                # 检查与进入之间被别的线程抢走了。跳过，不中断这一轮。
                continue
        return tuple(results)

    # ── 日常作息 ────────────────────────────────────────────────────────
    def apply_rhythm(self) -> Tuple[Dict, ...]:
        """把世界对齐到此刻的作息，返回这次提交的事件投影。

        产品路径上它发生在每一个时钟步里（见 `_clock_step_locked`）；这个公开
        入口只在当前时刻单独对齐一次，给操作面和测试用。它是幂等的：判据是世界
        历史，不是内存里的标记。整批变更共用**一个**事务，并跟
        `commit_external_event()` 走同一条闸门与停机语义：停机之后不提交。
        """
        if self._rhythm is None:
            return ()
        with self._gate:
            if not self._running:
                return ()
            with self._committing():
                with self._state.atomic_commit():
                    return self._apply_rhythm_locked()

    def _apply_rhythm_locked(self) -> Tuple[Dict, ...]:
        """调用方持着闸门和事务。提交作息事件，记下新发现"走不到"的段。"""
        if self._rhythm is None:
            return ()
        state = self._state
        step = self._rhythm.plan_step(
            self.world,
            state.events,
            correlation_id=state.session_id,
            dispositions=state.rhythm_dispositions,
        )
        committed = tuple(_commit_rhythm_event(state, event) for event in step.events)
        if step.unreachable:
            state.add_rhythm_dispositions(step.unreachable)
        return committed

    # ── 认知时间线与锚点（WORLD-1 设计 §2、§5、§13–§14） ────────────────
    #
    # 每次转换都在闸门内、在一个事务里完成：它与 Agency 记录的追加、时钟步
    # 共用同一个全序。转换的模拟分钟有两种来源（见 CognitionInterval）：
    # 按时钟生效的记当时的时钟；按现实时间生效的记锚点分钟，但不早于时钟——
    # 已经触发的到期都发生在它之前。
    def open_clock(self, anchor: ClockAnchor, *, wall: Optional[datetime] = None) -> None:
        """新世界：时间从锚点开始走，认知从"还没 Start"开始。只在建世界时调用。"""
        if not isinstance(anchor, ClockAnchor):
            raise AutonomyError("open_clock 需要一个 ClockAnchor")
        stamp = self._wall(wall)

        def change(state: SessionState) -> None:
            if state.cognition is not None:
                raise AutonomyError("这个世界已经有认知时间线了")
            state.set_cognition(
                CognitionTimeline.open(
                    log_length=len(state.agency), sim=self.clock, wall=stamp
                )
            )
            state.set_anchor(anchor)

        self._ledger(change)

    def restore_clock(self, *, wall: Optional[datetime] = None) -> Dict:
        """从存档恢复：停机期间的一律 process_stopped；现实时钟若落后于存档时钟，
        另开 wall_clock_behind，时间不倒退、也不重锚（设计 §2）。"""
        anchor = self._require_anchor()
        wall = wall if wall is not None else utc_now()
        stamp = self._wall(wall)
        target = anchor.minute_at(wall)

        def change(state: SessionState) -> None:
            timeline = state.cognition.restored(
                log_length=len(state.agency), sim=max(target, self.clock), wall=stamp
            )
            if target < self.clock:
                timeline = timeline.wall_clock_behind(
                    log_length=len(state.agency), sim=self.clock, wall=stamp
                )
            state.set_cognition(timeline)

        self._ledger(change)
        return self.cognition_status(wall)

    def start_cognition(
        self, run_allowance: Optional[int], *, wall: Optional[datetime] = None
    ) -> Dict:
        """操作员 Start：清掉操作员层面的原因，装满单次额度。

        从下一个完整模拟分钟起生效：补跑途中按下 Start，停机期间触发的到期
        仍然不可用（设计 §5.1）。故障、现实时钟落后、世界上限不归它管——
        它们还在时，Start 成功返回，但如实报告认知仍不可用。

        这个运行时带续额策略、额度有限时，授权是"每个世界日最多 N 次"：
        额度在每个边界之后续满，直到 Stop 或重启（COG-1）。同一世界日里再
        Start（Stop 之后、重启恢复之后）不重新装满：这次只装 N 减去今天已经
        用掉的，N 不比已用的多就拒绝（AllowanceSpentToday，TODO 43）。
        """
        wall = wall if wall is not None else utc_now()
        with self._gate:
            self._require_running("Start")
        renewal = self._allowance_renewal if run_allowance is not None else None

        def change(state: SessionState) -> None:
            timeline = self._timeline(state)
            sim = self._anchor_minute(wall)
            allowance, day_allowance, day_start = run_allowance, None, None
            if renewal is not None:
                # 这次授权从哪一天开始付账，看**时钟**而不是锚点：时钟停在边界、或补跑
                # 还没追上时，接下来要处理的到期仍属于时钟所在的那一天（ena 复审 P2）。
                end = day_end(renewal, self.clock)
                outbox = state.activation_outbox
                used = allowance_used_on_day(
                    timeline.intervals,
                    state.agency.records(),
                    lambda record: outbox.get(record.due_id).fired_at,
                    renewal=renewal,
                    end=end,
                )
                if used >= run_allowance:
                    raise AllowanceSpentToday(used, run_allowance)
                allowance, day_allowance = run_allowance - used, run_allowance
                day_start = end - timedelta(days=1)
            state.set_cognition(
                timeline.started(
                    log_length=len(state.agency),
                    sim=sim,
                    wall=self._wall(wall),
                    run_allowance=allowance,
                    renewal=renewal,
                    day_allowance=day_allowance,
                    day_start=day_start,
                )
            )

        self._ledger(change)
        if self._usage_breaker is not None:
            self._usage_breaker.operator_start()
        return self.cognition_status(wall)

    def stop_cognition(self, *, wall: Optional[datetime] = None) -> Dict:
        """操作员 Stop：从此刻起认知不可用。时间照走、作息照走。

        还没 Start、已经 Stop 时什么都不写。额度已用完、故障、世界上限时照样
        记一条：Stop 收回的是授权本身，带续额的授权不收回，下一个边界就会
        续满（COG-1 §4）。
        """
        wall = wall if wall is not None else utc_now()

        def change(state: SessionState) -> None:
            timeline = self._timeline(state)
            if timeline.current.causes & _STOP_IS_NOOP:
                return
            state.set_cognition(
                timeline.stopped(
                    log_length=len(state.agency), sim=self.clock, wall=self._wall(wall)
                )
            )

        self._ledger(change)
        return self.cognition_status(wall)

    def begin_fault(
        self, *, wall: Optional[datetime] = None, source: str = FAULT_CLOCK
    ) -> None:
        """一个来源进入故障（设计 §7.2）。按时钟生效；已经有别的来源在就只记名。"""
        with self._gate:
            if not self._fault_sources - {source}:
                self._ledger(
                    lambda state: state.set_cognition(
                        self._timeline(state).fault_began(
                            log_length=len(state.agency), sim=self.clock, wall=self._wall(wall)
                        )
                    )
                )
            self._fault_sources.add(source)

    def clear_fault(
        self, *, wall: Optional[datetime] = None, source: str = FAULT_CLOCK
    ) -> None:
        """一个来源的故障解除；最后一个解除时才写时间线。

        补跑经过的故障时段触发的到期仍带 fault（backlog）。
        """
        wall = wall if wall is not None else utc_now()
        with self._gate:
            if not self._fault_sources - {source}:
                self._ledger(
                    lambda state: state.set_cognition(
                        self._timeline(state).fault_cleared(
                            log_length=len(state.agency),
                            sim=self._anchor_minute(wall),
                            wall=self._wall(wall),
                        )
                    )
                )
            self._fault_sources.discard(source)

    def mark_wall_clock_behind(self, *, wall: Optional[datetime] = None) -> None:
        self._ledger(
            lambda state: state.set_cognition(
                self._timeline(state).wall_clock_behind(
                    log_length=len(state.agency), sim=self.clock, wall=self._wall(wall)
                )
            )
        )

    def mark_wall_clock_caught_up(self, *, wall: Optional[datetime] = None) -> None:
        wall = wall if wall is not None else utc_now()
        self._ledger(
            lambda state: state.set_cognition(
                self._timeline(state).wall_clock_caught_up(
                    log_length=len(state.agency),
                    sim=self._anchor_minute(wall),
                    wall=self._wall(wall),
                )
            )
        )

    def rebase_anchor(self, rate, *, wall: Optional[datetime] = None) -> None:
        """换倍率：新锚点从此刻的精确模拟时刻起算，时间不跳、不丢秒（设计 §2）。"""
        anchor = self._require_anchor()
        wall = wall if wall is not None else utc_now()
        self._ledger(lambda state: state.set_anchor(anchor.rebased(wall, rate)))

    def maintain_arrangement(
        self,
        action,
        character_id,
        *,
        definition=None,
        arrangement_id=None,
        expected_version=None,
        checkpoint=None
    ):
        """独立维护入口：采用、修订、撤销与排期共用提交闸门。"""
        published_error = None
        result = None
        with self._gate, self._state.maintenance_boundary():
            state = self._state
            with state.atomic_commit():
                if (
                    character_id not in state.characters
                    or character_id not in self.world.known_characters()
                ):
                    raise AutonomyError("安排目标不是住民")
                state.arrangements = state.arrangements.expire(
                    self.clock, state.catch_up_target or self.clock
                )
                aid = definition["id"] if definition is not None else arrangement_id
                old = state.arrangements.to_dict()["current"].get(aid)
                old_scheduled = (
                    state.arrangements.scheduled(old) if old is not None else None
                )
                state.arrangements = state.arrangements.operate(
                    action,
                    character_id,
                    self.clock,
                    definition,
                    arrangement_id,
                    expected_version,
                )
                if old_scheduled is not None:
                    self.scheduler._cancel_arrangement(old_scheduled.activation_id)
                entry = state.arrangements.to_dict()["current"][aid]
                scheduled = state.arrangements.scheduled(entry)
                if scheduled is not None:
                    self.scheduler._schedule_arrangement(scheduled)
                for due in self.agency.pending_due():
                    if due.due_id not in self._in_flight and state.arrangements.lapse(
                        due, self.clock, state.catch_up_target or self.clock
                    ):
                        closure = self.agency.closure_plan(due)
                        if closure is not None:
                            self.agency.commit(closure)
            if checkpoint is not None:
                try:
                    result = checkpoint()
                except BaseException as e:
                    # P12 的未耐久异常证明已经发布；其它异常由句柄的 revision 判据处理。
                    if getattr(e, "arrangement_published", False):
                        published_error = e
                    else:
                        raise
        if published_error is not None:
            raise published_error
        return result

    def decide_content(self, conflict_id: str, decision: str, *, wall: Optional[datetime] = None) -> None:
        """记一次项目所有者对内容冲突的决定（见 pns/models/content_ledger.py）。"""
        stamp = self._wall(wall)

        def change(state: SessionState) -> None:
            if state.content is None:
                raise AutonomyError("这个世界没有内容账本（不是正式世界）")
            try:
                state.set_content(state.content.decided(conflict_id, decision, wall=stamp))
            except ValueError as e:
                raise AutonomyError(str(e)) from e

        self._ledger(change)

    # ── WORLD-2：入住与地点扩展（设计 v3 §4.4） ──────────────────────────
    def _commit_world2(
        self,
        event,
        *,
        content_rhythms: Mapping,
        registry_revision: int,
        wall: Optional[datetime] = None,
    ) -> Dict:
        """在线性化闸门内提交一笔 WORLD-2 权威操作，并在同一边界发布新的作息导演。

        **只给世界的维护入口用**（C8 的入住服务）。`content_rhythms` 是本次打开
        世界所用的那份冻结内容快照里的作息表（全包，不只是已采用的）。

        `event` 可以是一条现成的 Event，也可以是 `build(state) -> Event`：后者在闸门
        之内、事务之前调用，入住窗口、室友、前身、种子、基准都对着那一刻的世界判
        （时钟在预检之后可能已经走了）。它抛出的异常原样上浮，什么都没改。

        跟时钟步、Agency 提交、内容决定走同一把闸门、同一个事务，所以与它们之间
        只有两种先后，没有交错。顺序：
          1. 运行时在跑（held / 已停的世界不能借入住解锁或重启）；
          2. 此刻的作息门齐（纯算，不记任何新提议）；
          3. 提交事件（状态、账本、排期都在事务里）；
          4. 入住：在当前导演上加这一个人，旧居民的表原样复用；
          5. 名单上每一个人都有已采用版本、内容定义、导演条目；
          6. 换上新导演。
        任何一步失败，事务回滚，导演从没换过。不改 held、start / stop、认知时间线。
        """
        stamp = self._wall(wall)
        with self._gate:
            self._require_running("WORLD-2 操作")
            state = self._state
            if self.in_transaction or state.transaction_is_mine:
                # 导演是事务管不到的运行期对象：嵌在别人的事务里，外层回滚时状态撤了、
                # 导演却已经换上。所以这笔操作必须自己就是最外层事务。
                raise AutonomyError("WORLD-2 操作必须是最外层事务，不能嵌在别的提交里")
            director = self._rhythm
            if not isinstance(event, Event):
                event = event(state)
            with self._committing():
                with state.atomic_commit():
                    if state.content is None:
                        raise AutonomyError("WORLD-2 操作只用于带内容账本的正式世界")
                    _, gate = evaluate_rhythm_gate(
                        state.content,
                        content_rhythms,
                        registry_revision=registry_revision,
                        wall=stamp,
                    )
                    if not gate.complete:
                        raise AutonomyError(
                            "作息门未齐（"
                            + "、".join(f"{s.character_id}:{s.reason}" for s in gate.blocked())
                            + "），不能做 WORLD-2 操作"
                        )
                    projection = commit_authority_event(state, event)
                    if event.type is EventType.WORLD_RESIDENT_ADMITTED:
                        character_id = event.payload["character_id"]
                        rhythm = content_rhythms.get(character_id)
                        if director is None or rhythm is None:
                            raise AutonomyError(
                                f"本次打开所用的内容里没有 '{character_id}' 的作息，不能入住"
                            )
                        director = director.with_resident(character_id, rhythm)
                    try:
                        check_roster_runnable(state, content_rhythms, director)
                    except FormalWorldError as e:
                        raise AutonomyError(str(e)) from None
                    # 最后一步：换上新导演。之后事务退出不会再失败（最外层、无出口校验），
                    # 所以"事件提交了"与"导演换上了"同时成立或同时不成立。
                    self._rhythm = director
            return projection

    def cognition_status(self, wall: Optional[datetime] = None) -> Optional[Dict]:
        """认知此刻可不可用、为什么，额度还剩多少；锚点换算出的此刻与时钟差多少。"""
        state = self._state
        timeline = state.cognition
        if timeline is None:
            return None
        current = timeline.current
        remaining = self._run_remaining(current)
        renews_at = current.renews_at
        report = {
            "available": current.available,
            "causes": sorted(cause.value for cause in current.causes),
            "interval": current.index,
            "run_allowance": current.run_allowance,
            "run_remaining": remaining,
            # 每个世界日的上限 N。同一世界日再 Start 过时，run_allowance 只是 N 剩下的一截。
            "day_allowance": current.daily_allowance,
            # 续额（COG-1）。renews_at 有值只说明额度到时候会续满；故障、世界上限
            # 还在的话，续满了也不能调用模型。
            "renewal": current.renewal,
            "renews_at": renews_at.isoformat() if renews_at is not None else None,
            "day_start": (
                current.allowance_from_sim.isoformat()
                if current.allowance_from_sim is not None
                else None
            ),
            "anchor": state.anchor.to_dict() if state.anchor is not None else None,
            "anchor_minute": None,
            "lag_minutes": None,
        }
        if state.anchor is not None:
            minute = state.anchor.minute_at(wall if wall is not None else utc_now())
            report["anchor_minute"] = minute.isoformat()
            report["lag_minutes"] = int((minute - self.clock).total_seconds() // 60)
        return report

    def _run_remaining(self, current) -> Optional[int]:
        """这份授权还剩几次；不限额时是 None。"""
        if current.run_allowance is None:
            return None
        used = sum(
            1
            for record in self._state.agency.records()[current.allowance_since_log :]
            if consumes_allowance(record)
        )
        return max(0, current.run_allowance - used)

    def _ledger(self, change) -> None:
        with self._gate:
            with self._committing():
                with self._state.atomic_commit():
                    change(self._state)

    def _timeline(self, state: SessionState) -> CognitionTimeline:
        if state.cognition is None:
            raise AutonomyError("这个世界没有认知时间线（不是持久世界）")
        return state.cognition

    def _require_anchor(self) -> ClockAnchor:
        anchor = self._state.anchor
        if anchor is None or self._state.cognition is None:
            raise AutonomyError("这个世界没有时钟锚点（不是按现实时间走的持久世界）")
        return anchor

    def _anchor_minute(self, wall: datetime) -> datetime:
        """按现实时间生效的转换的模拟分钟：锚点分钟，但不早于时钟。"""
        anchor = self._state.anchor
        if anchor is None:
            return self.clock
        return max(anchor.minute_at(wall), self.clock)

    @staticmethod
    def _wall(wall: Optional[datetime]) -> str:
        return (wall if wall is not None else utc_now()).isoformat()

    # ── 推进模拟时钟 ────────────────────────────────────────────────────
    def advance(self, minutes: int, *, max_results: Optional[int] = None) -> Dict:
        """把模拟时间往前推 minutes 分钟，**逐边界**推进并处理途中到期的一切。

        不会一步跳过去：作息边界、行程的每一跳、每一条到期激活都是一个时钟步，
        各自以自己的时刻提交（WORLD-1 设计 §3–§4）。一步跨过几段作息会把中间的
        上学、回家压成终点时刻，那是瞬移。
        """
        if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes <= 0:
            raise AutonomyError(f"minutes 必须是正整数，收到 {minutes!r}")
        with self._gate:
            self._require_running("推进模拟时钟")
            target = self.world.clock + timedelta(minutes=minutes)
        return self._advance_until(target, max_results=max_results)

    def advance_to_next_due(self) -> Optional[Dict]:
        """推进到下一条排期到期的那一刻；队列为空就返回 None，不动时钟。"""
        with self._gate:
            self._require_running("推进模拟时钟")
            due_at = self._scheduler.next_due_at()
            if due_at is None:
                return None
            target = _ceil_minute(due_at)
        return self._advance_until(target)

    def _advance_until(
        self,
        target: datetime,
        *,
        max_results: Optional[int] = None,
        max_steps: Optional[int] = None,
        keep_going=None,
    ) -> Dict:
        """一个时钟步接一个时钟步，推进到 target。每步之后处理本步可用的到期资格。

        时钟步本身是原子的（见 `_clock_step_locked`）；步与步之间 checkpoint、
        close、stop 都可以插进来，插进来之后看到的是一个完整的边界。停机之后不再
        开新的一步。

        投递箱里还有待处理的到期资格时，**不开下一步**（设计 §5.2）：到期问的是
        它触发那一刻的世界，时钟、作息、位置先走过去，它再被处理就是在回答一个
        更晚的世界。额度（`max_results`）用完、可重试失败、别的线程正拿着——
        无论哪种原因没处理完，时钟都停在这一刻，等下一次调用先把它们处理掉。
        """
        with self._gate, self._state.atomic_commit():
            old_target = self._state.catch_up_target
            if old_target is not None and target < old_target:
                raise AutonomyError("不能缩小未完成补跑目标")
            if self._state.arrangements.sequence or old_target is not None:
                self._state.register_catch_up_target(target)
            self._state.arrangements = self._state.arrangements.expire(self.clock, target)
        checkpoint = getattr(self, "_target_checkpoint", None)
        if checkpoint is not None and self._state.arrangements.sequence:
            checkpoint()
        from_clock = self.world.clock
        due_ids: List[str] = []
        rhythm_events: List[str] = []
        results: List[Dict] = []
        remaining = max_results
        steps = 0

        def process(tick=None) -> None:
            nonlocal remaining
            if tick is None:
                batch = [r.to_dict() for r in self.process_pending(max_results=remaining)]
            elif remaining is None:
                # 保留既有的 `_tick_report(tick)` 调用形状：生命周期并发测试会替换
                # 这条内部缝来精确停在"推进后、处理前"。
                batch = self._tick_report(tick)["results"]
            else:
                batch = self._tick_report(tick, max_results=remaining)["results"]
            if remaining is not None:
                remaining = max(0, remaining - len(batch))
            results.extend(batch)

        # 上一次调用留下的（额度用完、可重试失败、恢复前就待处理的）先处理。
        if self._agency.pending_due():
            process()
        while True:
            with self._gate:
                if (
                    not self._running
                    or self.world.clock >= target
                    or self._agency.pending_due()
                    or (max_steps is not None and steps >= max_steps)
                    or (keep_going is not None and not keep_going())
                ):
                    break
                self._lend_to_replies(target)
                tick, transitions = self._clock_step_locked(target)
                steps += 1
            due_ids.extend(tick.due_ids)
            rhythm_events.extend(record["event_id"] for record in transitions)
            process(tick)
        to_clock = self.world.clock
        with self._gate, self._state.atomic_commit():
            if (
                to_clock == target
                and self._state.catch_up_target == target
                and not self._agency.pending_due()
            ):
                self._state.complete_catch_up_target()
        return {
            "from_clock": from_clock.isoformat(),
            "to_clock": to_clock.isoformat(),
            "minutes": int((to_clock - from_clock).total_seconds() // 60),
            "due_ids": due_ids,
            "rhythm_events": rhythm_events,
            "results": results,
        }

    def advance_to_anchor(
        self,
        wall: Optional[datetime] = None,
        *,
        max_steps: Optional[int] = None,
        keep_going=None,
    ) -> Dict:
        """把世界往锚点换算出的此刻推（时钟 worker 的一轮）。

        先处理遗留的到期，再一步一步走向 `floor(anchor_now)`；`max_steps` 让
        调用方把一次长补跑切成几段；`keep_going` 在每一步之前问一次，返回假就
        停在当前边界。锚点落后于时钟
        （现实时钟被往回拨）时不倒退、不前进。
        """
        anchor = self._require_anchor()
        target = anchor.minute_at(wall if wall is not None else utc_now())
        with self._gate:
            self._require_running("推进模拟时钟")
        if target <= self.world.clock:
            # 不走，但遗留的到期照样要处理：它们不需要时间前进。
            target = self.world.clock
        return self._advance_until(target, max_steps=max_steps, keep_going=keep_going)

    def _clock_step_locked(self, target: datetime):
        """一个时钟步。调用方持着闸门。

        推进到 min(下一个作息/行程边界, 下一条到期, target)，并在**同一个事务**里
        完成这一刻的全部确定性后果：时钟与时间事件、作息与行程、频道进出、以及
        此刻认知不可用的到期资格的收尾。任何一步失败整步回滚；checkpoint 与
        close 走同一把闸门和会话边界，只可能看到步前或步后（设计 §3.1）。

        世界拨到"安静的分钟不记"时（存档增长设计 §3），落点既不是到期也不是
        作息边界的一步先按安静的一步走：只推时钟、不写时间事件。作息若仍在这
        一刻交出了事件（它本该在 next_boundary_after 里声明），这一步不算安静：
        整步回滚，按记录模式重走一遍。宁可多记一条，也不让时钟卡住。
        """
        if self._quiet_time_skipped():
            try:
                return self._clock_step_once(target, quiet=True)
            except _NotQuiet:
                pass
        return self._clock_step_once(target, quiet=False)

    def _quiet_time_skipped(self) -> bool:
        policy = self._state.time_events
        return policy is not None and policy.current is QuietTime.SKIP

    def _owns_clock_step(self) -> bool:
        """本线程此刻是不是正在走协调器的时钟步。

        调度器凭它判断一次推进是不是来自同一份"到期 + 作息边界"的计划：挂着作息
        的世界，时间从别处往前推会跳过作息、行程、频道的确定性后果（全量审查 R2-F2）。
        """
        return self._clock_step_thread == threading.get_ident()

    def _clock_step_once(self, target: datetime, *, quiet: bool):
        self._clock_step_thread = threading.get_ident()
        try:
            return self._clock_step_body(target, quiet=quiet)
        finally:
            self._clock_step_thread = None

    def _clock_step_body(self, target: datetime, *, quiet: bool):
        state = self._state
        with self._committing():
            with state.atomic_commit():
                clock = self.world.clock
                self._renew_allowance_locked(clock)
                candidates = [target]
                due_at = self._scheduler.next_due_at()
                boundaries = set()
                if due_at is not None:
                    candidates.append(_ceil_minute(due_at))
                    boundaries.add(_ceil_minute(due_at))
                if self._rhythm is not None:
                    boundary = self._rhythm.next_boundary_after(
                        self.world,
                        state.events,
                        dispositions=state.rhythm_dispositions,
                    )
                    if boundary is not None:
                        candidates.append(boundary)
                        boundaries.add(boundary)
                # 续额边界也是落点：补跑跨两天就落两次、续两次。它不进 boundaries ——
                # 续额是运维记录，不为它写时间事件，安静的一步照样安静。
                renews_at = self._renews_at()
                if renews_at is not None:
                    candidates.append(renews_at)
                step_to = min(moment for moment in candidates if moment > clock)
                silent = quiet and step_to not in boundaries
                tick = (
                    self._scheduler._advance_quietly(step_to)
                    if silent
                    else self._scheduler.advance_to(step_to)
                )
                transitions = self._apply_rhythm_locked()
                if silent and transitions:
                    raise _NotQuiet()
                self._close_unavailable_dues(tick.due)
        return tick, transitions

    def _renews_at(self) -> Optional[datetime]:
        timeline = self._state.cognition
        return timeline.current.renews_at if timeline is not None else None

    def _renew_allowance_locked(self, clock: datetime) -> None:
        """离开续额边界的那一步开头续额（COG-1 §1）。调用方在时钟步事务里。

        边界 b 上触发的到期属于前一天：它们全部收尾之后时钟才会离开 b，所以续额
        排在那一分钟的所有结局之后，一个额度账户就够。
        """
        renews_at = self._renews_at()
        if renews_at is None or renews_at > clock:
            return
        if renews_at != clock:
            # 每个边界都是落点，时钟不可能越过它而没续额。走到这里是有人绕过了
            # 时钟步推进时间。
            raise AutonomyError(
                f"时钟 {clock.isoformat()} 越过了续额边界 {renews_at.isoformat()}"
            )
        pending = self._state.activation_outbox.pending()
        if pending:
            raise AutonomyError(
                "续额边界上还有到期资格没有结局："
                + ", ".join(due.due_id for due in pending)
            )
        state = self._state
        state.set_cognition(
            state.cognition.allowance_renewed(
                log_length=len(state.agency), sim=clock, wall=self._wall(None)
            )
        )

    # ── 安静的分钟（存档增长设计 §3）───────────────────────────────────
    def set_quiet_time_events(
        self, record: bool, *, wall: Optional[datetime] = None
    ) -> Dict:
        """拨"记录安静的分钟"。只影响之后：已经写下的时间事件一条都不动。

        拨动与策略记录在同一个事务里，from_sim 是此刻的世界时钟（闸门内，
        与时钟步全序）。值与当前相同不是拨动，不记，changed=False。
        """
        if not isinstance(record, bool):
            raise AutonomyError("record 必须是布尔值")
        value = QuietTime.RECORD if record else QuietTime.SKIP
        stamp = self._wall(wall)
        changed = []

        def change(state: SessionState) -> None:
            # 在闸门里再问一次：检查和拨动之间可能有人停了运行时。
            self._require_running("拨安静分钟的开关")
            policy = state.time_events
            if policy is None:
                raise AutonomyError("这个会话没有时间事件策略（没有世界状态）")
            if policy.current is value:
                return
            state.set_time_events(policy.flipped(value, sim=self.clock, wall=stamp))
            changed.append(True)

        with self._gate:
            self._require_running("拨安静分钟的开关")
        self._ledger(change)
        return dict(self.quiet_time_status(), changed=bool(changed))

    def quiet_time_status(self) -> Dict:
        return quiet_time_report(self._state.time_events)

    def _close_unavailable_dues(self, dues) -> None:
        """本步触发、此刻认知不可用的到期资格，当场以 REJECTED_UNAVAILABLE 收尾。"""
        if self._state.cognition is None:
            return
        for due in dues:
            if self._state.arrangements.lapse(due, self.clock, self._state.catch_up_target or self.clock):
                closure = self._agency.closure_plan(due)
                if closure is not None:
                    self._agency.commit(closure)
                    continue
            if self._agency.unavailable_causes_for(due):
                self._agency._close_unavailable(due)

    def _tick_report(self, tick, *, max_results: Optional[int] = None) -> Dict:
        # 作息已经在时钟步里对齐过了：生成与判分读的是"这个角色此刻在做什么"，
        # 时间走过一道作息边界之后，那个答案在这一轮生成之前就已经是新的。
        results = self.process_pending(max_results=max_results)
        return {
            "from_clock": tick.from_clock.isoformat(),
            "to_clock": tick.to_clock.isoformat(),
            "minutes": tick.minutes,
            "due_ids": list(tick.due_ids),
            "results": [result.to_dict() for result in results],
        }

    def _require_running(self, what: str) -> None:
        if not self._running:
            raise AutonomyError(
                f"自主运行时{'还没启动' if not self._started else '已经停止'}，"
                f"不能{what}"
            )

    # ── 各步骤的结局构造 ────────────────────────────────────────────────
    def _audit_request(self, plan: ProposalPlan) -> AuditRequest:
        proposal = plan.proposal
        if plan.grounded_evidence is not None:
            recent_lines = list(plan.grounded_evidence.recent_lines)
        else:
            recent_lines = []
            for observation in self._state.observations.for_character(
                proposal.character_id
            ):
                line = observation.render_line()
                if line is not None:
                    recent_lines.append(line)
        actor = proposal.character_id
        location_id = self.world.location_of(actor)
        channels = tuple(self.world.channels_for(actor))
        co_located = tuple(
            character_id
            for character_id in (
                self.world.characters_at(location_id) if location_id else ()
            )
            if character_id != actor
        )
        channel_peers = tuple(
            sorted(
                {
                    character_id
                    for channel_id in channels
                    for character_id in self.world.channel_participants(channel_id)
                    if character_id != actor and character_id not in co_located
                }
            )
        )
        upcoming = upcoming_routine(self._rhythm_for(actor), plan.proposed_at)
        situation_facts = (
            f"模拟时间：{plan.proposed_at.isoformat(timespec='minutes')}",
            # 跟生成看到的是同一句：否则一句"圣诞快乐"会被当成没有依据的补写。
            f"日历：{describe_today(plan.proposed_at, actor, own='本人')}",
            f"自己的 location_id：{location_id or 'unknown'}",
            f"自己的当前活动：{self.world.activity_of(actor).kind.value}",
            # FIX-62：生成时看得到"接下来按习惯要做什么"，判分也要看得到，
            # 否则一句"一会儿线上见"会被当成没有依据的日程。
            (
                f"作息里即将开始的下一段：{upcoming.at.isoformat(timespec='minutes')} 起"
                f" {upcoming.activity}"
                f"（location_id：{upcoming.location_id or 'none'}，"
                f"channel_id：{upcoming.channel_id or 'none'}）"
                if upcoming is not None
                else "作息里即将开始的下一段：none"
            ),
            f"自己加入的 channel_id：{', '.join(channels) if channels else 'none'}",
            f"与自己同处一地的角色 ID：{', '.join(co_located) if co_located else 'none'}",
            f"仅与自己同在线频道、并非同处一地的角色 ID："
            f"{', '.join(channel_peers) if channel_peers else 'none'}",
        )
        return AuditRequest(
            character_id=proposal.character_id,
            proposal_id=proposal.proposal_id,
            payload=proposal.event_payload(),
            action_id=proposal.action_id,
            target_id=proposal.target_id,
            now=plan.proposed_at,
            recent_lines=tuple(recent_lines[-_AUDIT_RECENT_LINES:]),
            task_instructions=DIALOGUE_OUTPUT_RULES,
            situation_facts=situation_facts,
            grounded_evidence=plan.grounded_evidence,
        )

    def _rhythm_for(self, character_id: str):
        """这个角色的作息表（内容作者写的），没有就是 None。"""
        return (
            self._rhythm.rhythm_for(character_id)
            if self._rhythm is not None
            else None
        )

    @staticmethod
    def _retryable_policy_failure(plan: ProposalPlan) -> Optional[str]:
        """这次提案是不是一次"值得再来一次"的失败；不是就返回 None。

        判断只看引擎写进审计细节的那两个字段，不看异常类型 —— 异常早就被
        引擎吞掉并变成了一条结论，而结论才是会被记进存档的东西。
        """
        if plan.verdict is not AgencyOutcome.REJECTED_POLICY_ERROR:
            return None
        if not plan.detail.get("retryable"):
            return None
        return str(plan.detail.get("error", "policy error"))

    def _audit_failure(
        self,
        due: ActivationDue,
        plan: ProposalPlan,
        attempt: int,
        retryable: bool,
        error: str,
    ) -> ActivationResult:
        """判分没能给出结果。**绝不**退化成"那就当它通过吧"。"""
        if retryable and not self._retry.exhausted(attempt):
            return self._retry_result(due, plan.character_id, attempt, error)
        refused = plan.refused(
            AgencyOutcome.REJECTED_POLICY_ERROR,
            reason="audit_unavailable",
            error=error,
            retryable=bool(retryable),
            **(
                {"retry_budget_exhausted": True, "attempts": attempt}
                if retryable
                else {}
            ),
        )
        # 判分没发生过，所以这不是"被拒"——什么都没被判。结局是失败，
        # 而耐久记录说明了是哪一种失败。
        return self._commit(due, refused, attempt, as_failure=True)

    def _commit(
        self,
        due: ActivationDue,
        plan: ProposalPlan,
        attempt: int,
        *,
        as_failure: bool = False,
    ) -> ActivationResult:
        """一次处理的全部权威写入，落在一个事务里。

        `as_failure` 把结局码从"评估过，结论是不行"改成"这次处理失败了，
        而且没救了"。两者的**耐久记录是同一条** REJECTED_POLICY_ERROR ——
        Agency 那套结论词汇里没有"重试用完了"这一档，也不该有：那是编排层
        的概念，不是"这个角色选择了什么"的概念。区分留在结局码里，理由留在
        detail 里（retry_budget_exhausted / audit_unavailable）。

        Agency 的提交本身已经是一个事务（事件 + 曝光 + 观察 + 审计 + 交接
        确认）。记忆编码套在**同一个**外层事务里，所以"事件提交了但记忆没写
        成"这种半截世界不存在：编码失败，事件、观察、曝光判定、审计记录、
        交接确认一起回滚，到期记录仍然待处理。

        许可判断（"现在还准写吗"）和写入本身在**同一次持锁**里完成。分成两步
        的话，两者之间的那一瞬间就是一个停机竞态：stop() 已经返回，而一条在它
        之前就查过 _running 的提案照样落了地。
        """
        with self._gate:
            if not self._running:
                # 闸门关了。这是提交路径上**唯一**权威的那次判断 —— 前面几处
                # 检查都只是提前放手，省掉白跑的慢调用。
                return self._stopped_result(due, attempt=attempt - 1)
            return self._commit_admitted(due, plan, attempt, as_failure=as_failure)

    def _commit_admitted(
        self,
        due: ActivationDue,
        plan: ProposalPlan,
        attempt: int,
        *,
        as_failure: bool = False,
    ) -> ActivationResult:
        """已经拿到许可、并且正持着闸门的那次写入。"""
        with self._committing():
            return self._commit_transaction(due, plan, attempt, as_failure=as_failure)

    def _commit_transaction(
        self,
        due: ActivationDue,
        plan: ProposalPlan,
        attempt: int,
        *,
        as_failure: bool = False,
    ) -> ActivationResult:
        state = self._state
        try:
            with state.atomic_commit():
                claimed_browse = state.claimed_browse_wake.get(due.character_id)
                prev_consumed = state.consumed_browse_obs_index.get(due.character_id, -1)
                browse_to_encode = ()
                if claimed_browse is not None and claimed_browse[1] == due.due_id:
                    claimed_idx = claimed_browse[0]
                    all_obs = state.observations.observations()
                    browse_to_encode = tuple(
                        all_obs[i]
                        for i in range(prev_consumed + 1, claimed_idx + 1)
                        if all_obs[i].observer_id == due.character_id
                        and all_obs[i].perceived.get("type") == "picshare.browsed"
                    )
                record = self._agency.commit(plan)
                encoded = 0
                if browse_to_encode:
                    browse_decisions = self._memory.encode(browse_to_encode)
                    encoded += sum(
                        1 for decision in browse_decisions if decision.outcome.encoded
                    )
                if record.outcome.acted and record.event_id is not None:
                    decisions = self._memory.encode(
                        state.observations.for_event(record.event_id)
                    )
                    encoded += sum(
                        1 for decision in decisions if decision.outcome.encoded
                    )
        except AgencyEngineError:
            # 交接的前提就不成立（这条到期不是本会话的、已经处理过了）。
            # 那不是一次可以重试的失败，也不该被吞掉。
            raise
        except BaseException as e:
            # 提交事务被打断。世界已经回到处理之前的样子，到期记录仍然待
            # 处理。这一档天然可重试 —— 但仍然受预算约束。
            return self._commit_failure(due, plan, attempt, e)

        with self._gate:
            self._attempts.pop(due.due_id, None)
        return ActivationResult(
            due_id=due.due_id,
            character_id=record.character_id,
            outcome=(
                ActivationOutcome.FAILED_TERMINAL
                if as_failure
                else outcome_for(record.outcome)
            ),
            attempt=attempt,
            at=record.decided_at,
            agency_outcome=record.outcome,
            event_id=record.event_id,
            memories=encoded,
            detail={"policy": record.policy, **_plain(record.detail)},
        )

    def _commit_failure(
        self, due: ActivationDue, plan: ProposalPlan, attempt: int, error: BaseException
    ) -> ActivationResult:
        message = f"{type(error).__name__}: {error}"
        if not self._retry.exhausted(attempt):
            return self._retry_result(due, plan.character_id, attempt, message)
        # 预算用完了，而且失败的正是提交路径本身。再试一次**最小**的那条：
        # 一条不产出事件、不碰记忆的终局失败记录。它成了，这条到期就有了
        # 耐久的交代；它也没成，那就如实报告"卡住了"，绝不静默丢弃。
        closed = free_closure_kind(plan) is not None
        if closed:
            # 免费收尾（前置门、失效回话、角色已不在）本来就是最小的那条，而且
            # 这一刻没有发生认知：终局失败记录（计费）会把没发生的认知记成发生
            # 过。所以最小出口是在闸门里重签一份免费收尾再提交一次；条件已经变了
            # 就交回待处理，下次按新的条件判。
            minimal = self._agency.closure_plan(due)
            if minimal is None:
                return self._retry_result(due, plan.character_id, attempt, message)
        else:
            minimal = plan.refused(
                AgencyOutcome.REJECTED_POLICY_ERROR,
                reason="commit_failed",
                error=message,
                retry_budget_exhausted=True,
                attempts=attempt,
            )
        try:
            with self._state.atomic_commit():
                if not closed:
                    # 非免费收尾的终局回退（如记忆编码耗尽重试）：只释放到期租约、
                    # 不推进 consumed_browse_obs_index，防止未编码的浏览传闻被永久吞掉。
                    existing = self._state.claimed_browse_wake.get(due.character_id)
                    if existing is not None and existing[1] == due.due_id:
                        self._state.claimed_browse_wake.pop(due.character_id, None)
                record = self._agency.commit(minimal)
        except AgencyEngineError:
            raise
        except BaseException as second:
            with self._gate:
                self._attempts[due.due_id] = attempt
            # 连最小的那条也没写成：没有记录、没有确认，到期仍待处理。对外就必须
            # 说"还没完"，不能报一个 terminal 的结局让调用方停止重试。
            return ActivationResult(
                due_id=due.due_id,
                character_id=plan.character_id,
                outcome=ActivationOutcome.FAILED_RETRYABLE,
                attempt=attempt,
                at=self.clock,
                detail={
                    "reason": "stuck",
                    "error": message,
                    "recording_error": f"{type(second).__name__}: {second}",
                    "still_pending": True,
                },
            )
        with self._gate:
            self._attempts.pop(due.due_id, None)
        return ActivationResult(
            due_id=due.due_id,
            character_id=record.character_id,
            outcome=(
                outcome_for(record.outcome) if closed else ActivationOutcome.FAILED_TERMINAL
            ),
            attempt=attempt,
            at=record.decided_at,
            agency_outcome=record.outcome,
            detail={
                "policy": record.policy,
                **_plain(record.detail),
                **(
                    {"after_commit_failure": message, "attempts": attempt}
                    if closed
                    else {}
                ),
            },
        )

    def _retry_result(
        self, due: ActivationDue, character_id: str, attempt: int, error: str
    ) -> ActivationResult:
        """一次可重试的失败：什么都没提交，到期记录仍然待处理。"""
        with self._gate:
            self._attempts[due.due_id] = attempt
        return ActivationResult(
            due_id=due.due_id,
            character_id=character_id or due.character_id or "",
            outcome=ActivationOutcome.FAILED_RETRYABLE,
            attempt=attempt,
            at=self.clock,
            detail={
                "error": error,
                "attempts": attempt,
                "max_attempts": self._retry.max_attempts,
                "still_pending": True,
            },
        )

    def _stopped_result(self, due: ActivationDue, *, attempt: int) -> ActivationResult:
        return ActivationResult(
            due_id=due.due_id,
            character_id=due.character_id or "",
            outcome=ActivationOutcome.STOPPED,
            attempt=max(attempt, 0),
            at=self.clock,
            detail={
                "reason": self._stop_reason or "not_started",
                "still_pending": True,
            },
        )

    def _waiting_result(self, due: ActivationDue, *, attempt: int) -> ActivationResult:
        return ActivationResult(
            due_id=due.due_id,
            character_id=due.character_id or "",
            outcome=ActivationOutcome.FAILED_RETRYABLE,
            attempt=max(attempt, 0),
            at=self.clock,
            detail={"reason": "usage_probe_in_flight", "still_pending": True},
        )

    def _record(self, result: ActivationResult) -> ActivationResult:
        with self._gate:
            self._results.append(result)
        return result

    # ── 服务 API（给 WEB-1 用的最小面） ─────────────────────────────────
    def status(self) -> Dict:
        """运行时此刻的样子。**一致快照**，而且每次返回全新的结构。

        整份在一次持锁里读出来，所以里面几个字段互相自洽 —— 不会出现"跨着
        一次 stop 读到一半"拼出来的那种 running=True 却已经停了的画面。
        代价是它会被一次进行中的提交挡住；要瞬时读取就用 running 属性。
        """
        with self._gate:
            return self._status_locked()

    def _status_locked(self) -> Dict:
        state = self._state
        log = state.agency
        return {
            "session_id": self.session_id,
            "name": self._name,
            "started": self._started,
            "running": self._running,
            # stop_requested 与 running 可以同时为 True：那就是"事务里登记了
            # 停机、还没生效"这个中间态，stopping 把它单独点出来。
            "stop_requested": self._stop_reason is not None,
            "stopping": self._stop_reason is not None and self._running,
            "stop_reason": self._stop_reason,
            "clock": self.clock.isoformat(),
            "scheduled": len(state.activations),
            "next_due_at": (
                self._scheduler.next_due_at().isoformat()
                if self._scheduler.next_due_at() is not None
                else None
            ),
            "pending_due_ids": [due.due_id for due in self._agency.pending_due()],
            "committed_actions": log.committed_actions(),
            "events": len(state.events),
            "memories": len(state.memories),
            "retry": self._retry.to_dict(),
            # 哪些角色带着作息表。只报 ID，不报表本身：作息表是内容，操作面
            # 要回答的是"这个世界的作息由谁在管"。
            "rhythm_characters": (
                list(self._rhythm.characters()) if self._rhythm is not None else []
            ),
            "in_flight_due_ids": sorted(self._in_flight),
            "outcomes": {
                outcome.value: sum(
                    1 for result in self._results if result.outcome is outcome
                )
                for outcome in ActivationOutcome
            },
            "agency_outcomes": {
                outcome.value: len(log.for_outcome(outcome))
                for outcome in AgencyOutcome
            },
        }

    def positions(self) -> Dict:
        """每个角色此刻在哪、挂着哪些频道、什么状态。

        每次重新从权威世界状态投影，交出去的是新的可变结构 —— 调用方改它
        影响不到世界（有测试盯着这一条）。
        """
        world = self.world
        return {
            character_id: {
                "location_id": world.location_of(character_id),
                "channels": list(world.channels_for(character_id)),
                "availability": world.availability_of(character_id).value,
            }
            for character_id in world.known_characters()
        }

    def recent_outcomes(self, limit: int = _RECENT) -> List[Dict]:
        """最近几条处理结果。

        它是**报告**，不是权威存储：权威的那份在 Agency 日志和投递箱里，
        而且跟着会话存档走。这个列表活在进程里，重启就没了 —— 但重启之后
        真正要接着处理的东西（还没被确认的到期记录）一条不少。
        """
        limit = self._require_limit(limit)
        with self._gate:
            recent = self._results[-limit:]
        return [result.to_dict() for result in recent]

    def recent_events(self, limit: int = _RECENT) -> List[Dict]:
        """世界历史里最近几条事件的投影（含系统侧 provenance）。

        这是**系统视角**的调试通道，跟角色上下文是两回事：它读的是全知的
        事件历史，所以任何渲染角色提示词的路径都不许读它。
        """
        limit = self._require_limit(limit)
        store = self._state.events
        return [
            {"sequence": store.sequence_of(event.event_id), **event.to_dict()}
            for event in store.events()[-limit:]
        ]

    @staticmethod
    def _require_limit(limit) -> int:
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise AutonomyError(f"limit 必须是整数，收到 {limit!r}")
        if limit <= 0:
            raise AutonomyError(f"limit 必须大于 0，收到 {limit}")
        return limit

    def debug_projection(self) -> Dict:
        """只读的编排状态投影（JSON 安全），供测试和调试 UI 读。"""
        return {
            **self.status(),
            "positions": self.positions(),
            "recent_outcomes": self.recent_outcomes(),
        }


def _plain(value):
    """把只读视图复制成普通可变结构 —— 交出去的东西不能是内部引用。"""
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


__all__ = ["AutonomousRuntime", "AutonomyError"]


def _ceil_minute(moment: datetime) -> datetime:
    """不早于 moment 的第一个整分钟。调度器只接受整分钟推进。"""
    floored = moment.replace(second=0, microsecond=0)
    return floored if floored == moment else floored + timedelta(minutes=1)
