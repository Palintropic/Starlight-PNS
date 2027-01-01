"""说话人自己标的约定：标记摘干净、日子算对、只有说出口的才记。"""
import sys
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_farewell import _FarewellWorld, _spoken  # noqa: E402
from test_mvp_generation import FakeProvider, MvpTestCase, _context  # noqa: E402
from test_world3_picshare_s2 import (  # noqa: E402
    ActivationKind,
    AgencyBudget,
    AuthoredLinePolicy,
    AutonomousRuntime,
    ScheduledActivation,
    ScriptedAuditor,
    ScriptedLineGenerator,
    _open_picshare_session,
)

from pns.models.action import ActionId  # noqa: E402
from pns.models.agency import AgencyOutcome  # noqa: E402
from pns.models.promise import (  # noqa: E402
    DAY_WORDS,
    MAX_DROPPED_CHARS,
    dropped_detail,
    due_date,
    promise_detail,
)
from pns.runtime.autonomy.audit import AuditError  # noqa: E402
from pns.runtime.autonomy.generation import (  # noqa: E402
    GenerationError,
    parse_line,
    parse_utterance,
)
from pns.runtime.autonomy.prompt import render_situation  # noqa: E402


class StripTests(unittest.TestCase):
    def setUp(self):
        self.context = _context("mizuki")

    def parse(self, raw):
        return parse_utterance(raw, self.context)

    def test_a_trailing_tag_is_kept_and_leaves_the_line(self):
        for raw in (
            "明晚一起听吧<约定:明晚>",
            "明晚一起听吧 <约定：明晚> ",
            "明晚一起听吧＜约定: 明晚＞",
            "明晚一起听吧< 约定 : 明晚 >",
            "明晚一起听吧\n<约定:明晚>",
            "明晚一起听吧<约定:明晚",
            "明晚一起听吧<约定:明晚><约定:明晚>",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(self.parse(raw), ("明晚一起听吧", False, "明晚", None))

    def test_punctuation_after_the_tag_still_counts_as_the_end(self):
        said = self.parse("明晚一起听吧<约定:明晚>～")
        self.assertEqual((said.text, said.promise), ("明晚一起听吧～", "明晚"))

    def test_it_goes_with_a_goodbye_in_either_order(self):
        for raw in (
            "晚安，明晚见<告别><约定:明晚>",
            "晚安，明晚见<约定:明晚><告别>",
            "晚安，明晚见 <告别> <约定：明晚> ",
            "晚安，明晚见<约定:明晚> \n <告别>",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(self.parse(raw), ("晚安，明晚见", True, "明晚", None))

    def test_a_wrong_tag_is_dropped_but_the_line_is_said(self):
        for raw, text, reason, word in (
            ("明天<约定:明天>一起去吧", "明天一起去吧", "mid_sentence", "明天"),
            ("明天或者周六吧<约定:明天><约定:周六>", "明天或者周六吧", "multiple", "明天/周六"),
            ("下周再去吧<约定:下周>", "下周再去吧", "unknown_day", "下周"),
            (
                "好呀<约定:明天晚上八点半在录音室一起听约定好的那首新歌>",
                "好呀", "unknown_day", "明天晚上八点半在录音室一",
            ),
            ("再去吧<约定>", "再去吧", "unknown_day", ""),
            ("再去吧<约定:", "再去吧", "unknown_day", ""),
        ):
            with self.subTest(raw=raw):
                said = self.parse(raw)
                self.assertEqual((said.text, said.promise), (text, None))
                self.assertEqual(said.promise_dropped, {"reason": reason, "raw": word})

    def test_an_unclosed_tag_does_not_swallow_the_rest_of_the_line(self):
        said = self.parse("好<约定:明天我们一起去买颜料吧")
        self.assertEqual(said.text, "好我们一起去买颜料吧")
        self.assertIsNone(said.promise)

    def test_a_dropped_word_is_kept_short(self):
        said = self.parse("去吧<约定:等到下下个星期三的傍晚再说吧>")
        self.assertEqual(len(said.promise_dropped["raw"]), MAX_DROPPED_CHARS)

    def test_plain_talk_about_promises_is_left_alone(self):
        for raw in ("我们的约定，你还记得吗", "约定:明天见", "「约定」是首好歌"):
            with self.subTest(raw=raw):
                self.assertEqual(self.parse(raw), (raw, False, None, None))

    def test_a_tag_alone_or_with_silence_is_refused(self):
        for raw in ("<约定:明天>", "<告别><约定:明天>", "<ABSTAIN><约定:明天>", "<约定:明天><ABSTAIN>"):
            with self.subTest(raw=raw):
                with self.assertRaises(GenerationError):
                    self.parse(raw)

    def test_a_post_loses_the_tag_and_records_nothing_due(self):
        context = replace(self.context, action_id=ActionId.PICSHARE_POST, target_id=None)
        said = parse_utterance("明天去海边<约定:明天>", context)
        self.assertEqual((said.text, said.promise), ("明天去海边", None))
        self.assertEqual(said.promise_dropped["reason"], "non_speech")

    def test_parse_line_returns_a_clean_line(self):
        self.assertEqual(parse_line("明天见<约定:明天>", self.context), "明天见")


class DueDateTests(unittest.TestCase):
    """2027-01-06 是星期三。"""

    def check(self, said_at, expected):
        for word, day in expected.items():
            with self.subTest(said_at=said_at, word=word):
                self.assertEqual(due_date(word, said_at), date(2027, 1, day))

    def test_by_day(self):
        self.check(
            datetime(2027, 1, 6, 5, 0),
            {"今晚": 6, "明早": 7, "明天": 7, "明晚": 7, "后天": 8, "周三": 6, "周四": 7, "周二": 12},
        )

    def test_before_dawn_tomorrow_is_the_day_about_to_break(self):
        self.check(
            datetime(2027, 1, 6, 4, 59),
            {"今晚": 6, "明早": 6, "明天": 6, "明晚": 6, "后天": 7, "周三": 6, "周四": 7, "周二": 12},
        )

    def test_the_same_weekday_turns_over_in_the_evening(self):
        self.check(datetime(2027, 1, 6, 17, 59), {"周三": 6})
        self.check(datetime(2027, 1, 6, 18, 0), {"周三": 13, "今晚": 6})

    def test_midnight_on_new_year(self):
        # 2027-01-01 是星期五。
        self.check(
            datetime(2027, 1, 1, 0, 0),
            {"今晚": 1, "明早": 1, "明天": 1, "明晚": 1, "后天": 2, "周五": 1, "周六": 2},
        )

    def test_across_a_year(self):
        self.assertEqual(due_date("明天", datetime(2026, 12, 31, 23, 50)), date(2027, 1, 1))

    def test_the_word_is_stored_next_to_the_date(self):
        now = datetime(2027, 1, 5, 23, 40)
        self.assertEqual(promise_detail("明早", now), {"raw": "明早", "due": "2027-01-06"})
        for junk in (None, "下周", 3, ["明天"], {"raw": "明天"}):
            with self.subTest(junk=junk):
                self.assertIsNone(promise_detail(junk, now))

    def test_a_malformed_drop_note_is_ignored(self):
        for junk in (None, "multiple", {"reason": "别的", "raw": "x"}, {"reason": [], "raw": "x"}, {"reason": "multiple"}):
            with self.subTest(junk=junk):
                self.assertIsNone(dropped_detail(junk))


class PromptTests(unittest.TestCase):
    def test_only_speech_prompts_explain_the_tag(self):
        prompt = render_situation(_context("mizuki"))
        self.assertIn("<约定:哪天>", prompt)
        self.assertIn("、".join(DAY_WORDS), prompt)
        post = replace(_context("mizuki"), action_id=ActionId.PICSHARE_POST, target_id=None)
        self.assertNotIn("<约定", render_situation(post))


class _PromiseWorld(_FarewellWorld):
    first_line = "那明晚一起听 demo 吧～<约定:明晚>"

    def acted(self, world):
        return [
            r for r in self.records(world, "mizuki")
            if r.outcome.acted and r.proposal.action_id in (ActionId.SEND_CHANNEL_MESSAGE, ActionId.SPEAK_HERE)
        ]

    def check_refused(self, world, reason):
        refused = [
            r for r in self.records(world, "mizuki") if r.detail.get("reason") == reason
        ]
        self.assertTrue(refused, [dict(r.detail) for r in self.records(world, "mizuki")])
        for record in refused:
            for key in ("promise", "promise_dropped", "farewell"):
                self.assertNotIn(key, record.detail)
        self.assertEqual(_spoken(world, "mizuki"), [])


class RecordTests(_PromiseWorld):
    def test_the_record_keeps_it_and_nobody_hears_the_tag(self):
        world = self.create()
        self.advance(world, 5)
        record = self.acted(world)[0]
        self.assertEqual(
            dict(record.detail["promise"]),
            {"raw": "明晚", "due": due_date("明晚", record.decided_at).isoformat()},
        )
        self.assertNotIn("promise_dropped", record.detail)
        self.assertEqual(_spoken(world, "mizuki")[0][1], "那明晚一起听 demo 吧～")
        self.assertNotIn("<约定", str(self.provider.judgements))
        self.assertNotIn("<约定", str([e.payload for e in world.state.events]))
        self.assertNotIn("<约定", str([o.perceived for o in world.state.observations]))
        # 别人接着开口时，提示词里听到的也是干净的那句。讲标记怎么用的那段本来就有，
        # 所以认具体的日子。
        self.advance(world, 1)
        others = [
            str(g["messages"]) for g in self.provider.generations
            if self.prompt_owner(g["system"]) != "mizuki"
        ]
        self.assertTrue(any("那明晚一起听 demo 吧～" in prompt for prompt in others))
        self.assertNotIn("<约定:明晚>", "".join(others))
        self.assertNotIn("<约定", str([m.to_dict() for m in world.state.memories]))

    def test_it_survives_a_restore(self):
        world = self.create()
        self.advance(world, 5)
        before = dict(self.acted(world)[0].detail["promise"])
        self.plane.close("nightcord")
        self.plane.restore("nightcord")
        world = self.manual_clock(self.plane.service.opened("nightcord"))
        self.assertEqual(dict(self.acted(world)[0].detail["promise"]), before)

    def test_a_line_that_went_stale_promised_nothing(self):
        # 走到落库前才发现这次带着的安排已经不算数：话没说成，标记也不能留。
        world = self.create()
        engine = type(world.state.agency_engine)
        judge = engine._judge
        verdicts = []

        def also_stale(self, plan):
            if "promise" in plan.detail:
                with patch.dict(self._carried, {plan.due.due_id: ("gone",)}), patch.object(
                    type(self._state.arrangements), "valid_carried", lambda *a, **k: False
                ):
                    verdicts.append(judge(self, plan)[:2])
            return judge(self, plan)

        with patch.object(engine, "_judge", also_stale):
            self.advance(world, 5)
        self.assertTrue(verdicts)
        for verdict, detail in verdicts:
            self.assertIs(verdict, AgencyOutcome.REJECTED_STALE)
            self.assertEqual(detail["reason"], "arrangement_stale")
            for key in ("promise", "promise_dropped", "farewell"):
                self.assertNotIn(key, detail)

    def test_a_line_without_a_judge_promised_nothing(self):
        world = self.create()
        gone = AuditError("no judge", retryable=False)
        with patch.object(world.runtime.auditor, "audit", side_effect=gone):
            self.advance(world, 5)
        self.check_refused(world, "audit_unavailable")


class OutOfCharacterTests(_PromiseWorld):
    """判分说这句不像 ta：话没说出口，约定也不算。"""

    def make_provider(self):
        return FakeProvider(line=lambda call: self.first_line, drift=9.0)

    def test_a_rejected_line_promised_nothing(self):
        world = self.create()
        self.advance(world, 5)
        self.check_refused(world, "router_rejected")


class GoodnightPromiseTests(_PromiseWorld):
    first_line = "晚安，明晚一起听 demo 吧<告别><约定:明晚>"

    def test_both_marks_land_on_one_record(self):
        world = self.create()
        self.advance(world, 5)
        record = self.acted(world)[0]
        self.assertIs(record.detail["farewell"], True)
        self.assertEqual(record.detail["promise"]["raw"], "明晚")
        self.assertEqual(_spoken(world, "mizuki")[0][1], "晚安，明晚一起听 demo 吧")
        self.assertTrue(world.state.agency_engine.signed_off("mizuki"))


class DroppedTagTests(_PromiseWorld):
    first_line = "下周一起听 demo 吧～<约定:下周>"

    def test_the_line_lands_and_the_reason_is_kept(self):
        world = self.create()
        self.advance(world, 5)
        record = self.acted(world)[0]
        self.assertEqual(_spoken(world, "mizuki")[0][1], "下周一起听 demo 吧～")
        self.assertNotIn("promise", record.detail)
        self.assertEqual(dict(record.detail["promise_dropped"]), {"reason": "unknown_day", "raw": "下周"})


class SilenceTests(MvpTestCase):
    def make_provider(self):
        return FakeProvider(line=lambda call: "<ABSTAIN>")

    def test_silence_says_which_action_was_declined(self):
        world = self.create()
        self.advance(world, 5)
        silent = [r for r in world.state.agency.records() if r.outcome is AgencyOutcome.ABSTAINED]
        self.assertTrue(silent)
        for record in silent:
            self.assertIn(record.detail["declined_action"], {a.value for a in ActionId})
        before = [dict(r.detail) for r in silent]
        self.plane.close("nightcord")
        self.plane.restore("nightcord")
        world = self.plane.service.opened("nightcord")
        self.assertEqual(
            [
                dict(r.detail) for r in world.state.agency.records()
                if r.outcome is AgencyOutcome.ABSTAINED
            ][: len(before)],
            before,
        )


class PostTests(unittest.TestCase):
    """发动态时冒出来的标记：正文里没有，也不算约定。"""

    def test_a_post_is_clean_and_promises_nothing(self):
        state = _open_picshare_session(with_cognition=True)
        start = state.world_state.clock
        runtime = AutonomousRuntime(
            state,
            policy=AuthoredLinePolicy(
                ScriptedLineGenerator({"mizuki": "明天去海边拍照<约定:明天>"}),
                chooser=lambda context: next(
                    (a for a in context.legal_actions if a.action_id is ActionId.PICSHARE_POST),
                    None,
                ),
            ),
            auditor=ScriptedAuditor(default_score=1.0),
            budget=AgencyBudget(quiet_cooldown_minutes=60),
            allowance_renewal="world-day-0500",
        )
        state.publish()
        runtime.start()
        runtime.start_cognition(run_allowance=1, wall=start)
        runtime.scheduler.schedule(
            ScheduledActivation(
                activation_id="act_m1",
                character_id="mizuki",
                due_at=start + timedelta(minutes=5),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        runtime.advance(5)
        record = state.agency.records()[-1]
        self.assertTrue(record.outcome.acted)
        self.assertIs(record.proposal.action_id, ActionId.PICSHARE_POST)
        self.assertEqual(record.proposal.payload["text"], "明天去海边拍照")
        self.assertNotIn("promise", record.detail)
        self.assertEqual(
            dict(record.detail["promise_dropped"]), {"reason": "non_speech", "raw": "明天"}
        )


if __name__ == "__main__":
    unittest.main()
