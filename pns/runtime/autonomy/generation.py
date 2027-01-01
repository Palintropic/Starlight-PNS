# pns/runtime/autonomy/generation.py — 角色生成层的适配与解析
#
# 这一层回答的问题只有一个：**这个角色，为这个已经选定的动作，说哪一句？**
#
# 它不回答：什么时候该考虑（Scheduler）、要不要动、动哪个（Agency）、说得
# 像不像本人（Router）、记不记得住（Memory）。
#
# 三条硬约束：
#
#   1. **模型输出是不可信输入。** 生成器交回来的东西先过 parse_line()，
#      变成一个类型化的结果，再由 Agency 的校验通道重新判身份、动作、目标、
#      前置条件与预算。未声明的键一律拒绝，不是丢掉 —— 悄悄丢掉会让调用方
#      以为它生效了。
#   2. **模型不选自己是谁。** 输出里只有一句话。角色 ID、动作、目标全部来自
#      Agency 的上下文；一个能自报 character_id 的输出，等于让模型决定它在
#      扮演谁。
#   3. **生成不是提交。** 这里产出的只是一条 ActionProposal，而需要台词的
#      提案没有判分凭据就提交不了（见 pns/models/action.py 的
#      _require_committable）。所以生成失败、输出是垃圾、模型胡说八道，
#      后果都只是一条被拒的审计记录，不是一次半提交的世界变更。
#
# 确定性适配器（ScriptedLineGenerator）跟真实模型适配器走的是同一条通道 ——
# 这是"完整回路可以不联网跑完"的全部实现方式，不需要在运行时里埋测试分支。
import re
from datetime import datetime, timezone
from enum import Enum
from typing import Callable, Mapping, NamedTuple, Optional, Tuple

from pns.models.action import ActionError, ActionId, ActionProposal, LegalAction
from pns.models.promise import strip_promise
from pns.runtime.agency.context import AgencyContext
from pns.runtime.agency.policy import (
    AgencyPolicy,
    AgencyPolicyError,
    PolicyDecision,
    derived_proposal_id,
)
from pns.runtime.autonomy.context import (
    GenerationContext,
    build_generation_context,
)
from pns.runtime.memory.projection import recalled_lines

# 一句台词的长度上限。它不是审美判断，是安全预算：一个失控的生成会把整份
# 上下文吐回来，而那份上下文里有这个角色自己的全部观察与回忆 —— 原样进世界
# 历史、再被别人观察到，就是一次绕过曝光的泄漏。
MAX_LINE_CHARS = 2000

# 模型可以明确选择不说话。使用一个不可能被误认成自然台词的精确令牌；只有
# 整份输出逐字等于它才算弃权。令牌跟台词混在一起（"……晚安。<ABSTAIN>"）
# 是一次意图不明的输出：既说了又说不说。它不能当台词放行 —— 那样令牌会原样
# 进世界历史、再被别人听见 —— 也不能擅自切掉令牌只留前半句，那等于替模型
# 决定它想说话。所以按不合法输出拒绝，结果跟不说话一样安静，但留有审计。
ABSTAIN_TOKEN = "<ABSTAIN>"

# FIX-62：模型可以在一句当面说话 / 频道消息的**末尾**标明"这一句是在道别"。
# 令牌在交给判分、写进世界之前剥掉，只留下一个布尔标记；它只能出现一次、只能在
# 句末、只能跟说话动作一起用。别的位置一律按不合法输出拒绝，理由跟混用
# ABSTAIN 一样：令牌原样进世界历史就会被别人听见。
FAREWELL_TOKEN = "<告别>"
_SPEECH_ACTIONS = frozenset({ActionId.SPEAK_HERE, ActionId.SEND_CHANNEL_MESSAGE})

_LEADING_STAGE_DIRECTION = re.compile(r"^(?:（[^）]*）|\([^)]*\))")
_JAPANESE_KANA = re.compile(r"[\u3040-\u30ff]")

# 生成器交回来的字典里，允许出现的键。**只有一个**：这句话。
_ALLOWED_KEYS = frozenset({"text"})


