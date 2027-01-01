# pns/runtime/autonomy/prompt.py — 把角色作用域的生成上下文渲染成一次模型调用
#
# 这一层回答的问题只有一个：**GenerationContext 里那些东西，怎么变成交给模型
# 的那两段文本（角色 system prompt + 这一刻的情境）。**
#
# 它不回答：什么时候该考虑（Scheduler）、要不要动（Agency）、说得像不像本人
# （Router）、记不记得住（Memory），也不回答"用哪个 provider、拿哪把 key 打
# 哪个 endpoint" —— 那是接线层的事，在 pns/interfaces/composition.py。
#
# 四条硬约束：
#
#   1. **只从 GenerationContext 取数。** 这个模块拿不到 SessionState、拿不到
#      WorldState、拿不到 EventStore、拿不到曝光判定日志，也拿不到别人的观察
#      与记忆 —— 它的输入就只有那一份已经收窄过的上下文，加上**冻结的内容包**
#      里那些静态显示名。所以"这份提示词里会不会出现它不该知道的事"这个问题，
#      答案完整地写在 GenerationContext 的字段表上。
#   2. **世界投影是角色作用域的，而且它自己就是那道闸。** CharacterWorldView
#      只回答"我在哪、我挂着哪些频道"；问它别人在哪，它抛错，而不是回答。
#      交一份完整 WorldState 给提示词渲染层也能跑通（渲染层只读这个角色的
#      那一份），但那样"没漏"就只是一次观察，而不是一个机制。
#   3. **模型调用是注入进来的可调用对象。** 这个模块不 import 任何模型 SDK，
#      也不知道 API Key 长什么样（有测试盯着整个 autonomy 包）。确定性适配器
#      （ScriptedLineGenerator）和真实适配器走的是同一条解析与校验通道。
#   4. **provider 那侧的任何东西都不许穿过这层边界。** 调用失败时对外的消息
#      是**完全固定**的：不含 str(e)、repr(e)、类型名，也不含异常的任何属性。
#      理由跟 composition.py 里那段一样 —— 类型名装得下一把 key
#      （`type(api_key, (RuntimeError,), {})`），所以只要还有任何一处从异常
#      派生的数据能过边界，这条边界就还是漏的。而这里比别处更要紧：策略失败
#      的消息会被 Agency 引擎原样写进 detail，跟着存档一起落盘、再从 API 交
#      出去。原始异常留在 __cause__ 里，谁在服务器侧调试谁自己去看。
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Callable, List, Mapping, Optional, Sequence, Tuple

from pns.models.action import ActionId
from pns.models.observation import DEPARTED_PERCEIVED_TYPE
from pns.models.picshare import PicshareError, decode_reply_target
from pns.models.picshare_pack import PicshareAccountCatalog, load_picshare_accounts
from pns.models.promise import DAY_WORDS
from pns.runtime.autonomy.context import DIALOGUE_OUTPUT_RULES, GenerationContext
from pns.runtime.autonomy.generation import (
    GenerationError, LineGenerator, _FailureReason, _LocalGenerationError,
)
from pns.world.context import render_world_context
from pns.world.occasions import describe_today, is_special

# 对外那句固定的失败原文。它们是**常量**，不是模板 —— 没有任何 provider 侧
# 的数据能拼进来。
PROVIDER_FAILURE = _FailureReason.PROVIDER.value
PROMPT_FAILURE = _FailureReason.PROMPT.value

# 交给模型的情境里，最多列几条观察 / 几条回忆。上下文预算，不是审美：
# 一份无限长的情境会把一次生成的成本变成世界活跃度的函数。
MAX_OBSERVED_LINES = 12
MAX_RECALLED_LINES = 8

# 当面聊到这么久、或者句数多过上面列得出的，才告诉角色聊了多久：最近几句里看不出
# 这一场已经多长（12-30 奏和真冬围着同一段曲子说了快三个小时）。
LONG_TALK = timedelta(minutes=20)

