# pns/world/occasions.py — 今天是什么日子：谁看一眼日历都知道的那种
#
# 住民原来只知道几点几分，不知道几月几号（12-25 圣诞夜的 Nightcord 没有一个人
# 知道是圣诞节）。这里把日期、节日和生日写成一句话，给生成和判分共用。
#
# 它跟 pns/world/calendar.py 刻意分开：那份日历决定哪天用哪张作息表，它的指纹
# 存进世界的重放基准，改一个字都要迁移。这里只影响措辞，不参与重放。
#
# 只写日历上的事实。不写谁打算怎么过、有没有约好、收没收到礼物 —— 那些要么在世界
# 历史里发生过，要么没有。
#
# 纯内容：不 import 运行时、不读磁盘，import 没有副作用。
from datetime import date, datetime, timedelta
from typing import Dict, Mapping, Optional, Tuple

from pns.world.calendar import holiday_name

# 每年同一天、在日本人人都知道的日子。(月, 日) -> 中文说法。
YEARLY: Dict[Tuple[int, int], str] = {
    (2, 14): "情人节",
    (3, 3): "女儿节",
    (3, 14): "白色情人节",
    (4, 1): "愚人节",
    (7, 7): "七夕",
    (10, 31): "万圣节",
    (12, 24): "平安夜",
    (12, 25): "圣诞节",
    (12, 31): "跨年夜",
}

# 内阁府祝日名（calendar.py 里的原文）的中文说法。
HOLIDAY_ZH: Dict[str, str] = {
    "元日": "元旦",
    "成人の日": "成人之日",
    "建国記念の日": "建国纪念日",
    "天皇誕生日": "天皇诞生日",
    "春分の日": "春分",
    "昭和の日": "昭和之日",
    "憲法記念日": "宪法纪念日",
    "みどりの日": "绿之日",
    "こどもの日": "儿童节",
    "休日": "公休日",
    "海の日": "海之日",
    "山の日": "山之日",
    "敬老の日": "敬老日",
    "秋分の日": "秋分",
    "スポーツの日": "体育日",
    "文化の日": "文化日",
    "勤労感謝の日": "勤劳感谢日",
}

# 生日，按组合分开：一个人知道自己的，也知道同组的人的；别的组不默认知道。
# 25 時、MMJ、VBS、WxS 与各自角色卡里写的一致（有测试对照）；Leo/need 的卡里还没写。
BIRTHDAYS: Dict[str, Dict[str, Tuple[int, int]]] = {
    "25ji": {"kanade": (2, 10), "mafuyu": (1, 27), "ena": (4, 30), "mizuki": (8, 27)},
    "mmj": {"minori": (4, 14), "haruka": (10, 5), "airi": (3, 19), "shizuku": (12, 6)},
    "vbs": {"kohane": (3, 2), "an": (7, 26), "akito": (11, 12), "toya": (5, 25)},
    "leoneed": {"ichika": (8, 11), "saki": (5, 9), "honami": (10, 27), "shiho": (1, 8)},
    "wxs": {"tsukasa": (5, 17), "emu": (9, 9), "nene": (7, 20), "rui": (6, 24)},
}

WEEKDAY_ZH = "一二三四五六日"
# 这个钟点之前还没睡的人，多半觉得自己还在前一天的夜里。
STILL_LAST_NIGHT_UNTIL = 5


def occasions_on(day: date) -> Tuple[str, ...]:
    """这一天在日历上叫什么，没有就是空的。"""
    holiday = holiday_name(day)
    names = [HOLIDAY_ZH.get(holiday, holiday)] if holiday else []
    yearly = YEARLY.get((day.month, day.day))
    return tuple(names + ([yearly] if yearly else []))


def birthdays_known_to(character_id: str, day: date) -> Tuple[str, ...]:
    """这一天过生日的人里，这个角色知道的那几个（自己和同组的）。"""
    for members in BIRTHDAYS.values():
        if character_id in members:
            return tuple(c for c, when in members.items() if when == (day.month, day.day))
    return ()


def _special_days(now: datetime) -> Tuple[Tuple[str, date], ...]:
    """此刻算得上"今天"的日子：今天，加上刚过零点时的昨天。"""
    today = now.date()
    if now.hour < STILL_LAST_NIGHT_UNTIL:
        return (("今天", today), ("刚过去的昨天", today - timedelta(days=1)))
    return (("今天", today),)


def is_special(now: datetime, character_id: str) -> bool:
    """今天（或刚过去的昨天）有没有节日，或者这个角色知道的生日。"""
    return any(
        occasions_on(day) or birthdays_known_to(character_id, day)
        for _, day in _special_days(now)
    )


def describe_today(
    now: datetime,
    character_id: str,
    names: Optional[Mapping[str, str]] = None,
    *,
    own: str = "你",
) -> str:
    """一句话：几月几号、星期几、什么日子、谁生日。`own` 是对这个角色自己的称呼。"""
    today = now.date()
    parts = [f"{today.month} 月 {today.day} 日，星期{WEEKDAY_ZH[today.weekday()]}"]
    for word, day in _special_days(now):
        parts += [f"{word}是{name}" for name in occasions_on(day)]
        for who in birthdays_known_to(character_id, day):
            owner = own if who == character_id else (names or {}).get(who, who)
            parts.append(f"{word}是{owner}的生日")
    return "，".join(parts)


__all__ = [
    "BIRTHDAYS",
    "HOLIDAY_ZH",
    "STILL_LAST_NIGHT_UNTIL",
    "YEARLY",
    "birthdays_known_to",
    "describe_today",
    "is_special",
    "occasions_on",
]
