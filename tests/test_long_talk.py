# tests/test_long_talk.py — 当面聊久了：告诉角色聊了多久，自己起头时安静也可以。
#
# 守的线：
#   1. 时长和句数只从自己的观察里数，在裁剪之前数；隔得太久就重新数；
#   2. 只有当面、身边有人时才说；线上频道和一个人的时候提示词不变；
#   3. 接别人的话时不提"可以安静"，否则刚被搭话就不理人；
#   4. 没聊久时也不提：歇过一阵重新起头的人，不该还被劝着别开口。
#
# 运行: python -m unittest tests.test_long_talk
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (str(REPO_ROOT), str(REPO_ROOT / "scripts"), str(REPO_ROOT / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from pns.models.action import ActionId, LegalAction  # noqa: E402
from pns.models.cognition import REPLY_ACTIVATION_PREFIX  # noqa: E402
from pns.runtime.agency.context import build_agency_context  # noqa: E402
from pns.runtime.autonomy import prompt as prompt_module  # noqa: E402
from pns.runtime.autonomy.context import build_generation_context  # noqa: E402
from pns.runtime.autonomy.prompt import render_situation  # noqa: E402
from pns.runtime.event_commit import commit_session_event  # noqa: E402
from test_departure_observed import NAMES, _due_for, _move, _say, _session, _world  # noqa: E402
from test_mvp_generation import FakeProvider, MvpTestCase  # noqa: E402

LONG = "【你们已经聊了多久】"
QUIET = "安静一会儿很平常"


class LongTalkTests(unittest.TestCase):
    def setUp(self):
        world = _world()
        for character_id in ("mizuki", "ena"):
            world.place_character(character_id, "mizuki_home")
        world.place_character("kanade", "city_streets")
        self.state = _session(world)
        self.said = 0

    def talk(self, lines, every=1, actor=None):
        for _ in range(lines):
            self.state.world_state.advance_time(every)
            self.said += 1
            who = actor or ("ena" if self.said % 2 else "mizuki")
            commit_session_event(
                self.state, _say(self.state, who, f"第{self.said}句", f"s{self.said}"))

    def context(self, *, reply=False, **kwargs):
        due = _due_for(self.state)
        if reply:
            due = replace(due, activation_id=f"{REPLY_ACTIVATION_PREFIX}mizuki:s{self.said}")
        return build_agency_context(
            self.state.world_state, "mizuki", due,
            self.state.observations.for_character("mizuki"), **kwargs)

    def situation(self, action=LegalAction(action_id=ActionId.SPEAK_HERE), **kwargs):
        return render_situation(
            build_generation_context(self.context(**kwargs), action), names=NAMES)

    def test_nothing_said_is_nothing_to_count(self):
        self.assertIsNone(self.context().talk_here)
        self.assertNotIn(LONG, self.situation())

    def test_a_short_talk_is_not_mentioned(self):
        self.talk(12)
        self.assertEqual(self.context().talk_here[1], 12)
        self.assertNotIn(LONG, self.situation())

    def test_many_lines_are_counted_past_the_window(self):
        self.talk(40)
        context = self.context(max_observations=5)
        self.assertTrue(context.observations_truncated)
        self.assertEqual(context.talk_here[1], 40)
        self.assertIn(
            LONG + "在这里断断续续说了 39 分钟，一共 40 句；上面只列出最近的几句。",
            self.situation(max_observations=5))

    def test_a_slow_talk_counts_by_time(self):
        self.talk(5, every=20)
        self.assertIn(LONG + "在这里断断续续说了 1 小时 20 分钟，一共 5 句。", self.situation())

    def test_a_break_longer_than_half_an_hour_starts_over(self):
        self.talk(20)
        self.state.world_state.advance_time(30)
        self.assertEqual(self.context().talk_here[1], 20)
        self.state.world_state.advance_time(1)
        self.assertIsNone(self.context().talk_here)
        self.talk(2)
        self.assertEqual(self.context().talk_here[1], 2)

    def test_what_was_said_somewhere_else_does_not_count(self):
        self.talk(20)
        commit_session_event(self.state, _move(self.state, "mizuki", "city_streets", "go"))
        self.assertIsNone(self.context().talk_here)

    def test_only_opening_a_line_face_to_face_hears_that_quiet_is_fine(self):
        self.talk(20)
        self.assertIn(QUIET, self.situation())
        reply = self.situation(reply=True)
        self.assertNotIn(QUIET, reply)
        self.assertIn(LONG, reply)

    def test_quiet_is_only_mentioned_while_the_talk_is_long(self):
        self.assertNotIn(QUIET, self.situation())
        self.talk(12)
        self.assertNotIn(QUIET, self.situation())
        self.talk(1)
        self.assertIn(QUIET, self.situation())
        self.state.world_state.advance_time(31)
        self.assertNotIn(QUIET, self.situation())
        self.talk(2)
        self.assertNotIn(QUIET, self.situation())

    def test_alone_or_online_nothing_changes(self):
        self.talk(20)
        online = self.situation(
            LegalAction(action_id=ActionId.SEND_CHANNEL_MESSAGE, target_id="nightcord"))
        commit_session_event(self.state, _move(self.state, "ena", "city_streets", "left"))
        for text in (online, self.situation()):
            self.assertNotIn(LONG, text)
            self.assertNotIn(QUIET, text)
            self.assertIn("一个人待着的时候，大多数时刻人是不出声的。如果这一刻", text)


class ReplyWiringTests(MvpTestCase):
    """真的调度排出来的回话机会，生成那一侧认得出是在接话。"""

    reply_delay = "1"

    def make_provider(self):
        return FakeProvider(line=lambda call: "嗯，我在听。")

    def test_a_scheduled_beat_opens_and_the_next_one_replies(self):
        seen = []
        real = prompt_module.render_situation

        def spy(context, **kwargs):
            seen.append((context.character_id, context.replying))
            return real(context, **kwargs)

        world = self.create()
        with patch.object(prompt_module, "render_situation", spy):
            self.advance(world, 5)
            self.advance(world, 1)
        self.assertEqual(seen[:2], [("mizuki", False), ("ena", True)])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