_ACTIVITY_LABELS = {
    "unspecified": "未指定（不要根据职业、地点或习惯猜测具体活动）",
    "idle": "空闲",
    "resting": "休息",
    "eating": "吃饭",
    "studying": "学习",
    "working_part_time": "打工",
    "drawing": "画画",
    "composing": "作曲",
    "editing_video": "制作视频",
    "writing_lyrics": "作词",
    "online_chatting": "在线聊天",
    "commuting": "在路上",
    "idol_practice": "唱跳练习",
    "physical_training": "体能训练",
    "stage_planning": "构思舞台、讨论演出",
    "performance_review": "看演出录像做研究",
    "idol_work": "偶像工作",
}

# 手上有具体的活、一个人做着会随口念叨两句的活动。休息、吃饭、上课、在路上
# 不算；偶像的练习和工作先不放进来，等这几种听过再说。
_HANDS_ON_ACTIVITIES = frozenset(
    {"drawing", "composing", "editing_video", "writing_lyrics", "working_part_time"}
)

_QUIET_ALONE = "一个人待着的时候，大多数时刻人是不出声的。"
_QUIET_TOGETHER = (
    "跟别人待在一起时也不用为了不冷场找话说，各做各的、安静一会儿很平常；"
    "真有想说的，还是照常说。对方在等你回答的时候照常回答。"
)
_NOTHING_TO_SAY = (
    "如果这一刻没有自然开口的必要，或者想说的跟刚才差不多，只输出 <ABSTAIN>。"
)
# 约定由说话人自己标（pns/models/promise.py）。措辞是 1-1 试演定下来的；"只是最后贴
# 上去的"那句治的是一试演就把每句话都往约定上说满。
_PROMISE_TAG = (
    "如果这一句是你在跟人约好以后要一起做、或者替对方做的一件具体的事，或者是你答应了"
    "对方这样的约，在这句话的最后加上 <约定:哪天>，哪天只能从这些里挑："
    + "、".join(DAY_WORDS)
    + "。分不清的时候想一想：到了那天，能不能问一句「做了没有」。"
    "加油打气、客套、只跟自己有关的打算、唱的歌词、没说准哪天的、现在当场就做的，都不要加。"
    "早就定好的演出、比赛、考试，到时候一起加油、一起上台，也不算约，不要加。"
    "不用为了加这个特意去约人。先照你平时的样子把话说好，该顾到谁就顾到谁，"
    "这个标记只是最后贴上去的。跟 <告别> 可以一起加。"
)
# 10-09 维护者的原话：自己剪视频时会念叨"这里剪一下，这里做个代理"。原来那句
# 对所有独处的人都说"不出声"，模型照做，于是干活的人也一声不吭。
# 不举台词例子：写了例子，模型会照着念。
_MUTTER_AT_WORK = (
    "你正一个人忙着手上的活。先想想你是不是干活时会出声的人：平时话就少的人，"
    "埋头做事时多半一声不出，偶尔才漏出几个字，不出声就只输出 <ABSTAIN>；"
    "平时就爱说话的人，手上忙着嘴也闲不住，多半会念叨一句。"
    "真要出声，就是随口冒出来的很短一句，说给自己听：手上这一下弄得怎么样、"
    "接着想怎么弄，带着你自己的口气和当下的反应，嫌弃、得意、犯懒都行，"
    "别像在念操作步骤，也不是抒发感想、总结自己。只说眼前这一下，"
    "别说得像之前已经试过几次、出过什么问题，也别编作品的名字、内容、"
    "截止日期或者别人提的要求。想说的跟刚才差不多，也只输出 <ABSTAIN>。"
)


class _Named:
    """一个只有显示名的最小条目。查不到内容包条目时的兜底形状。"""

    __slots__ = ("display", "name")

    def __init__(self, entity_id: str):
        self.display = entity_id
        self.name = entity_id


