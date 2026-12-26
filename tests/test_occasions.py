# tests/test_occasions.py — 住民知道今天是几月几号、什么日子
#
# 运行: python -m unittest tests.test_occasions -v
import re
import sys
import unittest
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from test_autonomous_runtime import _due, _rig  # noqa: E402
from test_mvp_generation import _context  # noqa: E402

from pns.runtime.autonomy.prompt import render_situation  # noqa: E402
from pns.world.calendar import JP_HOLIDAYS, calendar_fingerprint  # noqa: E402
from pns.world.occasions import (  # noqa: E402
    BIRTHDAYS,
    HOLIDAY_ZH,
    birthdays_known_to,
    describe_today,
    is_special,
    occasions_on,
)

PACK = ROOT / "packs" / "pjsk" / "characters"


class DescribeTodayTests(unittest.TestCase):
    def test_an_ordinary_day_is_just_the_date(self):
        self.assertEqual(describe_today(datetime(2026, 12, 9, 15), "ena"), "12 月 9 日，星期三")

    def test_christmas_evening(self):
        self.assertEqual(
            describe_today(datetime(2026, 12, 25, 20), "ena"), "12 月 25 日，星期五，今天是圣诞节"
        )

    def test_past_midnight_yesterday_still_counts(self):
        at = describe_today(datetime(2026, 12, 25, 1), "ena")
        self.assertEqual(at, "12 月 25 日，星期五，今天是圣诞节，刚过去的昨天是平安夜")
        self.assertIn("平安夜", describe_today(datetime(2026, 12, 25, 4, 59), "ena"))
        self.assertNotIn("平安夜", describe_today(datetime(2026, 12, 25, 5), "ena"))

    def test_the_year_turns(self):
        at = describe_today(datetime(2027, 1, 1, 0, 30), "ena")
        self.assertEqual(at, "1 月 1 日，星期五，今天是元旦，刚过去的昨天是跨年夜")

    def test_a_birthday_is_known_to_oneself_and_ones_own_unit(self):
        noon = datetime(2026, 8, 27, 12)
        self.assertIn("今天是你的生日", describe_today(noon, "mizuki"))
        self.assertIn("今天是暁山瑞希的生日", describe_today(noon, "ena", {"mizuki": "暁山瑞希"}))
        self.assertNotIn("生日", describe_today(noon, "airi", {"mizuki": "暁山瑞希"}))
        self.assertEqual(birthdays_known_to("nobody", noon.date()), ())

    def test_every_public_holiday_has_a_chinese_name(self):
        self.assertLessEqual(set(JP_HOLIDAYS.values()), set(HOLIDAY_ZH))
        self.assertEqual(occasions_on(date(2026, 11, 3)), ("文化日",))


class BirthdayTableTests(unittest.TestCase):
    def test_it_agrees_with_the_cards(self):
        for unit in ("25ji", "mmj", "vbs", "wxs"):
            for who, (month, day) in BIRTHDAYS[unit].items():
                card = (PACK / unit / who / f"{who}_prompt.md").read_text(encoding="utf-8")
                found = re.search(r"(\d+)月(\d+)日", card)
                self.assertEqual((month, day), tuple(map(int, found.groups())), who)

    def test_each_unit_lists_the_people_it_has(self):
        for unit, members in BIRTHDAYS.items():
            self.assertEqual({p.name for p in (PACK / unit).iterdir() if p.is_dir()}, set(members), unit)


class WhereItIsUsedTests(unittest.TestCase):
    def test_the_prompt_says_what_day_it_is(self):
        context = replace(_context("ena"), now=datetime(2026, 12, 25, 1, 20))
        text = render_situation(context)
        self.assertIn("【今天】12 月 25 日，星期五，今天是圣诞节", text)
        self.assertIn("照你自己的性子来", text)

    def test_an_ordinary_day_gets_the_date_and_no_more(self):
        text = render_situation(replace(_context("ena"), now=datetime(2026, 12, 9, 15)))
        self.assertIn("【今天】12 月 9 日，星期三。\n\n", text)
        self.assertNotIn("什么日子", text)
        # 别组的人过生日，对 ta 来说就是普通的一天。
        self.assertFalse(is_special(datetime(2026, 8, 27, 12), "airi"))
        self.assertTrue(is_special(datetime(2026, 8, 27, 12), "ena"))

    def test_the_judge_is_told_the_same_and_not_called_you(self):
        state, scheduler, runtime = _rig()
        plan = state.agency_engine.propose(_due(scheduler))
        plan = replace(plan, proposed_at=datetime(2026, 8, 27, 12))
        facts = "\n".join(runtime._audit_request(plan).situation_facts)
        self.assertIn("日历：8 月 27 日，星期四，今天是本人的生日", facts)

    def test_the_replay_calendar_is_untouched(self):
        # 作息选表用的日历有指纹，存在世界里；加节日不能动它。
        self.assertEqual(
            calendar_fingerprint(),
            "41557d799bb2b91104788d42f3579bd8c2c699355913343f27c19d0dfbbd9edb",
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
