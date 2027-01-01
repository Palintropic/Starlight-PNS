# pns/runtime/autonomy/context.py — 交给生成层的、角色作用域的输入
#
# 这一层唯一的职责跟 Agency 的上下文构造器完全一样：**收窄**。区别只在收窄
# 之后交给谁 —— 那边交给"要不要动"的判断，这边交给"说什么"的生成。两者的
# 危险面也一样：一个能看见全知数据的生成上下文，会让角色说出它不可能知道
# 的事，而且这种泄漏在输出里往往看不出来。
#
# 所以这个模块刻意只接受两样东西：一份**已经收窄过的** AgencyContext，和
# 这个角色**自己的**召回结果渲染成的那几行。它不接受 SessionState，也就没有
# 任何路径能读到：
#
#   事件历史       全知的客观世界历史，含 payload 与 provenance。角色感知得到
#                  的部分已经在它自己的观察里了。
#   曝光判定日志   含拒绝理由。"这个角色不知道某件事"必须包含"它也不知道自己
#                  被拒绝过"。
#   记忆存储       别人的记忆。召回服务在调用点就收窄成 for_owner(...)，那一行
#                  在协调器里，是显式的、可以一眼审查完的。
#
# 有 AST 测试盯着这个模块不出现 `.events` / `.exposures` / `.memories` /
# `.agency` / `.turns` 的属性访问，也不出现 SessionState 这个名字 ——
# 不是"现在没有"，是"以后也不许有"。
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from pns.models.arrangement import ARRANGEMENT_PREFIX
from pns.models.action import ActionId, LegalAction
from pns.models.cognition import REPLY_ACTIVATION_PREFIX
from pns.models.frozen import freeze_json_value, thaw_json_value
from pns.models.observation import Observation
from pns.models.picshare import PicshareError, decode_reply_target


class GenerationContextError(ValueError):
    """无法为这个角色构造生成上下文（观察串了台、动作对不上、提示越界等）。"""


# 生成与 Router 共用同一份直接要求，避免“生成被要求 A，判分却不知道 A”。
DIALOGUE_OUTPUT_RULES = (
    "使用自然的简体中文；除非当前上下文明确要求，不要整句切换成日语或其他语言。",
    "不要把当前上下文未提供的具体日程、约定或已经发生的事情当作事实。",
    "角色平时可能做某件事，不等于此刻正在做；当前上下文没有明确提供活动时，"
    "不要自行声称正在画画、作曲、剪辑、工作或进行其他具体活动。",
    "判分时，角色设定上合理或常见不算上下文证据：台词若把角色视角事实与最近"
    "对话都未提供的具体当前活动、过去事件或完成状态说成事实，"
    "unsupported_invention 必须达到拒绝阈值；明确的疑问或猜测不算事实断言。",
)


# 到期资格的 payload 里，**唯一**一个角色看得见的键。默认全部不可见：排期
# payload 是调度侧与内容侧的簿记（这条排期为什么存在、它属于哪套作息、下游
# 该怎么处理），把它整份交给模型，等于让内容作者写给系统看的话变成角色的
# 内心独白。想让某句话进模型，就显式放进 cue —— 白名单，一个键，可以一眼
# 审查完。
CHARACTER_VISIBLE_PAYLOAD_KEYS = ("cue",)

# 那句提示的长度上限。它是人写的内容，不是模型输出，但它同样会原样进提示词，
# 所以同样要有上限。超了**拒绝**而不是截断：一句被砍掉一半的提示会让角色
# 按半个指令行动，而那比响亮失败难查得多。
MAX_CUE_CHARS = 200