class _Displays:
    """内容包里某张表的只读显示名查询，**查不到就用 id 本身**。

    兜底而不是抛错，是因为显示名是装饰：一个查不到的地点 id 不该让整次生成
    失败，更不该让这个角色因此永远说不出话。真正要响亮失败的是作用域越界，
    那是另一回事，由 CharacterWorldView 管。
    """

    __slots__ = ("_registry",)

    def __init__(self, registry=None):
        self._registry = registry

    def get(self, entity_id: str):
        if self._registry is not None:
            try:
                return self._registry.get(entity_id)
            except Exception:
                pass
        return _Named(entity_id)


class PromptScopeError(RuntimeError):
    """有人向一份角色作用域的世界投影，问了一个越界的问题。

    它不是"查不到"，是"这里根本不该有这个答案"。所以它响亮失败，不返回空值 ——
    返回空值会让一次越界读取看起来像一次正常的缺失。
    """


@dataclass(frozen=True)
class CharacterWorldView:
    """一个角色此刻的世界，长成提示词渲染层（pns/world/context.py）认得的样子。

    它是 WorldState 的**替身**，不是它的子集视图：字段全部来自
    GenerationContext，所以它物理上不持有别人的位置、别人的频道、事件历史或
    曝光判定。地点与频道的**显示名**来自冻结的内容包 —— 那是静态内容，不是
    运行时权威状态，谁都可以读。

    `environment_of()` 恒返回空：环境（天气）是 WorldState 上的运行时状态，
    GenerationContext 没有携带它。宁可让提示词少一句天气，也不为了这一句
    把整份世界状态递进生成层。
    """

    character_id: str
    clock: datetime
    location_id: Optional[str] = None
    channel_ids: Tuple[str, ...] = ()
    # 冻结内容包里的地点表与频道表（**只**用来查显示名）。默认是查不到就
    # 回落到 id 的兜底表，所以渲染层永远拿得到一个字符串，不会因为少一份
    # 内容表就炸在提示词渲染上。
    locations: object = field(default_factory=_Displays)
    channels: object = field(default_factory=_Displays)

    # ── 提示词渲染层会问的那几个问题 ────────────────────────────────────
    def location_of(self, character_id: str) -> Optional[str]:
        self._require_self(character_id, "位置")
        return self.location_id

    def channels_for(self, character_id: str) -> List[str]:
        self._require_self(character_id, "频道")
        return list(self.channel_ids)

    def availability_of(self, character_id: str):  # pragma: no cover - 渲染层不问
        self._require_self(character_id, "可用性")
        raise PromptScopeError("生成提示词不读可用性")

    def environment_of(self, location_id: str) -> dict:
        return {}

    # ── 全知的那几个问题：一律拒绝 ──────────────────────────────────────
    @property
    def character_locations(self):
        raise PromptScopeError(
            "角色作用域的世界投影里没有'所有人在哪' —— 那是全知数据"
        )

    @property
    def channel_members(self):
        raise PromptScopeError(
            "角色作用域的世界投影里没有'每个频道有谁' —— 那是全知数据"
        )

    def known_characters(self):
        raise PromptScopeError(
            "角色作用域的世界投影里没有'世界上有谁' —— 那是全知数据"
        )

    def _require_self(self, character_id: str, what: str) -> None:
        if character_id != self.character_id:
            raise PromptScopeError(
                f"'{self.character_id}' 的生成上下文答不了 '{character_id}' 的{what}"
            )


def build_world_view(
    context: GenerationContext, *, locations=None, channels=None
) -> CharacterWorldView:
    """GenerationContext → 提示词渲染层要的那份角色作用域投影。

    刻意只做转写，不做取数：每个字段都来自传进来的那份上下文。
    """
    if not isinstance(context, GenerationContext):
        raise GenerationError("build_world_view() 需要一个 GenerationContext")
    return CharacterWorldView(
        character_id=context.character_id,
        clock=context.now,
        location_id=context.location_id,
        channel_ids=tuple(context.channel_ids),
        locations=_Displays(locations),
        channels=_Displays(channels),
    )


def _display(registry, entity_id: str) -> str:
    """内容包里那个 id 的显示名；查不到就用 id 本身，不猜。"""
    if not entity_id:
        return ""
    return _Displays(registry).get(entity_id).display