class GenerationError(ValueError):
    """这次生成没能交出一句可用的台词。

    `retryable` 区分两类失败，而且这个区分有真实后果：模型暂时不可用
    （retryable=True）值得按重试预算再来一次；提示词模板坏了、输出结构不对
    （retryable=False）再试一百次也一样，直接烧掉这次到期资格。
    默认 False —— 说不清楚的失败按"别再试了"处理，免得一条到期资格被一个
    永远失败的生成器卡死在待处理。
    """

    def __init__(self, *args, retryable: bool = False):
        super().__init__(*args)
        self.retryable = bool(retryable)


class _FailureReason(Enum):
    PROVIDER = "生成模型调用失败；请检查服务器侧的 provider 与凭据配置"
    PROMPT = "角色提示词渲染失败；请检查内容包里这个角色的提示词模板"
    TRUNCATED = "模型输出在长度上限处被截断，这一句没说完"
    SCOPE = "生成提示词越界：有人向角色作用域的世界投影问了全知问题"
    NON_STRING_KEY = "生成输出的键必须是字符串"
    UNDECLARED_KEY = "生成输出里有未声明的键"
    OUTPUT_TYPE = "生成输出必须是字符串或 {'text': ...}"
    EMPTY = "生成输出是空的 —— 没说出口的话不是一句台词"
    MIXED_ABSTAIN = f"生成输出把台词和 {ABSTAIN_TOKEN} 混在一起，意图不明，不当台词处理"
    MISPLACED_FAREWELL = f"{FAREWELL_TOKEN} 只能出现一次、在一句当面说话或频道消息的末尾"
    STAGE_DIRECTION = "生成输出不能以括号动作或舞台说明开头"
    KANA = "生成输出包含日文假名；自主中文对话只接受简体中文"
    OVERLONG = f"生成输出超过 {MAX_LINE_CHARS} 字，不接受截断：截断会把一句被砍掉一半的话当成角色说完了"


class _LocalGenerationError(GenerationError):
    """仅承载内部固定类别；不能把外来异常消息标成安全文本。"""

    def __init__(self, reason: _FailureReason, *, retryable: bool = False):
        reason = _FailureReason(reason)
        super().__init__(reason.value, retryable=retryable)
        self.reason = reason


# 下面三个函数都在读外来异常对象，读的过程本身也可能抛错（property、元类）。
# 它们自己绝不能抛：一抛，外来异常的原文就绕过清洗、连同丢失的元数据一起落盘。

def _trusted_reason(e: GenerationError) -> str:
    """内部固定类别的说明；其余一律不可信。"""
    try:
        reason = getattr(e, "reason", None) if type(e) is _LocalGenerationError else None
        # reason 是可写属性：只认枚举成员本身，改成别的对象就当外来异常。
        if isinstance(reason, _FailureReason):
            return reason.value
    except Exception:
        pass
    return "GenerationError（异常原文不外传）"


def _safe_type_name(e: BaseException) -> str:
    """只放行 Python 内置异常的类型名。

    类型名是分辨"provider 挂了"和"我们自己的代码错了"（比如 SDK 不收某个参数的
    TypeError）的线索；但外来类型的名字可以随便起，也就可能夹带原文。
    """
    try:
        kind = type(e)
        if kind.__module__ == "builtins":
            return kind.__name__
    except Exception:
        pass
    return "外部异常"


def _safe_retryable(e: GenerationError) -> bool:
    try:
        return bool(e.retryable)
    except Exception:
        return False


class Utterance(NamedTuple):
    """一句台词，和说话人自己在句末标明的事。"""

    text: str
    farewell: bool = False
    # 约定标记里的日子（pns/models/promise.py）；没标、或者标错了就是 None。
    promise: Optional[str] = None
    # 摘掉了却没记下来的约定标记：原因和原来的词。
    promise_dropped: Optional[Mapping] = None


def parse_line(raw, context: GenerationContext) -> str:
    """把生成器交回来的**原始形状**变成一句台词（不认告别令牌）。

    规则见 parse_utterance()；这里只是不接受 FAREWELL_TOKEN 的那一半，给不关心
    告别的调用方用 —— 令牌不会被悄悄剥掉、标记也不会被悄悄丢掉。约定标记照样
    摘掉：它标没标都不影响这句话能不能说。
    """
    utterance = parse_utterance(raw, context)
    if utterance.farewell:
        raise _LocalGenerationError(_FailureReason.MISPLACED_FAREWELL)
    return utterance.text


