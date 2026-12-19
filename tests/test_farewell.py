"""FIX-62：说了晚安还接着聊。

A. 生成时看得到作息里即将开始的下一段（"按平时的习惯，01:00 起在 Nightcord"），
   深夜作词时就不会以为这一天到头了。
"""
import sys
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_mvp_generation import MvpTestCase, _context  # noqa: E402

from pns.runtime.agency.context import UpcomingRoutine, upcoming_routine  # noqa: E402
from pns.runtime.autonomy.prompt import render_situation  # noqa: E402
from pns.runtime.reload import BOUNDARY  # noqa: E402


class UpcomingRoutineTests(unittest.TestCase):
    """真冬的作息：22:30 起在奏的房间作词，01:00 起上 Nightcord。"""

    @classmethod
    def setUpClass(cls):
        cls.rhythm = BOUNDARY.active().rhythm("mafuyu")

    def at(self, hh, mm, day=21):
        # 2026-12-21 是周一（上学日）。
        return datetime(2026, 12, day, hh, mm)

    def test_shortly_before_nightcord_the_next_segment_is_known(self):
        upcoming = upcoming_routine(self.rhythm, self.at(0, 50))
        self.assertEqual(upcoming.at, self.at(1, 0))
        self.assertEqual(upcoming.activity, "online_chatting")
        self.assertEqual(upcoming.channel_id, "nightcord")

    def test_far_from_the_next_segment_nothing_is_said(self):
        self.assertIsNone(upcoming_routine(self.rhythm, self.at(23, 0, day=20)))

    def test_no_rhythm_no_line(self):
        self.assertIsNone(upcoming_routine(None, self.at(0, 50)))

    def test_the_prompt_says_it_as_a_habit(self):
        context = replace(
            _context("mafuyu"),
            upcoming_routine=UpcomingRoutine(
                at=self.at(1, 0), activity="online_chatting", channel_id="nightcord"
            ),
        )
        text = render_situation(context)
        self.assertIn("【按平时的习惯】01:00 起你一般会在", text)
        self.assertIn("在线聊天", text)
        self.assertNotIn("【按平时的习惯】", render_situation(_context("mafuyu")))


class UpcomingRoutineWiringTests(MvpTestCase):
    """正式世界里，协调器把作息接进引擎，生成和判分都看得到下一段。"""

    def test_the_next_segment_reaches_the_prompt_and_the_judge(self):
        world = self.create()
        clock = world.state.world_state.clock
        rhythm = BOUNDARY.active().rhythm("mizuki")
        self.advance(world, 5)
        prompt = str(self.provider.generations[-1]["messages"])
        upcoming = upcoming_routine(rhythm, world.state.world_state.clock)
        if upcoming is None:
            self.assertNotIn("【按平时的习惯】", prompt)
        else:
            self.assertIn(f"【按平时的习惯】{upcoming.at.strftime('%H:%M')} 起", prompt)
        # 推到下一段开始前 30 分钟，再看一次。
        _, start = rhythm.occurrence_at(world.state.world_state.clock)
        _, boundary = rhythm.next_after(start)
        minutes = int((boundary - world.state.world_state.clock).total_seconds() // 60) - 30
        self.assertGreater(minutes, 0, clock)
        self.advance(world, minutes)
        generated = [
            g for g in self.provider.generations
            if "【按平时的习惯】" + boundary.strftime("%H:%M") in str(g["messages"])
        ]
        judged = [
            j for j in self.provider.judgements
            if "作息里即将开始的下一段：" + boundary.isoformat(timespec="minutes")
            in str(j["messages"])
        ]
        self.assertTrue(generated, "下一段开始前一个半小时内的生成提示词里应该有这一行")
        self.assertTrue(judged, "判分的情境事实里也应该有下一段")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