@lru_cache(maxsize=1)
def _default_picshare_catalog() -> Optional[PicshareAccountCatalog]:
    try:
        return load_picshare_accounts()
    except Exception:
        return None


def _picshare_account_voice_hint(account_id: Optional[str]) -> str:
    if not account_id:
        return ""
    catalog = _default_picshare_catalog()
    if catalog is None:
        return ""
    spec = catalog.specs.get(account_id)
    if spec is None or not spec.voice_notes:
        return ""
    return f"当前账号（@{spec.account.display_handle}）风格与发布约束：{spec.voice_notes}"


def _mutters_at_work(context: GenerationContext) -> bool:
    """一个人在原地做着手上的活：身边没有人，这句话也不发到频道。"""
    return (
        context.action_id is ActionId.SPEAK_HERE
        and context.activity in _HANDS_ON_ACTIVITIES
        and not context.co_located_characters
    )


def _long_talk(context: GenerationContext, max_observed: int) -> bool:
    """当面跟别人聊久了没有。线上频道的写法没有试过，先不动。"""
    if (
        context.action_id is not ActionId.SPEAK_HERE
        or not context.co_located_characters
        or context.talk_here is None
    ):
        return False
    since, count = context.talk_here
    return context.now - since >= LONG_TALK or count > max_observed


def _action_line(context: GenerationContext, channels) -> str:
    """这一刻要做的那个动作，说成角色听得懂的一句话。

    动作是 Agency 选定的，不是模型选的 —— 所以这里是陈述句，不是选择题。
    """
    if context.action_id is ActionId.SEND_CHANNEL_MESSAGE:
        return f"你现在要在「{_display(channels, context.target_id)}」里发一条消息。"
    if context.action_id is ActionId.SPEAK_HERE:
        return "你现在要在你所在的地方开口说一句话。"
    if context.action_id is ActionId.PICSHARE_POST:
        hint = _picshare_account_voice_hint(context.target_id)
        base = (
            "你现在要在 Picshare 上发一条纯文字动态。"
            "不需要硬凑长句、情绪总结或话题标签堆叠；如果没有自然想发的，直接输出 <ABSTAIN>。"
        )
        return f"{base}\n{hint}" if hint else base
    if context.action_id is ActionId.PICSHARE_REPLY:
        snap = context.picshare_target_snapshot
        account_id = None
        if isinstance(context.target_id, str) and "@" in context.target_id:
            try:
                _, account_id = decode_reply_target(context.target_id)
            except PicshareError:
                account_id = None
        hint = _picshare_account_voice_hint(account_id)
        if snap is not None:
            handle = snap.get("display_handle") or snap.get("account_id") or "对方"
            base = (
                f"你现在要在 Picshare 上回复 @{handle} 的这条动态。"
                "保持你平时的回复习惯，没有想回的就输出 <ABSTAIN>。"
            )
        else:
            base = "你现在要在 Picshare 上回复一条动态。"
        return f"{base}\n{hint}" if hint else base
    if context.action_id is ActionId.PICSHARE_LIKE:
        return "你现在要给一条 Picshare 动态点赞。"
    # 目录以后会长出别的需要台词的动作。到那时这里要补一条它自己的说法，
    # 而不是让它悄悄套用上面某一条。
    return f"你现在要做的事：{context.action_id.value}。"