@dataclass(frozen=True)
class ActivationCue:
    """一条到期资格在**角色眼里**的样子。

    角色不知道自己有一张排期表。所以这里没有 due_id、没有 activation_id、
    没有队列登记号、没有"跨过了几次"、没有"下一次什么时候"——那些是调度器
    的簿记，跟"这一刻我想说什么"没有任何关系，而且每一样都是以后被顺手写进
    提示词的东西。

    留下的只有三样：这是哪一类激活（系统闭集，不是内容）、发生在哪一刻、
    以及内容作者**显式声明**为角色可见的那一句提示。
    """

    kind: str
    at: datetime
    cue: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or not self.kind:
            raise GenerationContextError("kind 必须是非空字符串")
        if not isinstance(self.at, datetime):
            raise GenerationContextError("at 必须是 datetime（模拟时钟时间）")
        if self.cue is not None and not isinstance(self.cue, str):
            raise GenerationContextError("cue 必须是字符串或 None")

    @classmethod
    def from_due(cls, due) -> "ActivationCue":
        """把一条到期记录收窄成角色看得见的那一点点。

        这是**唯一**一处把 ActivationDue 变成角色可见数据的地方，所以"排期
        payload 默认不可见"这件事有且只有一个执行点。新增一个可见键，必须
        改这里的白名单 —— 而不是在别处多传一个字段。
        """
        payload = getattr(due, "payload", None)
        cue = None
        if isinstance(payload, Mapping):
            raw = payload.get("cue")
            if raw is not None:
                if not isinstance(raw, str):
                    raise GenerationContextError(
                        f"排期提示 cue 必须是字符串，收到 {type(raw).__name__}"
                    )
                cue = raw.strip() or None
                if cue is not None and len(cue) > MAX_CUE_CHARS:
                    raise GenerationContextError(
                        f"排期提示 cue 超过 {MAX_CUE_CHARS} 字（收到 {len(cue)}），"
                        "不接受截断"
                    )
        kind = getattr(due, "kind", None)
        return cls(
            kind=getattr(kind, "value", kind),
            at=getattr(due, "fired_at", None),
            cue=cue,
        )

    def to_dict(self) -> Dict:
        return {"kind": self.kind, "at": self.at.isoformat(), "cue": self.cue}


# 提示词里「【最近刷手机看到的】」传闻段落的条数上限（口吻单 §3.3：1-2 条，越旧越先淡出）。
MAX_PICSHARE_RUMOR_LINES = 2


@dataclass(frozen=True)
class GroundedEvidenceSnapshot:
    """生成前冻结的证据快照，供生成层与 Router 判分直接复用（WORLD-3 S2 §7.3）。

    全部字段仅含公开展示名（display_handle）、生成前已冻结的近期对话行与已投影的回忆行，
    绝不包含发帖者 actor_id 或内部 source_event_id。
    """

    rumor_lines: Tuple[str, ...] = ()
    picshare_target_snapshot: Optional[Mapping] = None
    recalled_memories: Tuple[str, ...] = ()
    recent_lines: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        set_(self, "rumor_lines", tuple(str(line) for line in self.rumor_lines))
        set_(self, "recalled_memories", tuple(str(line) for line in self.recalled_memories))
        set_(self, "recent_lines", tuple(str(line) for line in self.recent_lines))
        if self.picshare_target_snapshot is not None:
            if not isinstance(self.picshare_target_snapshot, Mapping):
                raise GenerationContextError("picshare_target_snapshot 必须是字典或 None")
            set_(
                self,
                "picshare_target_snapshot",
                freeze_json_value(
                    self.picshare_target_snapshot,
                    path="picshare_target_snapshot",
                    error=GenerationContextError,
                ),
            )

    def to_dict(self) -> Dict:
        return {
            "rumor_lines": list(self.rumor_lines),
            "picshare_target_snapshot": (
                thaw_json_value(self.picshare_target_snapshot)
                if self.picshare_target_snapshot is not None
                else None
            ),
            "recalled_memories": list(self.recalled_memories),
            "recent_lines": list(self.recent_lines),
        }


