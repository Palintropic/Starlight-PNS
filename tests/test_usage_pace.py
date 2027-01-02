# tests/test_usage_pace.py — 按周额度安排每天的次数，并给深夜留一半（COG-2 B、C）。
#
# 守的线：
#   1. 只会比操作员填的 N 少，不会多；一天中间重算不多给一整天的份；
#   2. 没有可信读数时用固定次数；刚读到、或周窗换了才重算；重启不重算；
#   3. 世界时间 23:00 之前最多用一半，分段放出；23:00 自动再开，05:00 换新的一天；
#   4. 停着的时候一个请求都不发；只展示（observe）时完全不管。
#
# 运行: python -m unittest tests.test_usage_pace
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (str(REPO_ROOT), str(REPO_ROOT / "scripts"), str(REPO_ROOT / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from pns.interfaces.composition import WorldControlPlane
from pns.interfaces.usage_meter import MeteredClient, UsageMeter
from pns.logic import openai_responses
from pns.models.agency import AgencyOutcome
from pns.runtime.codex_quota import QuotaReading, QuotaWindow, account_fingerprint, save_quota
from pns.runtime.usage_breaker import CONTROL_ENFORCE, CONTROL_OBSERVE, UsageBreaker
from pns.runtime.usage_pace import (
    FALLBACK_PER_DAY,
    SOURCE_FALLBACK,
    SOURCE_QUOTA,
    UsagePacer,
    day_target,
    daytime_released,
    is_night,
    next_release,
    own_price,
    percent_per_call,
)
from pns.runtime.usage_ledger import (
    CODE_USAGE_LIMIT,
    PATH_GENERATION,
    PATH_JUDGE,
    UsageLedger,
)
from tests.test_clock_worker import FAST, wait_for
from tests.test_usage_breaker import BreakerCase, PlanWorldCase, ScriptedPlan, _cold_clock

NOW = datetime(2026, 12, 31, 20, 0, tzinfo=timezone.utc)
DAY_START = datetime(2026, 12, 31, 5, 0)
DAY_END = datetime(2027, 1, 1, 5, 0)
EMAIL = "world@example.com"


def reading(weekly=0.0, resets_at=NOW + timedelta(days=7), at=NOW):
    return QuotaReading(
        read_at=at, account_fingerprint=account_fingerprint(EMAIL), plan_type="plus",
        usage_allowed=True, five_hour=QuotaWindow(1, 300, None),
        weekly=QuotaWindow(weekly, 10080, resets_at))


class TargetTests(unittest.TestCase):
    def target(self, weekly=0.0, resets=7.0, left=1.0, used=0, calls=0):
        return day_target(weekly_percent=weekly, resets_in=timedelta(days=resets),
                          day_left=timedelta(days=left), used=used, calls=calls)

    def test_a_fresh_week_is_spread_over_seven_days(self):
        self.assertEqual(self.target(), 321)  # 90% ÷ 7 天 ÷ 0.04%

    def test_the_real_price_replaces_the_guess_once_there_is_enough_to_measure(self):
        self.assertEqual(self.target(weekly=30, resets=4, calls=1000), 500)
        self.assertEqual(self.target(weekly=4, resets=4, calls=1000), 537)
        self.assertEqual(self.target(weekly=30, resets=4, calls=49), 375)

    def test_half_a_day_left_gets_half_a_share_on_top_of_what_was_used(self):
        self.assertEqual(self.target(left=0.5, used=40), 200)

    def test_a_reset_later_today_lets_the_rest_go_today_but_no_more(self):
        self.assertEqual(self.target(weekly=50, resets=0.2, calls=1000), 800)
        self.assertEqual(self.target(weekly=50, resets=-0.1, calls=1000), 800)

    def test_a_spent_week_leaves_nothing(self):
        self.assertEqual(self.target(weekly=95, resets=3, used=12, calls=1000), 12)

    def test_night_runs_from_23_to_the_boundary(self):
        for clock, night in (
            (DAY_START + timedelta(minutes=1), False),
            (datetime(2026, 12, 31, 22, 59), False),
            (datetime(2026, 12, 31, 23, 0), True),
            (datetime(2027, 1, 1, 0, 30), True),
            (DAY_END, True),
        ):
            with self.subTest(clock=clock):
                self.assertEqual(is_night(clock, DAY_END), night)


class ReleaseTests(unittest.TestCase):
    def at(self, hours):
        return DAY_START + timedelta(hours=hours)

    def released(self, daytime, hours):
        return daytime_released(daytime, self.at(hours), DAY_END)

    def test_the_daytime_share_opens_every_two_hours_and_is_all_out_by_the_last_one(self):
        self.assertEqual(
            [self.released(105, hours) for hours in range(0, 18, 2)],
            [12, 24, 35, 47, 59, 70, 82, 94, 105])
        self.assertEqual(self.released(105, 1.99), 12)
        self.assertEqual(self.released(105, 17.99), 105)

    def test_a_small_share_is_never_rounded_away(self):
        self.assertEqual([self.released(2, h) for h in (0, 7.9, 8, 17)], [1, 1, 2, 2])
        self.assertEqual(self.released(0, 17), 0)

    def test_the_next_release_is_the_first_one_that_adds_something(self):
        for daytime, used, hours, expected in (
            (105, 12, 0.5, 2),
            (105, 12, 2, 4),
            (105, 40, 0.5, 6),  # 一次重算把安排调小了：要等到放出的超过已用的
            (2, 1, 0, 8),
            (105, 105, 6, 18),
            (105, 94, 16, 18),
            (0, 0, 3, 18),
        ):
            with self.subTest(daytime=daytime, used=used, hours=hours):
                self.assertEqual(
                    next_release(daytime, used, self.at(hours), DAY_END), self.at(expected))


class PacerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "pace.json"
        self.asked = []
        self.pacer = self.new()

    def new(self):
        def calls_since(since):
            self.asked.append(since)
            return 0

        return UsagePacer(self.path, calls_since=calls_since, requests_since=lambda _since: 0,
                          clock=lambda: NOW)

    def plan(self, pacer=None, *, quota=None, used=0, hours=0, day=0, world="w"):
        shift = timedelta(days=day)
        return (pacer or self.pacer).plan(
            world, day_start=DAY_START + shift, day_end=DAY_END + shift,
            clock=DAY_START + shift + timedelta(hours=hours), used=used, reading=quota)

    def test_no_reading_uses_the_fixed_number_until_one_arrives(self):
        pace = self.plan()
        self.assertEqual((pace.target, pace.source), (FALLBACK_PER_DAY, SOURCE_FALLBACK))
        pace = self.plan(quota=reading(), used=100, hours=12)
        self.assertEqual((pace.target, pace.source), (260, SOURCE_QUOTA))

    def test_a_reading_without_a_reset_time_is_no_reading(self):
        self.assertEqual(self.plan(quota=reading(resets_at=None)).source, SOURCE_FALLBACK)

    def test_a_reading_from_a_window_that_already_ended_waits_for_the_next_one(self):
        ended = reading(weekly=95, resets_at=NOW - timedelta(minutes=1))
        first = self.plan(quota=ended)
        self.assertEqual((first.target, first.source), (FALLBACK_PER_DAY, SOURCE_FALLBACK))
        self.assertEqual(self.plan(quota=reading()).target, 321)
        self.assertEqual(self.plan(quota=ended).target, 321)

    def test_the_day_keeps_its_number_when_the_reading_moves_or_goes_away(self):
        first = self.plan(quota=reading())
        self.assertEqual(self.plan(quota=reading(weekly=40), used=90, hours=9), first)
        self.assertEqual(self.plan(used=90, hours=10), first)
        self.assertNotEqual(self.plan(quota=reading(weekly=40), day=1), first)

    def test_a_new_weekly_window_is_worked_out_again(self):
        spent = self.plan(quota=reading(weekly=95, resets_at=NOW + timedelta(days=2)))
        self.assertEqual(spent.target, 0)
        jitter = reading(weekly=95, resets_at=NOW + timedelta(days=2, minutes=5))
        self.assertEqual(self.plan(quota=jitter, hours=12), spent)
        self.assertEqual(self.plan(quota=reading(), hours=12).target, 160)

    def test_a_restart_keeps_the_day_and_a_broken_file_does_not_stop_the_world(self):
        first = self.plan(quota=reading())
        again = self.new()
        self.assertEqual(self.plan(again, quota=reading(weekly=40), used=90, hours=9), first)
        good = json.loads(self.path.read_text())
        bad_day = {"schema": 1, "worlds": {"w": {**good["worlds"]["w"], "target": -1}}}
        for raw in (b"{", b"[]", b"\xff", b"x" * 70000, json.dumps(bad_day).encode()):
            with self.subTest(raw=raw[:12]):
                self.path.write_bytes(raw)
                self.assertEqual(self.plan(self.new(), quota=reading(), hours=12).target, 160)

    def test_calls_are_counted_from_the_start_of_the_weekly_window(self):
        self.plan(quota=reading(resets_at=NOW + timedelta(days=3)))
        self.assertEqual(self.asked, [NOW - timedelta(days=4)])

    def test_worlds_are_kept_apart(self):
        self.plan(quota=reading())
        self.assertEqual(self.plan(world="other").source, SOURCE_FALLBACK)


class OwnPriceTests(unittest.TestCase):
    """两个来源一起花同一份周额度：这里每个请求 0.03 个点，别处随它。读数只给整数。"""

    PRICE = 0.03

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "pace.json"
        self.now, self.resets = NOW, NOW + timedelta(days=6)
        self.calls, self.requests, self.spent, self.email = [], [], 0.0, EMAIL
        self.pacer = self.new()

    def new(self):
        def since(moments):
            return lambda start: sum(at >= start for at in getattr(self, moments))

        return UsagePacer(self.path, calls_since=since("calls"), requests_since=since("requests"),
                          clock=lambda: self.now)

    def talk(self, count, *, others=0.0, spoken=True):
        """生成几次；说出口的各带一次判分。`others` 是这段时间别处花掉的点数。"""
        for index in range(count):
            self.now += timedelta(minutes=1)
            self.calls.append(self.now)
            sent = 2 if spoken else 1
            self.requests.extend([self.now] * sent)
            self.spent += self.PRICE * sent + others / count
            if index % 5 == 4:
                self.read()

    def read(self, day=0, used=0):
        self.now += timedelta(seconds=1)
        quota = replace(
            reading(weekly=int(self.spent), resets_at=self.resets, at=self.now),
            account_fingerprint=account_fingerprint(self.email))
        shift = timedelta(days=day)
        return self.pacer.plan("w", day_start=DAY_START + shift, day_end=DAY_END + shift,
                               clock=DAY_START + shift, used=used, reading=quota)

    def price(self):
        return own_price(self.pacer._samples)

    def counts(self):
        return [sample.requests for sample in self.pacer._samples]

    def test_what_others_spend_lowers_what_is_left_but_not_the_price(self):
        self.read()
        self.talk(50, others=20)
        self.talk(100)
        self.assertGreaterEqual(self.price(), self.PRICE, "只会偏高，不会算便宜")
        self.assertLess(self.price(), self.PRICE * 1.25)
        days = (self.resets - self.now) / timedelta(days=1)
        fair = (90 - self.spent) / days / (self.PRICE * 2)
        target = self.read(day=1).target
        self.assertLess(target, fair)
        self.assertGreater(target, fair * 0.7)
        average = (90 - self.spent) / days / (self.spent / len(self.calls))
        self.assertGreater(target, average * 1.5, "照整周平均算会少很多")

    def test_the_price_is_never_below_the_real_one(self):
        for others in (0, 0.3, 3, 30):
            with self.subTest(others=others):
                self.setUp()
                self.read()
                for _ in range(6):
                    self.talk(20, others=others / 6)
                    self.assertGreaterEqual(self.price() or 1, self.PRICE)

    def test_a_quiet_day_does_not_make_the_talkative_night_look_cheap(self):
        self.read()
        self.talk(100, spoken=True)
        self.talk(100, spoken=False)
        per_call = self.pacer._own_price_per_call(self.resets - timedelta(days=7), 200)
        self.assertGreaterEqual(per_call, self.PRICE * 1.5, "这一周平均每次带 1.5 个请求")
        self.assertGreaterEqual(
            self.pacer._own_price_per_call(self.now, 0), self.PRICE * 2, "没说过话按最贵算")

    def test_too_little_to_measure_keeps_the_weekly_average(self):
        self.read()
        self.talk(24)
        self.assertIsNone(self.price())
        self.assertIsNone(self.pacer._own_price_per_call(NOW, 24))
        self.assertEqual(percent_per_call(28, 214), 28 / 214)
        self.assertEqual(percent_per_call(28, 214, 0.06), 0.06)
        self.assertEqual(percent_per_call(6, 500, 0.06), 0.06, "换号之后旧号的次数不算数")

    def test_a_new_week_remembers_the_price_but_never_measures_across_the_reset(self):
        self.read()
        self.talk(50)
        before = self.price()
        self.resets += timedelta(days=7)
        self.spent = float(self.spent)  # 新的一周碰巧从同一个读数记起
        self.read()
        self.assertEqual(self.counts()[-1], 0)
        self.assertEqual(self.price(), before)
        fake = replace(self.pacer._samples[-1], requests=1000)
        self.assertEqual(own_price([*self.pacer._samples[:-1], fake]), before)

    def test_a_reading_that_drops_starts_the_measuring_over(self):
        self.spent = 40.0
        self.read()
        self.talk(5)
        self.spent = 35.0
        self.read()
        self.assertEqual(self.counts(), [0])
        self.talk(80)
        self.assertGreaterEqual(self.price(), self.PRICE)

    def test_a_clock_set_back_starts_the_measuring_over(self):
        self.read()
        self.talk(50)
        self.now -= timedelta(hours=3)
        self.calls, self.requests = [], []
        self.read()
        self.assertEqual(self.counts(), [0])
        self.talk(50)
        self.assertGreaterEqual(self.price(), self.PRICE)

    def test_another_account_starts_over_and_old_samples_go(self):
        self.read()
        self.talk(50)
        self.now += timedelta(days=4)
        self.assertIsNone(self.pacer._own_price_per_call(NOW, 50), "三天没动静，旧的不算数")
        self.talk(5)
        self.assertEqual(self.counts(), [110])
        self.email = "other@example.com"
        self.read()
        self.assertEqual(self.counts(), [0])

    def test_a_restart_keeps_the_samples_and_an_older_file_has_none(self):
        self.read()
        self.talk(50)
        self.assertEqual(self.new()._samples, self.pacer._samples)
        payload = json.loads(self.path.read_text())
        for samples in (None, [{"at": "x"}], "no"):
            with self.subTest(samples=samples):
                payload.pop("samples", None)
                if samples is not None:
                    payload["samples"] = samples
                self.path.write_text(json.dumps(payload))
                self.assertEqual(self.new()._samples, [])

    def test_requests_after_the_reading_wait_for_the_next_one(self):
        self.read()
        self.talk(5)
        at = self.now + timedelta(seconds=1)
        self.requests.extend([at] * 12 + [at + timedelta(seconds=30)] * 40)
        self.now = at + timedelta(seconds=10)  # 这份读数之后又发了 40 个
        self.read()
        self.assertEqual(self.counts(), [0, 10, 22])

    def test_the_day_ends_when_the_weekly_reserve_is_reached(self):
        self.assertGreater(self.read().target, 100)
        self.spent = 90.0
        self.assertEqual(self.read(used=30).target, 30)
        self.assertEqual(self.read(used=30).target, 30)


class PacedWorldCase(PlanWorldCase):
    """真的世界和时钟 worker。没有读数、固定次数压到 4，好在几条到期里走到头。"""

    renewal = "world-day-0500"
    control = CONTROL_ENFORCE

    def setUp(self):
        fixed = patch("pns.runtime.usage_pace.FALLBACK_PER_DAY", 4)
        fixed.start()
        self.addCleanup(fixed.stop)
        super().setUp()

    def new_breaker(self):
        pacer = UsagePacer(self.usage / "pace.json", calls_since=lambda _since: 0,
                           requests_since=lambda _since: 0, clock=self.wall)
        return UsageBreaker(
            self.usage / "siwc_pause.json", clock=self.wall, control=self.control, pacer=pacer,
            quota_path=self.usage / "quota.json", fingerprint=lambda: account_fingerprint(EMAIL))

    def pace(self, world):
        return world.clock_worker.status()["usage_pause"]["pace"]

    @staticmethod
    def minute(minutes):
        return (_cold_clock() + timedelta(minutes=minutes)).isoformat()

    def wake_many(self, world, prefix, minutes):
        for index, minute in enumerate(minutes):
            self.wake(world, f"{prefix}{index}", minute, "mizuki" if index % 2 else "ena")


class PacedWorldTests(PacedWorldCase):
    def test_the_day_gets_half_the_night_the_rest_and_the_morning_a_new_share(self):
        world = self.open_siwc()  # 19:00 开局，23:00 是第 240 分钟，05:00 是第 600 分钟
        self.wake_many(world, "day", (10, 20, 30, 40))
        self.go(world, 50)
        self.assertEqual(self.plan.calls, 2, "白天的一半用完就一个请求都不发")
        self.assertIs(self.record(world, "day3").outcome, AgencyOutcome.REJECTED_UNAVAILABLE)
        wait_for(lambda: self.pace(world)["holding"], what="白天的份用完")
        self.assertEqual(self.pace(world), {
            "target": 4, "daytime": 2, "released": 2, "used": 2, "night": False, "holding": True,
            "resumes_at": self.minute(240), "source": SOURCE_FALLBACK})
        self.assertEqual(self.breaker.state, "open")

        self.go(world, 241)
        wait_for(lambda: not self.pace(world)["holding"], what="23:00 再开")
        self.wake_many(world, "night", (250, 260, 270))
        self.go(world, 280)
        self.assertEqual(self.plan.calls, 4, "深夜用剩下的一半，再多也没有")
        wait_for(lambda: self.pace(world)["holding"], what="今天的份用完")

        self.go(world, 602)
        wait_for(lambda: self.pace(world)["used"] == 0, what="新的一天")
        self.wake_many(world, "next", (610, 620, 630))
        self.go(world, 640)
        self.assertEqual(self.plan.calls, 5, "新的一天从第一段放起，不是一早就给一整半")

    def test_the_morning_cannot_spend_the_whole_daytime_share(self):
        with patch("pns.runtime.usage_pace.FALLBACK_PER_DAY", 36):  # 白天 18，每段 2
            world = self.open_siwc()
            self.go(world, 602)  # 05:02，第一段
            wait_for(lambda: self.pace(world)["used"] == 0, what="新的一天")
            self.wake_many(world, "a", (610, 620, 630, 640))
            self.go(world, 650)
            self.assertEqual(self.plan.calls, 2)
            self.assertIs(self.record(world, "a3").outcome, AgencyOutcome.REJECTED_UNAVAILABLE)
            wait_for(lambda: self.pace(world)["holding"], what="第一段用完")
            self.assertEqual(self.pace(world)["resumes_at"], self.minute(720))

            self.go(world, 721)
            wait_for(lambda: not self.pace(world)["holding"], what="07:00 放出第二段")
            self.assertIsNone(self.pace(world)["resumes_at"])
            self.go(world, 841)  # 第二段没用，留到第三段
            wait_for(lambda: self.pace(world)["released"] == 6, what="09:00 放出第三段")
            self.wake_many(world, "b", (850, 855, 860, 865, 870))
            self.go(world, 880)
            self.assertEqual(self.plan.calls, 6)

    def test_the_operators_number_is_the_ceiling(self):
        world = self.open_siwc(allowance=2)
        self.wake_many(world, "a", (10, 20))
        self.go(world, 30)
        self.assertEqual(self.plan.calls, 1)
        self.assertEqual((self.pace(world)["target"], self.pace(world)["daytime"]), (2, 1))

    def test_a_fresh_reading_replaces_the_fixed_number(self):
        world = self.open_siwc(allowance=1000)
        self.go(world, 1)
        self.assertEqual(self.pace(world)["source"], SOURCE_FALLBACK)
        save_quota(self.usage / "quota.json",
                   reading(resets_at=self.wall() + timedelta(days=7), at=self.wall()))
        self.go(world, 2)
        wait_for(lambda: self.pace(world)["source"] == SOURCE_QUOTA, what="读到额度")
        # 19:02 离 05:00 还有约 10 小时：约 321 × 10/24。
        self.assertIn(self.pace(world)["target"], range(130, 136))

    def test_another_accounts_or_a_stale_reading_never_sets_the_day(self):
        world = self.open_siwc(allowance=1000)
        good = reading(resets_at=self.wall() + timedelta(days=7), at=self.wall())
        for name, wrong in (
            ("另一个号", replace(good, account_fingerprint=account_fingerprint("x@example.com"))),
            ("过期", replace(good, read_at=self.wall() - timedelta(hours=1))),
        ):
            with self.subTest(name=name):
                save_quota(self.usage / "quota.json", wrong)
                self.breaker._quota_polled_at = None
                wait_for(lambda: self.breaker.status()["quota"]["read_at"] is not None, what="读到文件")
                ticks = world.clock_worker.status()["ticks"]
                wait_for(lambda: world.clock_worker.status()["ticks"] > ticks + 3, what="又走几轮")
                self.assertEqual(self.pace(world)["source"], SOURCE_FALLBACK)

    def test_stop_then_start_neither_resets_the_day_nor_leaves_a_hold(self):
        world = self.open_siwc()
        self.wake_many(world, "a", (10, 20, 30))
        self.go(world, 35)
        world.clock_worker.stop_cognition()
        wait_for(lambda: self.pace(world) is None, what="停下之后没有安排")
        self.assertNotIn("fault", world.clock_worker.status()["cognition_causes"])
        world.clock_worker.start_cognition(50)
        self.wake_many(world, "b", (45,))
        self.go(world, 50)
        self.assertEqual(self.plan.calls, 2)

    def test_a_restart_keeps_holding(self):
        world = self.open_siwc()
        self.wake_many(world, "a", (10, 20, 30))
        self.go(world, 35)
        self.service.close("nightcord")
        self.breaker = self.new_breaker()
        world = self.service.restore("nightcord", adapters=self.adapters(), clock=FAST,
                                     wall_clock=self.wall)
        world.clock_worker.start_cognition(50)
        self.wake_many(world, "b", (45,))
        self.go(world, 50)
        self.assertEqual(self.plan.calls, 2)

    def test_a_limit_does_not_probe_while_the_day_share_is_spent(self):
        world = self.open_siwc()
        self.wake_many(world, "a", (10, 20))
        self.go(world, 25)
        wait_for(lambda: self.pace(world)["holding"], what="白天的份用完")
        BreakerCase.limit(self.breaker)
        self.wake_many(world, "b", (70, 250))
        self.go(world, 80)
        self.assertEqual((self.plan.calls, self.breaker.state), (2, "paused"))
        self.go(world, 241)
        wait_for(lambda: self.breaker.state == "probing", what="深夜开始试探")
        self.go(world, 251)
        self.assertEqual((self.plan.calls, self.breaker.state), (3, "open"))


class ObservedWorldTests(PacedWorldCase):
    control = CONTROL_OBSERVE

    def test_only_watching_changes_nothing(self):
        world = self.open_siwc()
        self.wake_many(world, "a", (10, 20, 30, 40))
        self.go(world, 50)
        self.assertEqual(self.plan.calls, 4)
        self.assertIsNone(self.pace(world))
        self.assertFalse((self.usage / "pace.json").exists())


class CallCountTests(BreakerCase):
    def test_only_successful_plan_generations_since_the_window_began_count(self):
        ledger = UsageLedger(self.dir / "usage", clock=self.wall)

        def call(path, fail=None):
            plan = ScriptedPlan()
            plan.fail = fail
            meter = UsageMeter(ledger, world_id="w", protocol="openai_siwc", prices={})
            try:
                with meter.operation(path, "ena", "m") as op:
                    openai_responses.complete_text(
                        MeteredClient(plan, meter), model="m", instructions="s",
                        input_items=[{"role": "user", "content": "hi"}])
                    op.settle(True)
            except Exception:
                pass

        call(PATH_GENERATION)
        self.wall.advance(hours=1)
        since = self.wall()
        call(PATH_GENERATION)
        call(PATH_GENERATION)
        call(PATH_JUDGE)
        call(PATH_GENERATION, fail=CODE_USAGE_LIMIT)
        template = next(r for r in ledger.read()[0] if r.path == PATH_GENERATION)
        ledger.append(replace(template, at=self.wall(), protocol="openai"))
        self.assertEqual(len(ledger.read()[0]), 6)
        plane = SimpleNamespace(_usage_ledger=ledger)
        self.assertEqual(WorldControlPlane._siwc_calls_since(plane, since), 2)
        self.assertEqual(WorldControlPlane._siwc_requests_since(plane, since), 3)


if __name__ == "__main__":
    unittest.main()