def render_situation(
    context: GenerationContext,
    *,
    view: Optional[CharacterWorldView] = None,
    channels=None,
    names: Optional[Mapping[str, str]] = None,
    max_observed: int = MAX_OBSERVED_LINES,
    max_recalled: int = MAX_RECALLED_LINES,
) -> str:
    """把这一刻交给模型的情境渲染成一段文本。

    每一段都能指回 GenerationContext 上的一个字段（`view` 也是从它转写出来
    的）。没有出现在那张字段表上的东西，这里一个字也变不出来。

    时间/地点这一段刻意在**这里**渲染，而不是指望角色 system prompt 里那个
    `{world_state}` 占位符：内容包里的提示词模板不保证有它（现役的两份就
    没有），于是"世界上下文进没进提示词"会变成一件靠内容作者记得填占位符的
    事。它太重要了，不能靠这个。
    """
    if not isinstance(context, GenerationContext):
        raise GenerationError("render_situation() 需要一个 GenerationContext")
    if view is None:
        view = build_world_view(context, channels=channels)

    long_talk = _long_talk(context, max_observed)
    parts: List[str] = [
        # 只读这个角色自己的位置与频道 —— 问它别人在哪，这份投影会抛错。
        "【此刻】" + render_world_context(view, context.character_id)
    ]
    today = "【今天】" + describe_today(context.now, context.character_id, names) + "。"
    if is_special(context.now, context.character_id):
        # 措辞是拿真模型试出来的（12-25，MiMo v2.6-pro，25 時四人，每种场面 12 次）：
        # 写"不用特意提"，两种场面加起来 24 次只有 1 次提到圣诞；写成下面这样，刚上线
        # 没人说话时 7 次提到，正聊着别的时 2 次，大家已经互相祝过之后 0 次。
        today += (
            "你知道今天是什么日子，要不要提、怎么提，照你自己的性子来；"
            "大家已经互相说过的祝福不用再说一遍，没发生过的约定、礼物和活动别编。"
        )
    parts.append(today)
    parts.append(
        "【你此刻正在做的事】"
        + _ACTIVITY_LABELS.get(context.activity, context.activity)
    )
    upcoming = context.upcoming_routine
    if upcoming is not None:
        # FIX-62：深夜在房间里作词、身边就一个人，模型最自然的一句是"晚安"——
        # 它不知道一会儿还要上线。只说下一段、只说是习惯；不让它在台词里预告。
        if upcoming.channel_id:
            where = f"在「{_display(channels, upcoming.channel_id)}」线上"
        elif upcoming.location_id:
            where = f"在{view.locations.get(upcoming.location_id).display}"
        else:
            where = ""
        parts.append(
            f"【按平时的习惯】{upcoming.at.strftime('%H:%M')} 起你一般会{where}"
            f"（{_ACTIVITY_LABELS.get(upcoming.activity, upcoming.activity)}）。"
            "这只是你知道的接下来的安排，不用特意在台词里提。"
        )

    def visible_names(character_ids) -> str:
        return "、".join((names or {}).get(cid, cid) for cid in character_ids)

    if context.co_located_characters:
        parts.append(
            "【此刻与你同处一地的】"
            + visible_names(context.co_located_characters)
        )
    if context.channel_characters:
        parts.append(
            "【此刻与你同一在线频道的】"
            + visible_names(context.channel_characters)
        )
    # "没有人"要明说。只列出在场者时，空着的那一栏在模型眼里跟"这里没写"
    # 没有区别，于是它会接着对刚才频道里的人说话，等一个永远不会来的回复。
    # 刻意不说"谁也听不见"：同处一地之外还有 audible_from 那条通道，那一句
    # 由这份上下文担保不了；也不说"你不是在回他们"，那是替角色判断意图。
    # "身边没人、频道里的人不在这里、这句话不进频道"三件事都是世界事实。
    if context.recent_departures:
        # 生产上见过（10-12 食堂）：两人走了，留下的人对着空座位说了二十分钟。
        # 只说"刚才离开了"，不说去了哪 —— 离场观察里本来就没有去向；也不断言
        # "听不到"（可闻范围这份上下文担保不了），只说别当成还能听见。
        parts.append(
            "【刚才离开了这里的】"
            + "、".join(
                f"{visible_names((actor,))}（{_ago(at, context.now)}）"
                for actor, at in context.recent_departures
            )
            + "。他们现在不在你身边，别当成对方还能听见你。"
        )
    if context.action_id is ActionId.SPEAK_HERE and not context.co_located_characters:
        parts.append(
            "【此刻你身边】没有别人。刚才跟你在线上频道里聊天的人也不在这里，"
            "你在这里说的话不会发到线上频道。"
        )
    elif (
        context.action_id is ActionId.SEND_CHANNEL_MESSAGE
        and not context.channel_characters
    ):
        parts.append("【此刻频道里】没有别人在线。")
    # 看得见的只有同处一地的人。生产上见过：一个人下线后，另一个人在频道里
    # 猜"是不是睡着了"，第三个人就接着描述了她"趴着睡"的样子 —— 曝光没漏，
    # 是模型把猜测演成了亲眼所见。主语是"不在你身边的人"而不是"频道里的人"：
    # 频道成员可能正和你同处一地（上下文把他们列在同处一栏），而当面说话时
    # 同样会谈起不在场的人。所以每次开口都说，不看动作、不看此刻有没有人。
    parts.append(
        "【你看得到的】只有和你同处一地的人。不在你身边的人（包括线上频道里的人）"
        "你看不到：他们此刻的姿势、样子、在做什么，只能从对话里知道；对话里没人"
        "说过的，最多当成猜测说出来，不要说得像亲眼看到一样。"
    )
    if (
        context.perceived_characters
        and not context.co_located_characters
        and not context.channel_characters
    ):
        # 兼容手工构造的旧 GenerationContext；生产上下文总会给出明确来源。
        parts.append(
            "【此刻你能直接感知到的】"
            + visible_names(context.perceived_characters)
        )

    observed = _tail(
        [
            o
            for o in context.observations
            if o.render_line() is not None
            or o.perceived.get("type") == DEPARTED_PERCEIVED_TYPE
        ],
        max_observed,
    )
    if observed:
        farewells = {
            id(context.observations[index]) for index in context.farewell_observations
        }
        lines = [
            f"- {_observed_line(o, context, view, names, farewell=id(o) in farewells)}"
            for o in observed
        ]
        parts.append(
            "【你最近看到/听到的】（标着「你」的是你自己说的；标着「道别」的，"
            "是说话的人在跟大家告别、之后这段时间不再说话了）\n"
            + "\n".join(lines)
        )
    elif context.observations:
        # 有观察、但一条都渲染不成对话行（比如只观察到别人上线/离线）。
        # 说清楚"你什么都没听见"和"这里没写"是两回事。
        parts.append("【你刚刚看到/听到的】\n- （没有人说话）")

    recalled = _tail(context.recalled, max_recalled)
    if recalled:
        # memory projection 自己已经带项目符号；手工适配器交来的普通行则在
        # 这里补一个。两种都只得到一层，绝不再渲染成 `- - ...`。
        parts.append(
            "【你现在想起的】\n"
            + "\n".join(
                line if line.startswith("- ") else f"- {line}"
                for line in recalled
            )
        )

    # WORLD-3 S2（口吻单 §3.2）：Picshare 刷到的动态作为独立传闻段落呈现，
    # 绝不与亲眼所见的感知段落混排，且不出现 unverified 等系统标签。
    rumor_lines = (
        context.grounded_evidence.rumor_lines
        if context.grounded_evidence is not None
        else ()
    )
    if rumor_lines:
        parts.append(
            "【最近刷手机看到的】\n"
            + "\n".join(f"- {line}" for line in rumor_lines)
            + "\n（这些只是网上看到的，提到时要带着「网上看到说……」「好像……？」之类的限定；当事人在场时直接问本人，不要当成亲眼见过的事实。）"
        )

    if context.picshare_target_snapshot is not None:
        snap = context.picshare_target_snapshot
        handle = snap.get("display_handle") or snap.get("account_id") or "某账号"
        text = snap.get("text") or ""
        parts.append(f"【你要回复的 Picshare 动态】\n- @{handle}：「{text}」")

    for arrangement in context.arrangement_cues:
        parts.append(f"【安排·推定计划】{arrangement['cue']}")
    cue = context.activation.cue
    if cue:
        # 内容作者显式声明为角色可见的那一句。排期簿记的其余部分在
        # ActivationCue.from_due() 那道白名单就已经被挡在外面了。
        parts.append(f"【此刻你心里的事】{cue}")

    if long_talk:
        since, count = context.talk_here
        parts.append(
            f"【你们已经聊了多久】在这里断断续续说了 {_span(context.now - since)}，"
            f"一共 {count} 句"
            + ("；上面只列出最近的几句。" if count > max_observed else "。")
        )

    parts.append(_action_line(context, channels))
    parts.append(
        "【输出语言与事实边界】\n"
        + "\n".join(f"- {rule}" for rule in DIALOGUE_OUTPUT_RULES)
    )
    parts.append(
        # 最近台词和记忆里的碎句会被模型当成口吻样本去学：两个说话爱停顿的人只跟
        # 对方说话时，会互相学、跟着过去的自己学，一周周越来越碎（10-28 奏和真冬）。
        "上面那些台词里的停顿和省略号，只是说话那一刻的样子，不是谁的口头禅。"
        "照你自己平时的说话习惯开口，别跟着别人、也别跟着过去的自己越说越碎。"
        "不要把你自己刚说过的意思换个说法再说一遍。"
        + (
            _MUTTER_AT_WORK
            if _mutters_at_work(context)
            # 只在聊久了、又是自己起头时说。一直挂着的话，静下来以后也在劝人别开口
            # （1-1 试演有一场从此不说话）；接话时也说的话，刚被搭话就不理人（12-31）。
            else _QUIET_ALONE
            + (_QUIET_TOGETHER if long_talk and not context.replying else "")
            + _NOTHING_TO_SAY
        )
        + "否则只输出你要说的那一句话本身：不要旁白、不要动作"
        "描写、不要加你自己的名字前缀，也不要解释你为什么这么说。"
    )
    if context.action_id in (ActionId.SPEAK_HERE, ActionId.SEND_CHANNEL_MESSAGE):
        # FIX-62：告别要成为一件事，而不只是一句话。说了晚安之后，世界不再
        # 替这个人排下一句，直到 ta 的作息换到下一段。
        parts.append(
            "如果这一句是你在跟大家道别、说完之后这段时间不打算再说话了"
            "（比如说晚安、说先下线了、说先走了），在这句话的最后加上 <告别>。"
            "不是道别就不要加。"
        )
        parts.append(_PROMISE_TAG)
    return "\n\n".join(parts)


