"""FIX-62：说了晚安之后，世界不再替这个人排下一句。

两件事：
  A. 生成时看得到作息里即将开始的下一段（"按平时的习惯，01:00 起在 Nightcord"），
     深夜作词时就不会以为这一天到头了。
  B. 模型在告别那句末尾加 <告别>；台词照常落地，ACTED 记录 detail 记下 farewell，
     之后到 ta 自己的下一次状态变更为止，不排回话、常规激活安静收尾。
"""
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_mvp_generation import CHARACTERS, FakeProvider, MvpTestCase, _context  # noqa: E402

from pns.models.action import ActionId  # noqa: E402
from pns.models.agency import AgencyOutcome  # noqa: E402
from pns.models.cognition import QUIET_REASONS, REPLY_LAPSED, consumes_allowance  # noqa: E402
from pns.models.event import EventType  # noqa: E402
from pns.models.exposure import ExposureReason  # noqa: E402
from pns.models.observation import Observation  # noqa: E402
from pns.runtime.agency.context import UpcomingRoutine, upcoming_routine  # noqa: E402
from pns.runtime.agency.engine import FAREWELL_HOLD_MAX  # noqa: E402
from pns.runtime.autonomy.audit import AuditError  # noqa: E402
from pns.runtime.autonomy.generation import (  # noqa: E402
    FAREWELL_TOKEN,
    GenerationError,
    parse_line,
    parse_utterance,
)
from pns.runtime.autonomy.prompt import render_situation  # noqa: E402
from pns.runtime.reload import BOUNDARY  # noqa: E402

GOODNIGHT = "那我先睡啦，晚安～"


def _spoken(world, actor=None):
    return [
        (e.actor_id, e.payload.get("text"))
        for e in world.state.events
        if e.type in (EventType.MESSAGE_SENT, EventType.DIALOGUE_SPOKEN)
        and (actor is None or e.actor_id == actor)
    ]


class _FarewellWorld(MvpTestCase):
    """瑞希第一句是告别（带不带令牌由子类定），之后谁问到都想再说一句。"""

    reply_delay = "1"
    first_line = GOODNIGHT + FAREWELL_TOKEN

    def make_provider(self):
        said = {"mizuki": 0}

        def line(call):
            owner = self.prompt_owner(call["system"])
            if owner == "mizuki":
                said["mizuki"] += 1
                return self.first_line if said["mizuki"] == 1 else "还有一件事想说……"
            return "嗯，晚安"

        return FakeProvider(line=line)

    def mizuki_generations(self):
        return [
            g for g in self.provider.generations
            if self.prompt_owner(g["system"]) == "mizuki"
        ]

    def records(self, world, character_id):
        return world.state.agency.for_character(character_id)


class GoodnightWithoutTokenTests(_FarewellWorld):
    """对照组：没有告别标记时，问题原样存在（这就是 TODO 62 的复现）。"""

    first_line = GOODNIGHT

    def test_plain_goodnight_keeps_the_back_and_forth_going(self):
        world = self.create()
        self.advance(world, 5)
        self.advance(world, 1)
        self.advance(world, 1)
        self.assertEqual(
            _spoken(world),
            [
                ("mizuki", GOODNIGHT),
                ("ena", "嗯，晚安"),
                ("mizuki", "还有一件事想说……"),
            ],
        )