def parse_utterance(raw, context: GenerationContext) -> Utterance:
    """把生成器交回来的**原始形状**变成一句台词，外加句末的标记。

    接受两种形状，别的一律拒绝：

        "……在的哦"            纯字符串
        {"text": "……在的哦"}   只有 text 这一个键的字典

    刻意不接受 `{"text": ..., "character_id": ...}` 之类：那是模型在试图
    决定自己是谁、或者往事件 payload 里塞未声明的键。两者都必须响亮失败。
    """
    if isinstance(raw, Mapping):
        if any(not isinstance(key, str) for key in raw):
            raise _LocalGenerationError(_FailureReason.NON_STRING_KEY)
        if any(key not in _ALLOWED_KEYS for key in raw):
            # 键名也是模型原始输出，不能跟着解析错误进入 detail / 存档。
            raise _LocalGenerationError(_FailureReason.UNDECLARED_KEY)
        raw = raw.get("text")
    if isinstance(raw, str):
        # 归一成普通 str：子类可以改写 strip / __eq__，在解析边界之外再抛错，
        # 把原文带出清洗。str.__str__ 对子类返回一个精确的 str 副本。
        text = str.__str__(raw).strip()
    else:
        raise _LocalGenerationError(_FailureReason.OUTPUT_TYPE)
    if not text:
        raise _LocalGenerationError(_FailureReason.EMPTY)
    speech = getattr(context, "action_id", None) in _SPEECH_ACTIONS
    # 约定标记先摘干净，再验告别：两个标记谁先谁后都行。
    tagged = strip_promise(text, speech=speech, farewell_token=FAREWELL_TOKEN)
    if tagged.word is not None or tagged.dropped is not None:
        text = tagged.text
        if not text:
            raise _LocalGenerationError(_FailureReason.EMPTY)
        if ABSTAIN_TOKEN in text:
            raise _LocalGenerationError(_FailureReason.MIXED_ABSTAIN)
    farewell = False
    if FAREWELL_TOKEN in text:
        body = text[: -len(FAREWELL_TOKEN)].rstrip() if text.endswith(FAREWELL_TOKEN) else None
        if (
            body is None
            or FAREWELL_TOKEN in body
            or not speech
        ):
            raise _LocalGenerationError(_FailureReason.MISPLACED_FAREWELL)
        if not body:
            raise _LocalGenerationError(_FailureReason.EMPTY)
        text, farewell = body, True
    if ABSTAIN_TOKEN in text and (farewell or text != ABSTAIN_TOKEN):
        raise _LocalGenerationError(_FailureReason.MIXED_ABSTAIN)
    if _LEADING_STAGE_DIRECTION.match(text):
        raise _LocalGenerationError(_FailureReason.STAGE_DIRECTION)
    if _JAPANESE_KANA.search(text):
        raise _LocalGenerationError(_FailureReason.KANA)
    if len(text) > MAX_LINE_CHARS:
        raise _LocalGenerationError(_FailureReason.OVERLONG)
    return Utterance(text, farewell, tagged.word, tagged.dropped)


class LineGenerator:
    """生成器接口。

    `generate()` 拿到的是一个不可变的、角色作用域的上下文，除此之外什么都
    没有 —— 它没有会话、没有世界、没有事件历史，所以它没有任何提交的能力，
    只有建议的能力。
    """

    name = "generator"

    def generate(self, context: GenerationContext) -> object:
        raise NotImplementedError


class ScriptedLineGenerator(LineGenerator):
    """按剧本走：角色 ID → 一句话（或者一个拿上下文算话的函数）。

    存在的意义是让**完整回路可以不联网跑完**：确定性适配器和真实模型适配器
    走的是同一条解析与校验通道，所以用它跑出来的结论对真实路径也成立。
    剧本里查不到这个角色就抛一个不可重试的失败 —— 剧本没写的情况不该变成
    "随便编一句"。
    """

    name = "scripted"

    def __init__(self, lines: Mapping[str, object], *, name: Optional[str] = None):
        if not isinstance(lines, Mapping):
            raise GenerationError("剧本必须是字典")
        self._lines = dict(lines)
        if name is not None:
            self.name = name

    def generate(self, context: GenerationContext) -> object:
        if context.character_id not in self._lines:
            raise GenerationError(
                f"剧本里没有角色 '{context.character_id}' 的台词", retryable=False
            )
        entry = self._lines[context.character_id]
        return entry(context) if callable(entry) else entry