def _relative_time_phrase(then_iso: Optional[str], now: datetime) -> str:
    if not isinstance(then_iso, str) or not then_iso:
        return "最近"
    try:
        then = datetime.fromisoformat(then_iso)
    except ValueError:
        return "最近"
    minutes = max(0, int((now - then).total_seconds() // 60))
    if minutes < 60:
        return "刚才"
    if minutes < 1440:
        return f"{minutes // 60} 小时前"
    days = minutes // 1440
    if days == 1:
        return "昨天"
    if days == 2:
        return "前天"
    return f"{days} 天前"


def extract_picshare_rumor_lines(
    observations: Sequence[Observation],
    now: datetime,
    *,
    limit: int = MAX_PICSHARE_RUMOR_LINES,
) -> Tuple[str, ...]:
    """从 picshare.browsed 观察里提取最多 limit 条最新传闻行（零 actor_id、零 event_id）。"""
    collected: List[str] = []
    for obs in reversed(observations):
        perceived = obs.perceived
        if perceived.get("type") != "picshare.browsed":
            continue
        when = _relative_time_phrase(obs.observed_at.isoformat(), now)
        for post in perceived.get("seen_posts") or ():
            if len(collected) >= limit:
                break
            handle = post.get("display_handle") or post.get("account_id") or "某账号"
            text = post.get("text") or ""
            collected.append(
                f"{when}刷 Picshare 时，看到 @{handle} 发了：「{text}」（只是网上看到的，没亲眼见过，也没问过本人）"
            )
        if len(collected) >= limit:
            break
        for upd in perceived.get("own_updates") or ():
            for reply in upd.get("new_replies") or ():
                if len(collected) >= limit:
                    break
                handle = reply.get("display_handle") or reply.get("account_id") or "某账号"
                text = reply.get("text") or ""
                collected.append(
                    f"{when}刷 Picshare 时，看到 @{handle} 在你动态下回复：「{text}」"
                )
            if len(collected) >= limit:
                break
        if len(collected) >= limit:
            break
    return tuple(collected)


@dataclass(frozen=True)
class GenerationContext:
    """一次"这个角色此刻说什么"所能依据的全部信息。

    跟 AgencyContext 一样是不可变的值对象：生成器拿到它之后不可能反过来改
    世界，也不可能把它留着下次再用（下次的世界不是这个世界）。
    """

    character_id: str
    # 到期资格的**角色可见投影**，不是那条到期记录本身。给全的话，生成器一句
    # `context.activation.payload` 就能读到整份排期簿记 —— 只把 to_dict()
    # 删干净是挡不住的，因为对象还在手上。
    activation: ActivationCue
    # 生成依据的那一刻模拟时钟。判分与提交都会拿它对一次。
    now: datetime
    # 要为哪一个动作写这句话。生成层不挑动作 —— 挑动作是 Agency 的事，
    # 这里只回答"那这句话是什么"。
    action_id: ActionId
    target_id: Optional[str] = None
    location_id: Optional[str] = None
    channel_ids: Tuple[str, ...] = ()
    availability: str = "available"
    activity: str = "unspecified"
    # 此刻这个角色感知得到的其他角色。
    perceived_characters: Tuple[str, ...] = ()
    co_located_characters: Tuple[str, ...] = ()
    channel_characters: Tuple[str, ...] = ()
    # 这个角色**自己的**观察，按感知顺序。
    observations: Tuple[Observation, ...] = ()
    # 这个角色**自己的**记忆此刻想起的那几行（已经过提示投影的白名单删减：
    # 没有记忆 ID、没有曝光理由码、没有显著度、没有 provenance）。
    recalled: Tuple[str, ...] = ()
    legal_actions: Tuple[LegalAction, ...] = ()
    observations_truncated: bool = False
    legal_actions_truncated: bool = False
    recall_truncated: bool = False
    arrangement_cues: Tuple[Mapping, ...] = ()
    # Agency 在裁剪观察之前派生的"刚才从这里离开的人"：(角色 ID, 时刻)。
    recent_departures: Tuple[Tuple[str, datetime], ...] = ()
    # 回复或点赞 Picshare 帖子时的公开目标快照（零 actor_id、零 source_event_id）。
    picshare_target_snapshot: Optional[Mapping] = None
    # 本次生成前冻结的证据快照，Router 判分直接复用。
    grounded_evidence: Optional[GroundedEvidenceSnapshot] = None
    # FIX-62：作息表里即将开始的下一段（UpcomingRoutine 或 None）。
    upcoming_routine: Optional[object] = None
    # FIX-62：observations 里哪几条（下标）是说话人标明的告别。用下标不用事件
    # ID：事件 ID 是系统侧身份，不进生成上下文。
    farewell_observations: Tuple[int, ...] = ()
    # 此刻这个地点断断续续聊到现在的这一场：(第一句的时刻, 一共几句)，没有就是 None。
    talk_here: Optional[Tuple[datetime, int]] = None
    # 这次是接别人刚说的那句，还是自己起头。只有这一个真假，不带是哪条排期。
    replying: bool = False

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        if not isinstance(self.character_id, str) or not self.character_id:
            raise GenerationContextError("character_id 必须是非空字符串")
        if not isinstance(self.activation, ActivationCue):
            raise GenerationContextError(
                "activation 必须是一条 ActivationCue（角色可见投影），"
                "不能是完整的 ActivationDue"
            )
        if not isinstance(self.now, datetime):
            raise GenerationContextError("now 必须是 datetime（模拟时钟时间）")
        try:
            set_(self, "action_id", ActionId(self.action_id))
        except ValueError:
            raise GenerationContextError(f"未知的动作: {self.action_id!r}") from None
        for observation in self.observations:
            if not isinstance(observation, Observation):
                raise GenerationContextError("observations 只能包含 Observation")
            if observation.observer_id != self.character_id:
                # 别人的观察混进来就是一次泄漏，而且是最难发现的那种。
                raise GenerationContextError(
                    f"观察 '{observation.source_event_id}' 属于 "
                    f"'{observation.observer_id}'，不能进 '{self.character_id}' "
                    "的生成上下文"
                )
        for line in self.recalled:
            if not isinstance(line, str):
                raise GenerationContextError("recalled 只能包含字符串")
        departures = tuple(self.recent_departures)
        for item in departures:
            if (
                not isinstance(item, tuple)
                or len(item) != 2
                or not isinstance(item[0], str)
                or not item[0]
                or not isinstance(item[1], datetime)
            ):
                raise GenerationContextError(
                    "recent_departures 只能包含 (角色 ID, datetime)"
                )
        set_(self, "recent_departures", departures)
        if self.picshare_target_snapshot is not None:
            if not isinstance(self.picshare_target_snapshot, Mapping):
                raise GenerationContextError("picshare_target_snapshot 必须是字典或 None")
            set_(
                self,
                "picshare_target_snapshot",
                freeze_json_value(
                    self.picshare_target_snapshot,
                    path="picshare_target_snapshot",
                    error=GenerationContextError,
                ),
            )
        if self.grounded_evidence is not None and not isinstance(
            self.grounded_evidence, GroundedEvidenceSnapshot
        ):
            raise GenerationContextError(
                "grounded_evidence 必须是 GroundedEvidenceSnapshot 或 None"
            )

    @property
    def observed_lines(self) -> Tuple[str, ...]:
        """自己的观察里能渲染成一行对话的那些，按感知顺序。

        渲染逻辑在 Observation 自己身上（P6 就定好了），这里不另写一份 ——
        两份渲染迟早会有一份忘记删掉某个不该出现的字段。
        """
        lines = []
        for observation in self.observations:
            line = observation.render_line()
            if line is not None:
                lines.append(line)
        return tuple(lines)

    def to_dict(self) -> Dict:
        """JSON 安全的只读投影，给调试、测试和提示词渲染用。

        这份投影就是**提示词渲染能看见的全部** —— 测试直接在它的 JSON 上搜
        关键词，来证明没观察到的事件、别人的记忆、曝光理由码一个字都没渗进来。

        观察在这里再删减一次，不直接用 Observation.to_dict()：那一份带着
        曝光理由码（"我是因为在频道里才听见的"）。它不是拒绝信息 —— 拒绝
        根本长不出观察 —— 但它仍然是曝光系统的簿记，不是角色经验（架构文档
        §15）。跟记忆的提示投影同一条规矩：读的记录带 provenance，渲染出来
        的东西不带。
        """
        return {
            "character_id": self.character_id,
            "activation": self.activation.to_dict(),
            "now": self.now.isoformat(),
            "action_id": self.action_id.value,
            "target_id": self.target_id,
            "location_id": self.location_id,
            "channel_ids": list(self.channel_ids),
            "availability": self.availability,
            "activity": self.activity,
            "perceived_characters": list(self.perceived_characters),
            "co_located_characters": list(self.co_located_characters),
            "channel_characters": list(self.channel_characters),
            "observations": [_perceived(o) for o in self.observations],
            "observed_lines": list(self.observed_lines),
            "recalled": list(self.recalled),
            "arrangement_cues": [dict(item) for item in self.arrangement_cues],
            "legal_actions": [legal.to_dict() for legal in self.legal_actions],
            "observations_truncated": self.observations_truncated,
            "legal_actions_truncated": self.legal_actions_truncated,
            "recall_truncated": self.recall_truncated,
            "recent_departures": [
                {"actor_id": actor, "at": at.isoformat()}
                for actor, at in self.recent_departures
            ],
            "picshare_target_snapshot": (
                thaw_json_value(self.picshare_target_snapshot)
                if self.picshare_target_snapshot is not None
                else None
            ),
            "upcoming_routine": (
                self.upcoming_routine.to_dict()
                if self.upcoming_routine is not None
                else None
            ),
            "farewell_observations": list(self.farewell_observations),
            "talk_here": (
                {"since": self.talk_here[0].isoformat(), "lines": self.talk_here[1]}
                if self.talk_here is not None
                else None
            ),
            "replying": self.replying,
            "grounded_evidence": (
                self.grounded_evidence.to_dict()
                if self.grounded_evidence is not None
                else None
            ),
        }


# 一条观察在生成上下文里可以出现的字段。白名单式的 —— 没登记的键一个都
# 不出现，尤其是曝光理由码。黑名单迟早会漏。
_PERCEIVED_KEYS = (
    "type",
    "actor_id",
    "text",
    "char_name",
    "location_id",
    "channel_id",
    "seen_posts",
    "own_updates",
    "post_id",
    "account_id",
    "reply_to_post_id",
    "target_post_id",
    "title",
)


def _perceived(observation: Observation) -> Dict:
    """一条**自己的**观察，删减成提示词那一侧可以看见的样子。

    对于 Picshare 观察，物理剥离内部 source_event_id（仅留在 Observation 对象上
    供存档溯源），杜绝从内部事件 ID 反推发帖者或系统时序（WORLD-3 S2 §7.2）。
    """
    perceived = observation.perceived
    kind = str(perceived.get("type") or "")
    out: Dict = {
        "observed_at": observation.observed_at.isoformat(),
        "line": observation.render_line(),
        **{
            key: thaw_json_value(perceived[key])
            for key in _PERCEIVED_KEYS
            if key in perceived
        },
    }
    if not kind.startswith("picshare."):
        out["source_event_id"] = observation.source_event_id
    return out


def build_generation_context(
    agency_context,
    choice: LegalAction,
    recalled: Sequence[str] = (),
    *,
    recall_truncated: bool = False,
) -> GenerationContext:
    """把一份已经收窄过的 Agency 上下文，转成生成层要的那一份。

    刻意只做**转写**，不做取数：所有字段都来自传进来的这两样东西。这个函数
    拿不到会话、拿不到世界，所以"喂给它的到底是谁的东西"这个问题，答案完整
    地写在调用点的那两行里。
    """
    if not isinstance(choice, LegalAction):
        raise GenerationContextError("choice 必须是一个 LegalAction")
    character_id = getattr(agency_context, "character_id", None)
    if not isinstance(character_id, str) or not character_id:
        raise GenerationContextError("agency_context 必须带上 character_id")

    target_snapshot = None
    if choice.action_id in (ActionId.PICSHARE_REPLY, ActionId.PICSHARE_LIKE):
        snapshots = getattr(agency_context, "picshare_target_snapshots", None) or {}
        target_post_id = choice.target_id
        if choice.action_id is ActionId.PICSHARE_REPLY and isinstance(target_post_id, str):
            try:
                target_post_id, _ = decode_reply_target(target_post_id)
            except PicshareError as e:
                raise GenerationContextError(f"Picshare 回复目标不合法: {e}") from e
        if target_post_id not in snapshots:
            raise GenerationContextError(
                f"角色 '{character_id}' 缺少可互动帖子 '{target_post_id}' 的公开快照"
            )
        target_snapshot = thaw_json_value(snapshots[target_post_id])

    observations_tuple = tuple(agency_context.observations)
    recalled_tuple = tuple(recalled)
    rumor_lines = extract_picshare_rumor_lines(
        observations_tuple, agency_context.observed_at
    )
    frozen_recent_lines = tuple(
        line
        for obs in observations_tuple
        for line in (obs.render_line(),)
        if line is not None
    )
    grounded = GroundedEvidenceSnapshot(
        rumor_lines=rumor_lines,
        picshare_target_snapshot=target_snapshot,
        recalled_memories=recalled_tuple,
        recent_lines=frozen_recent_lines,
    )

    return GenerationContext(
        character_id=character_id,
        # 收窄就是这一行：整条到期记录在这里变成角色看得见的那一点点。
        activation=(
            ActivationCue.from_due(agency_context.activation)
            if not agency_context.activation.activation_id.startswith(
                ARRANGEMENT_PREFIX
            )
            else ActivationCue(
                agency_context.activation.kind.value, agency_context.activation.fired_at
            )
        ),
        arrangement_cues=tuple(getattr(agency_context, "arrangement_cues", ())),
        now=agency_context.observed_at,
        action_id=choice.action_id,
        target_id=choice.target_id,
        location_id=agency_context.location_id,
        channel_ids=tuple(agency_context.channel_ids),
        availability=agency_context.availability,
        activity=agency_context.activity,
        perceived_characters=tuple(agency_context.perceived_characters),
        co_located_characters=tuple(agency_context.co_located_characters),
        channel_characters=tuple(agency_context.channel_characters),
        observations=observations_tuple,
        recalled=recalled_tuple,
        legal_actions=tuple(agency_context.legal_actions),
        observations_truncated=agency_context.observations_truncated,
        legal_actions_truncated=agency_context.legal_actions_truncated,
        recall_truncated=bool(recall_truncated),
        recent_departures=tuple(getattr(agency_context, "recent_departures", ())),
        picshare_target_snapshot=target_snapshot,
        grounded_evidence=grounded,
        upcoming_routine=getattr(agency_context, "upcoming_routine", None),
        farewell_observations=tuple(
            index
            for index, observation in enumerate(observations_tuple)
            if observation.source_event_id
            in getattr(agency_context, "farewell_event_ids", frozenset())
        ),
        talk_here=getattr(agency_context, "talk_here", None),
        replying=agency_context.activation.activation_id.startswith(
            REPLY_ACTIVATION_PREFIX
        ),
    )


__all__ = [
    "CHARACTER_VISIBLE_PAYLOAD_KEYS",
    "DIALOGUE_OUTPUT_RULES",
    "MAX_CUE_CHARS",
    "MAX_PICSHARE_RUMOR_LINES",
    "ActivationCue",
    "GenerationContext",
    "GenerationContextError",
    "GroundedEvidenceSnapshot",
    "build_generation_context",
    "extract_picshare_rumor_lines",
]