class FarewellTests(_FarewellWorld):
    def test_the_line_lands_without_the_token_and_the_record_remembers(self):
        world = self.create()
        self.advance(world, 5)
        [event] = world.state.events.by_type(EventType.MESSAGE_SENT)
        self.assertEqual(event.payload["text"], GOODNIGHT)
        self.assertNotIn(FAREWELL_TOKEN, event.payload["text"])
        # 事件 payload 只有动作声明过的键：多一个键，旧镜像就读不了这份存档。
        self.assertEqual(set(event.payload), {"text", "char_name"})
        [acted] = [r for r in self.records(world, "mizuki") if r.outcome.acted]
        self.assertIs(acted.detail.get("farewell"), True)
        # 判分看到的也是剥掉令牌之后的台词。
        self.assertTrue(self.provider.judgements)
        self.assertNotIn(FAREWELL_TOKEN, str(self.provider.judgements[-1]["messages"]))

    def test_after_goodnight_the_back_and_forth_stops(self):
        world = self.create()
        self.advance(world, 5)  # 瑞希：晚安<告别>
        self.advance(world, 1)  # 绘名回一句晚安 —— 这很正常
        generated = len(self.mizuki_generations())
        self.advance(world, 1)  # 这句晚安本来会再给瑞希排一次回话
        self.assertEqual(
            _spoken(world), [("mizuki", GOODNIGHT), ("ena", "嗯，晚安")]
        )
        self.assertEqual(len(self.mizuki_generations()), generated, "收声中不调模型")
        pending = [
            a for a in world.state.activations.pending()
            if a.character_id == "mizuki" and a.activation_id.startswith("reply.activation:")
        ]
        self.assertEqual(pending, [], "道过别的人不再被排回话")

    def test_a_reply_scheduled_before_the_goodbye_lapses_for_free(self):
        # 回话机会在告别之前就排好了的情形：这里在告别之后手工补排一条给瑞希
        # （回绘名那句晚安），等价于"排上之后才道别"。
        world = self.create()
        self.advance(world, 5)
        self.advance(world, 1)
        self.assertTrue(world.state.agency_engine.signed_off("mizuki"))
        from pns.models.activation import ActivationKind, ScheduledActivation
        from pns.runtime.agency.engine import reply_activation_id

        source = world.state.events.by_type(EventType.MESSAGE_SENT)[-1]
        with world.state.atomic_commit():
            world.state.scheduler._schedule_reply(
                ScheduledActivation(
                    activation_id=reply_activation_id("mizuki", source.event_id),
                    kind=ActivationKind.CHARACTER_ACTIVATION,
                    due_at=world.state.world_state.clock + timedelta(minutes=1),
                    character_id="mizuki",
                    payload={"reply_to": source.event_id},
                )
            )
        self.advance(world, 1)
        lapsed = [
            r for r in self.records(world, "mizuki")
            if r.detail.get("reason") == REPLY_LAPSED
        ]
        self.assertEqual(len(lapsed), 1)
        self.assertEqual(lapsed[0].detail["why"], "signed_off")
        self.assertFalse(consumes_allowance(lapsed[0]))

    def test_the_own_cadence_goes_quiet_and_spends_nothing(self):
        world = self.create()
        self.advance(world, 5)
        self.advance(world, 30)  # 至少一次瑞希自己的节拍
        quiet = [
            r for r in self.records(world, "mizuki")
            if r.outcome is AgencyOutcome.QUIET
        ]
        self.assertTrue(quiet, "收声中的节拍应该安静收尾")
        for record in quiet:
            # 理由码仍在存档校验的闭集里（回滚安全），具体是哪种看 planning。
            self.assertIn(record.detail["reason"], QUIET_REASONS)
            self.assertEqual(record.detail["planning"]["reason"], "signed_off")
            self.assertFalse(consumes_allowance(record))
        self.assertEqual(_spoken(world, "mizuki"), [("mizuki", GOODNIGHT)])

    def test_the_hold_ends_at_the_speakers_next_state_change(self):
        world = self.create()
        self.advance(world, 5)
        engine = world.state.agency_engine
        self.assertTrue(engine.signed_off("mizuki"))
        self.plane.set_activity("nightcord", "mizuki", "drawing")
        self.assertFalse(engine.signed_off("mizuki"))

    def test_someone_elses_state_change_does_not_end_it(self):
        world = self.create()
        self.advance(world, 5)
        self.plane.set_activity("nightcord", "ena", "drawing")
        self.assertTrue(world.state.agency_engine.signed_off("mizuki"))

    def test_the_hold_has_a_ceiling(self):
        # 用一个短上限来测，免得中途碰上作息换段（那本身也会结束收声）。
        self.assertEqual(FAREWELL_HOLD_MAX, timedelta(hours=4))
        world = self.create()
        self.advance(world, 5)
        engine = world.state.agency_engine
        with patch("pns.runtime.agency.engine.FAREWELL_HOLD_MAX", timedelta(minutes=30)):
            self.advance(world, 29)
            self.assertTrue(engine.signed_off("mizuki"))
            self.advance(world, 1)  # 正好满上限
            self.assertFalse(engine.signed_off("mizuki"))

    def test_a_goodbye_that_was_never_said_leaves_no_mark(self):
        # 判分一直给不出结果：这句话没落地，拒绝记录里也不该写着 ta 道过别。
        world = self.create()
        gone = AuditError("no judge", retryable=False)
        with patch.object(world.runtime.auditor, "audit", side_effect=gone):
            self.advance(world, 5)
        refused = [
            r for r in self.records(world, "mizuki")
            if r.detail.get("reason") == "audit_unavailable"
        ]
        self.assertTrue(refused)
        for record in refused:
            self.assertNotIn("farewell", record.detail)
        self.assertEqual(_spoken(world, "mizuki"), [])
        self.assertFalse(world.state.agency_engine.signed_off("mizuki"))

    def test_others_hear_it_as_a_goodbye(self):
        world = self.create()
        self.advance(world, 5)
        self.advance(world, 1)
        ena = [
            g for g in self.provider.generations
            if self.prompt_owner(g["system"]) == "ena"
        ]
        prompt = str(ena[-1]["messages"])
        self.assertIn("（道别）：" + GOODNIGHT, prompt)

    def test_the_hold_survives_a_restore(self):
        world = self.create()
        self.advance(world, 5)
        self.plane.close("nightcord")
        self.plane.restore("nightcord")
        world = self.manual_clock(self.plane.service.opened("nightcord"))
        self.assertTrue(world.state.agency_engine.signed_off("mizuki"))
        before = len(_spoken(world, "mizuki"))
        self.advance(world, 30)
        self.assertEqual(len(_spoken(world, "mizuki")), before)