def first_authored_action(context: AgencyContext) -> Optional[LegalAction]:
    """默认的动作选择：按确定性顺序挑第一个需要台词的合法动作。

    需要台词的动作恰恰是 P9 里挑不了的那些 —— 生成层接上来之后，它们才第一次
    真的可选。挑不到就返回 None（弃权），不退而求其次去做一个别的动作：
    "没什么可说的"和"那就换个动作吧"是两个不同的判断，后者属于策略。
    """
    for legal in context.legal_actions:
        if legal.requires_authored_text:
            return legal
    return None


class AuthoredLinePolicy(AgencyPolicy):
    """把"选一个需要台词的动作 + 为它生成一句话"接成一个 Agency 策略。

    它仍然只是**建议者**：合法性、前置条件、预算、判分凭据、提交事务全部在
    引擎那一侧。它跟别的策略走的是同一条校验通道，没有捷径。

    召回是可选的：给了召回服务，这个角色**自己的**记忆就会渲染成几行进生成
    上下文。收窄发生在 `recall_for(context.character_id)` 这一行 —— 一行，
    显式，可以一眼审查完（跟 build_agency_context 同一条规矩）。

    显示名来自构造时传进来的 `names`，**不**来自模型输出：一个能自报显示名的
    输出等于让模型决定它在扮演谁，而那个名字会原样进事件 payload、再被别人
    观察到。
    """

    name = "authored_line"

    def __init__(
        self,
        generator: LineGenerator,
        *,
        recall=None,
        chooser: Optional[Callable[[AgencyContext], Optional[LegalAction]]] = None,
        names: Optional[Mapping[str, str]] = None,
        location_names: Optional[Mapping[str, str]] = None,
        channel_names: Optional[Mapping[str, str]] = None,
        generator_model: str = "",
        name: Optional[str] = None,
    ):
        if not callable(getattr(generator, "generate", None)):
            raise AgencyPolicyError("生成器必须提供 generate()")
        if recall is not None and not callable(getattr(recall, "recall_for", None)):
            raise AgencyPolicyError("召回服务必须提供 recall_for()")
        if chooser is not None and not callable(chooser):
            raise AgencyPolicyError("chooser 必须是可调用对象")
        for label, table in (
            ("names", names),
            ("location_names", location_names),
            ("channel_names", channel_names),
        ):
            if table is not None and not isinstance(table, Mapping):
                raise AgencyPolicyError(f"{label} 必须是字典")
        self._generator = generator
        self._generator_model = generator_model
        self._recall = recall
        self._chooser = chooser if chooser is not None else first_authored_action
        self._names = dict(names or {})
        self._location_names = dict(location_names or {})
        self._channel_names = dict(channel_names or {})
        if name is not None:
            if not isinstance(name, str) or not name:
                raise AgencyPolicyError("name 必须是非空字符串")
            self.name = name

    @property
    def generator(self) -> LineGenerator:
        return self._generator

    def _generation_failure(self, message: str, *, retryable: bool) -> AgencyPolicyError:
        return AgencyPolicyError(
            message,
            retryable=retryable,
            detail={
                "generator_model": self._generator_model,
                "failed_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    def decide(self, context: AgencyContext) -> PolicyDecision:
        choice = self._chooser(context)
        if choice is None:
            # 显式不动。合法结果，不是错误，也不是一句编出来的台词。
            return PolicyDecision(rationale="no action chosen for this activation")
        if not isinstance(choice, LegalAction):
            raise AgencyPolicyError(
                f"chooser 必须返回 LegalAction 或 None，收到 {type(choice).__name__}"
            )
        if not context.has_legal(choice.action_id, choice.target_id):
            # 挑了一个不在合法枚举里的组合。引擎那边也会拦，但在这里就失败
            # 能省掉一次白跑的生成 —— 而且理由说得清楚得多。
            raise AgencyPolicyError(
                f"chooser 选了一个此刻不合法的动作: "
                f"{choice.action_id.value} → {choice.target_id!r}"
            )

        proposal_id = derived_proposal_id(context)
        if not choice.requires_authored_text:
            # 不需要台词的动作根本不进生成层：没有话要说的时候造一句，
            # 就是把"不知道说什么"伪装成"说了点什么"。
            return self._proposal(context, choice, proposal_id, payload={})

        generation_context = self._generation_context(context, choice)
        try:
            raw = self._generator.generate(generation_context)
        except GenerationError as e:
            # 只有内部固定类别保留诊断。公开 GenerationError 的消息不可信。
            raise self._generation_failure(
                f"生成失败: {_trusted_reason(e)}", retryable=_safe_retryable(e)
            ) from e
        except Exception as e:
            # 生成器背后是网络和模型，什么都可能发生。说不清楚的失败按可重试
            # 处理 —— 这一档由上层的重试预算兜底，不会无限试下去。
            raise self._generation_failure(
                f"生成器调用失败: {_safe_type_name(e)}（异常原文不外传）", retryable=True
            ) from e

        try:
            utterance = parse_utterance(raw, generation_context)
        except GenerationError as e:
            # 输出结构不对是**不可重试**的：同一个坏模板会一直吐同样的垃圾。
            raise self._generation_failure(
                f"生成输出不合法: {_trusted_reason(e)}", retryable=False
            ) from e
        except Exception as e:
            # 包括公开 Mapping 接口的迭代/get 失败；仍记录生成模型和失败时间。
            raise self._generation_failure(
                f"生成输出解析失败: {_safe_type_name(e)}（异常原文不外传）",
                retryable=False,
            ) from e

        if utterance.text == ABSTAIN_TOKEN:
            return PolicyDecision(
                rationale="model chose silence",
                # 不说话的记录没有提案，不写明就分不清是不想开口还是不想发动态。
                detail={"declined_action": choice.action_id.value},
            )

        payload = {"text": utterance.text}
        if choice.action_id not in (ActionId.PICSHARE_POST, ActionId.PICSHARE_REPLY):
            char_name = self._names.get(context.character_id)
            if char_name:
                payload["char_name"] = char_name
        return self._proposal(
            context,
            choice,
            proposal_id,
            payload=payload,
            grounded_evidence=generation_context.grounded_evidence,
            detail={
                key: value
                for key, value in (
                    ("farewell", utterance.farewell or None),
                    ("promise", utterance.promise),
                    ("promise_dropped", utterance.promise_dropped),
                )
                if value is not None
            },
        )

    def _proposal(
        self,
        context: AgencyContext,
        choice: LegalAction,
        proposal_id: str,
        *,
        payload,
        grounded_evidence=None,
        detail=None,
    ) -> PolicyDecision:
        try:
            proposal = ActionProposal(
                proposal_id=proposal_id,
                character_id=context.character_id,
                action_id=choice.action_id,
                target_id=choice.target_id,
                payload=payload,
            )
        except ActionError as e:
            raise AgencyPolicyError(f"提案形状不合法: {e}") from e
        return PolicyDecision(
            proposals=(proposal,),
            rationale="authored line",
            detail=dict(detail or {}),
            grounded_evidence=grounded_evidence,
        )

    def _generation_context(
        self, context: AgencyContext, choice: LegalAction
    ) -> GenerationContext:
        recalled: Tuple[str, ...] = ()
        truncated = False
        if self._recall is not None:
            # 收窄就是这一行：只取这个角色自己的记忆。投影层再按白名单删减
            # （没有记忆 ID、没有曝光理由码、没有显著度、没有 provenance）。
            result = self._recall.recall_for(context.character_id)
            # 同一来源事件已经作为近期观察完整出现时，不再立刻用记忆摘要重复
            # 一遍；记忆仍在存储里，等它离开观察窗口后自然重新进入提示词。
            observed_event_ids = {
                observation.source_event_id for observation in context.observations
            }
            recalled = recalled_lines(
                result,
                exclude_source_event_ids=observed_event_ids,
                names=self._names,
                location_names=self._location_names,
                channel_names=self._channel_names,
            )
            truncated = result.truncated
        return build_generation_context(
            context, choice, recalled, recall_truncated=truncated
        )


__all__ = [
    "ABSTAIN_TOKEN",
    "FAREWELL_TOKEN",
    "MAX_LINE_CHARS",
    "AuthoredLinePolicy",
    "GenerationError",
    "LineGenerator",
    "ScriptedLineGenerator",
    "first_authored_action",
    "parse_line",
    "parse_utterance",
]