def _span(length: timedelta) -> str:
    hours, minutes = divmod(int(length.total_seconds() // 60), 60)
    if not hours:
        return f"{minutes} 分钟"
    return f"{hours} 小时 {minutes} 分钟" if minutes else f"{hours} 小时"


def _ago(then: datetime, now: datetime) -> str:
    minutes = int((now - then).total_seconds() // 60)
    if minutes < 1:
        return "刚刚"
    if minutes < 60:
        return f"{minutes} 分钟前"
    return f"{minutes // 60} 小时前"


def _observed_line(
    observation,
    context: GenerationContext,
    view: CharacterWorldView,
    names,
    *,
    farewell: bool = False,
) -> str:
    """一条观察渲染成"什么时候、在哪、谁说的"。

    不带时间和地点的对话流，会把一小时前频道里的聊天和此刻房间里的自言自语
    读成同一场正在进行的对话。时间与地点都来自这条观察自己（它的锚点只有
    观察者那条通道），不多读一个字段。
    """
    perceived = observation.perceived
    when = _ago(observation.observed_at, context.now)
    channel_id = perceived.get("channel_id")
    location_id = perceived.get("location_id")
    if channel_id:
        where = f"「{view.channels.get(channel_id).display}」"
    elif location_id and location_id == context.location_id:
        where = "你这里"
    elif location_id:
        where = view.locations.get(location_id).display
    else:
        where = ""
    if observation.is_self_observation:
        speaker = "你"
    else:
        actor = perceived.get("actor_id")
        speaker = perceived.get("char_name") or (names or {}).get(actor, actor)
    tag = f"[{when} · {where}]" if where else f"[{when}]"
    if perceived.get("type") == DEPARTED_PERCEIVED_TYPE:
        # 离场不是一句话：只说谁离开了，锚点是出发地，没有去向。
        return f"{tag} {speaker or '有人'}离开了"
    if farewell:
        speaker = f"{speaker or '有人'}（道别）"
    return f"{tag} {speaker}：{perceived['text']}" if speaker else f"{tag} {perceived['text']}"


def _tail(lines: Sequence[str], limit: int) -> Tuple[str, ...]:
    if limit <= 0:
        return ()
    return tuple(lines[-limit:])


class PromptedLineGenerator(LineGenerator):
    """真实模型生成的适配器。

    构造只吃三样东西：一个可调用对象、以及内容包里的地点/频道显示名表。
    它拿不到 SessionState、拿不到世界、拿不到模型客户端，也拿不到凭据 ——
    所以它没有任何提交的能力，也没有任何泄漏凭据的路径。真实接线
    （客户端、模型名、provider 分支）在 pns/interfaces/composition.py。

    `call(character_id, view, history) -> str`：view 是角色作用域的世界投影，
    history 是一份 `[{"role": "user", "content": ...}]`。返回值是**不可信
    输入**，交回给 parse_line() 与 Agency 的校验通道去判。
    """

    name = "prompted"

    def __init__(
        self,
        call: Callable[[str, CharacterWorldView, List[dict]], object],
        *,
        locations=None,
        channels=None,
        names: Optional[Mapping[str, str]] = None,
        name: Optional[str] = None,
    ):
        if not callable(call):
            raise GenerationError("生成适配器需要一个可调用的模型调用")
        if names is not None and not isinstance(names, Mapping):
            raise GenerationError("names 必须是字典")
        self._call = call
        self._locations = locations
        self._channels = channels
        self._names = dict(names or {})
        if name is not None:
            if not isinstance(name, str) or not name:
                raise GenerationError("name 必须是非空字符串")
            self.name = name

    def generate(self, context: GenerationContext) -> object:
        try:
            view = build_world_view(
                context, locations=self._locations, channels=self._channels
            )
            situation = render_situation(
                context, view=view, channels=self._channels, names=self._names
            )
        except Exception as e:
            # 渲染这一侧的失败是**不可重试**的：同一份上下文再渲染一百次也是
            # 同样的结果。消息固定 —— 模板片段和内容包内部结构不该跟着策略
            # 失败一起被写进存档。
            raise _LocalGenerationError(_FailureReason.PROMPT, retryable=False) from e

        history = [{"role": "user", "content": situation}]
        try:
            return self._call(context.character_id, view, history)
        except _LocalGenerationError as e:
            # 接线层在 provider 边界清洗后产生的固定类别；重建，不引用消息。
            raise _LocalGenerationError(e.reason, retryable=e.retryable) from e
        except GenerationError as e:
            # 异常类型不能证明消息安全，provider 原文一律丢弃。
            raise _LocalGenerationError(
                _FailureReason.PROVIDER, retryable=e.retryable
            ) from e
        except PromptScopeError as e:
            # 有人向这份角色作用域的投影问了越界的问题（渲染层在真正发请求
            # 之前就会问）。这不是 provider 故障，也不会自己好起来：它是一次
            # 需要改代码的作用域违规，所以**不可重试**，而且要跟 provider
            # 故障区分开，免得被当成"网络抖了一下"重试三次。
            raise _LocalGenerationError(
                _FailureReason.SCOPE,
                retryable=False,
            ) from e
        except Exception as e:
            # provider 那侧什么都可能发生，而**它收到过 API Key**，所以从它
            # 出来的一切都是不可信数据 —— 异常本身也是。这句话完全固定。
            raise _LocalGenerationError(_FailureReason.PROVIDER, retryable=True) from e


__all__ = [
    "MAX_OBSERVED_LINES",
    "MAX_RECALLED_LINES",
    "PROMPT_FAILURE",
    "PROVIDER_FAILURE",
    "CharacterWorldView",
    "PromptScopeError",
    "PromptedLineGenerator",
    "build_world_view",
    "render_situation",
]