class ParseUtteranceTests(unittest.TestCase):
    def test_a_trailing_token_marks_the_line(self):
        context = _context("mizuki")
        self.assertEqual(
            parse_utterance("晚安～" + FAREWELL_TOKEN, context)[:2], ("晚安～", True)
        )
        self.assertEqual(
            parse_utterance("晚安～ " + FAREWELL_TOKEN + " ", context)[:2], ("晚安～", True)
        )
        self.assertEqual(parse_utterance("晚安～", context)[:2], ("晚安～", False))

    def test_a_misplaced_token_is_refused(self):
        context = _context("mizuki")
        for raw in (
            FAREWELL_TOKEN + "晚安",
            "晚安" + FAREWELL_TOKEN + "明天见",
            "晚安" + FAREWELL_TOKEN + FAREWELL_TOKEN,
            FAREWELL_TOKEN,
            "<ABSTAIN>" + FAREWELL_TOKEN,
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(GenerationError):
                    parse_utterance(raw, context)

    def test_only_speech_can_say_goodbye(self):
        from dataclasses import replace

        context = replace(_context("mizuki"), action_id=ActionId.PICSHARE_POST, target_id=None)
        with self.assertRaises(GenerationError):
            parse_utterance("晚安" + FAREWELL_TOKEN, context)

    def test_parse_line_does_not_drop_the_mark_silently(self):
        with self.assertRaises(GenerationError):
            parse_line("晚安" + FAREWELL_TOKEN, _context("mizuki"))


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
        from dataclasses import replace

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

    def test_speech_prompts_explain_the_token(self):
        self.assertIn(FAREWELL_TOKEN, render_situation(_context("mizuki")))

    def test_a_farewell_observation_is_marked_and_others_are_not(self):
        from dataclasses import replace

        now = _context("mizuki").now
        def heard(text, event_id):
            return Observation(
                observer_id="mizuki",
                source_event_id=event_id,
                observed_at=now - timedelta(minutes=2),
                perceived={
                    "type": EventType.MESSAGE_SENT.value,
                    "actor_id": "ena",
                    "char_name": "绘名",
                    "text": text,
                    "channel_id": "nightcord",
                },
                reason=ExposureReason.CHANNEL_MEMBER,
            )

        context = replace(
            _context("mizuki"),
            observations=(heard("先下了", "e1"), heard("嗯？", "e2")),
            farewell_observations=(0,),
        )
        text = render_situation(context)
        self.assertIn("绘名（道别）：先下了", text)
        self.assertIn("绘名：嗯？", text)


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
