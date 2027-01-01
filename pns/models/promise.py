# pns/models/promise.py — 说话人自己标的约定：标记怎么摘、日子怎么算
#
# 模型在"约好了"那一句的末尾加 <约定:明晚>。这里只做两件纯粹的事：把标记从台词里
# 摘干净，把标记里的词换算成日期。存在哪儿、谁能记，由引擎决定。
#
# 跟 <告别> 不同，标错不作废整句：只丢标记，台词照说。但标记的字一个都不能留在
# 台词里 —— 会被别人听见，而且记忆编码把"约定"两个字当成承诺的标志。
import re
from datetime import date, datetime, timedelta
from typing import Dict, Mapping, NamedTuple, Optional

# 一天从 05:00 算起，05:00 整算新的一天。
DAY_STARTS_AT = 5
# 从这个钟点起，说"周三"而今天就是周三，指的是下周。
EVENING_STARTS_AT = 18

_WEEKDAYS = {f"周{name}": index for index, name in enumerate("一二三四五六日")}
# 白天说这个词，从今天往后数几天。
_DAYS_AHEAD = {"今晚": 0, "明早": 1, "明天": 1, "明晚": 1, "后天": 2}
DAY_WORDS = (*_DAYS_AHEAD, *_WEEKDAYS)

# 标记为什么没记下来。
MID_SENTENCE = "mid_sentence"
MULTIPLE = "multiple"
UNKNOWN_DAY = "unknown_day"
NON_SPEECH = "non_speech"
DROP_REASONS = frozenset({MID_SENTENCE, MULTIPLE, UNKNOWN_DAY, NON_SPEECH})
# 没记下来的词最多留几个字：够看出模型写了什么，又不会把一段台词带进审计。
MAX_DROPPED_CHARS = 12

# 先认完整的标记，再认没写右括号的。没写完的只吃掉认得的日子，不吞后面的台词。
_TAG = re.compile(
    r"[<＜]\s*约定\s*(?:[:：]\s*)?(?P<closed>[^<>＜＞\n]{0,20})[>＞]"
    r"|[<＜]\s*约定\s*(?:[:：]\s*)?(?P<open>" + "|".join(DAY_WORDS) + r")?"
)


class TaggedText(NamedTuple):
    """摘掉标记之后的台词，以及标记说了什么。

    `word` 和 `dropped` 至多一个有值；两个都空就是这句话没有标记。
    """

    text: str
    word: Optional[str] = None
    dropped: Optional[Dict[str, str]] = None


def _drop(reason: str, words) -> Dict[str, str]:
    return {"reason": reason, "raw": "/".join(words)[:MAX_DROPPED_CHARS]}


def strip_promise(text: str, *, speech: bool, farewell_token: str) -> TaggedText:
    """摘掉所有约定标记。`speech` 为假（发动态之类）时只摘不记。"""
    tags = list(_TAG.finditer(text))
    if not tags:
        return TaggedText(text)
    clean = _TAG.sub("", text).strip()
    words = list(
        dict.fromkeys(
            "".join((tag["closed"] or tag["open"] or "").split()) for tag in tags
        )
    )
    if not speech:
        return TaggedText(clean, dropped=_drop(NON_SPEECH, words))
    if len(words) > 1:
        return TaggedText(clean, dropped=_drop(MULTIPLE, words))
    if words[0] not in DAY_WORDS:
        return TaggedText(clean, dropped=_drop(UNKNOWN_DAY, words))
    # 最后一个标记后面只许剩告别标记、空白和标点。
    rest = text[tags[-1].end():].replace(farewell_token, "")
    if re.search(r"\w", rest):
        return TaggedText(clean, dropped=_drop(MID_SENTENCE, words))
    return TaggedText(clean, word=words[0])


def due_date(word: str, said_at: datetime) -> date:
    """这个词在 `said_at` 说出口，指的是哪一天（05:00 起算的那一天）。

    零点到 05:00 之间，说话人心里的"明天"是天亮后的这一天，也就是日历上的今天。
    """
    today = said_at.date()
    before_dawn = said_at.hour < DAY_STARTS_AT
    if word in _DAYS_AHEAD:
        ahead = _DAYS_AHEAD[word]
        if before_dawn and ahead:
            ahead -= 1
        return today + timedelta(days=ahead)
    if word not in _WEEKDAYS:
        raise ValueError("不认识的日子")
    ahead = (_WEEKDAYS[word] - today.weekday()) % 7
    if not ahead and said_at.hour >= EVENING_STARTS_AT:
        ahead = 7
    return today + timedelta(days=ahead)


def promise_detail(word, said_at: datetime) -> Optional[Dict[str, str]]:
    """写进开口记录的那一份；词不认识就没有。

    原来的词一起存：只有日期就分不出"明早"和"明天"，换算规矩改了也没法重算。
    """
    if not isinstance(word, str) or word not in DAY_WORDS:
        return None
    return {"raw": word, "due": due_date(word, said_at).isoformat()}


def dropped_detail(dropped) -> Optional[Dict[str, str]]:
    """没记下来的标记，写进开口记录的那一份；形状不对就没有。"""
    if not isinstance(dropped, Mapping):
        return None
    reason, raw = dropped.get("reason"), dropped.get("raw")
    if not isinstance(reason, str) or reason not in DROP_REASONS or not isinstance(raw, str):
        return None
    return {"reason": reason, "raw": raw[:MAX_DROPPED_CHARS]}


__all__ = [
    "DAY_WORDS",
    "DROP_REASONS",
    "MAX_DROPPED_CHARS",
    "MID_SENTENCE",
    "MULTIPLE",
    "NON_SPEECH",
    "TaggedText",
    "UNKNOWN_DAY",
    "dropped_detail",
    "due_date",
    "promise_detail",
    "strip_promise",
]
