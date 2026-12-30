# tests/test_usage_breaker.py — ChatGPT 套餐线路的闸门（COG-2）。
#
# 守的线：
#   1. 撞限只看白名单错误码；错误消息和不认识的码不进账本、不进状态；
#   2. 撞限后一个请求都不多发：SDK 不重试、世界不重试、暂停期间零请求；
#   3. 等 30 / 60 / 120 分钟各放一条真实到期去试，并发时不漏第二条；
#   4. 暂停期间的到期当场收尾，恢复后不补说；判分撞限时那句话不进世界；
#   5. 重启、Start、05:00 续额都绕不过暂停；Stop 之后不试探；
#   6. 额度读数默认只展示；打开控制之后才据此停和恢复。
#
# 运行: python -m unittest tests.test_usage_breaker
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (str(REPO_ROOT), str(REPO_ROOT / "scripts"), str(REPO_ROOT / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from pns.interfaces.usage_meter import MeteredClient, UsageMeter
from pns.logic import openai_responses
from pns.models.agency import AgencyOutcome
from pns.models.cognition import consumes_allowance
from pns.models.event import EventType
from pns.runtime.autonomy.audit import RouterAuditor
from pns.runtime.autonomy.coordinator import FAULT_USAGE
from pns.runtime.autonomy.generation import AuthoredLinePolicy, LineGenerator
from pns.runtime.codex_quota import QuotaReading, QuotaWindow, account_fingerprint, save_quota
from pns.runtime.memory.recall import MemoryRecall
from pns.runtime.persistence.lifecycle import RuntimeAdapters
from pns.runtime.usage_breaker import (
    CONTROL_ENFORCE,
    STATE_OPEN,
    STATE_PAUSED,
    STATE_PROBING,
    UsageBreaker,
    UsagePaused,
)
from pns.runtime.usage_ledger import (
    CODE_NOT_ELIGIBLE,
    CODE_UNLISTED,
    CODE_USAGE_LIMIT,
    PATH_GENERATION,
    PATH_JUDGE,
    UsageLedger,
)
from tests.test_clock_worker import FAST, WALL, FakeWall, WorkerTestCase, _cold_state, wait_for

CANARY = "sk-canary-do-not-leak"
LIMIT, OK = CODE_USAGE_LIMIT, None


def _completed(text="在的哦"):
    return [
        {"type": "response.output_text.delta", "delta": text},
        {"type": "response.completed", "response": SimpleNamespace(
            status="completed", usage=SimpleNamespace(input_tokens=3, output_tokens=2))},
    ]


def _failed(code, usage=None):
    return [{"type": "response.failed", "response": SimpleNamespace(
        status="failed", usage=usage, error=SimpleNamespace(code=code, message=CANARY))}]


class ScriptedPlan:
    """套餐线路的替身：`fail` 是 None 就说成话，否则用这个错误码失败。"""

    def __init__(self):
        self.fail = OK
        self.calls = 0
        self.responses = self

    def create(self, **_kwargs):
        self.calls += 1
        return iter(_completed() if self.fail is None else _failed(self.fail))


class BreakerCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.wall = FakeWall()

    def breaker(self, **kwargs):
        return UsageBreaker(self.dir / "pause.json", clock=self.wall, **kwargs)

    @staticmethod
    def limit(breaker):
        breaker.observe(succeeded=False, limited=True, not_eligible=False)

    @staticmethod
    def fail(breaker):
        breaker.observe(succeeded=False, limited=False, not_eligible=False)

    @staticmethod
    def succeed(breaker):
        breaker.observe(succeeded=True, limited=False, not_eligible=False)


class BackoffTests(BreakerCase):
    def test_probes_wait_30_60_120_120_and_success_reopens(self):
        breaker = self.breaker()
        self.limit(breaker)
        for minutes in (30, 60, 120, 120):
            with self.subTest(minutes=minutes):
                with self.assertRaises(UsagePaused):
                    breaker.admit()
                self.wall.advance(minutes=minutes, seconds=-1)
                self.assertTrue(breaker.poll(may_probe=True))
                self.wall.advance(seconds=1)
                self.assertFalse(breaker.poll(may_probe=True))
                with breaker.activation() as granted:
                    self.assertTrue(granted)
                    breaker.admit()
                    self.limit(breaker)
                self.assertEqual(breaker.state, STATE_PAUSED)
        self.wall.advance(minutes=120)
        breaker.poll(may_probe=True)
        with breaker.activation():
            self.succeed(breaker)
        self.assertEqual(breaker.state, STATE_OPEN)
        self.assertFalse((self.dir / "pause.json").exists())

    def test_generation_ok_then_judge_limited_is_not_a_recovery(self):
        breaker = self.breaker()
        self.limit(breaker)
        self.wall.advance(minutes=30)
        breaker.poll(may_probe=True)
        with breaker.activation():
            self.succeed(breaker)
            self.limit(breaker)
        self.assertEqual(breaker.state, STATE_PAUSED)

    def test_a_due_that_never_calls_keeps_the_probe_for_the_next(self):
        breaker = self.breaker()
        self.limit(breaker)
        self.wall.advance(minutes=30)
        breaker.poll(may_probe=True)
        with breaker.activation():
            pass
        self.assertEqual(breaker.state, STATE_PROBING)

    def test_only_one_thread_gets_the_probe(self):
        breaker = self.breaker()
        self.limit(breaker)
        self.wall.advance(minutes=30)
        breaker.poll(may_probe=True)
        seen = {}

        def other():
            with breaker.activation() as granted:
                seen["granted"] = granted
                try:
                    breaker.admit()
                    seen["admitted"] = True
                except UsagePaused:
                    seen["admitted"] = False

        with breaker.activation() as granted:
            self.assertTrue(granted)
            thread = threading.Thread(target=other)
            thread.start()
            thread.join(5)
        self.assertEqual(seen, {"granted": False, "admitted": False})

    def test_three_other_failures_pause_under_their_own_reason(self):
        breaker = self.breaker()
        self.fail(breaker)
        self.fail(breaker)
        self.succeed(breaker)
        self.fail(breaker)
        self.fail(breaker)
        self.assertEqual(breaker.state, STATE_OPEN)
        self.fail(breaker)
        self.assertEqual(breaker.status()["reason"], "failures")

    def test_not_eligible_waits_for_the_operator(self):
        breaker = self.breaker()
        breaker.observe(succeeded=False, limited=False, not_eligible=True)
        self.wall.advance(days=2)
        self.assertTrue(breaker.poll(may_probe=True))
        breaker.operator_start()
        self.assertFalse(breaker.poll(may_probe=True))

    def test_a_late_success_does_not_reopen_and_a_second_limit_adds_no_step(self):
        breaker = self.breaker()
        self.limit(breaker)
        before = breaker.status()
        self.succeed(breaker)
        self.limit(breaker)
        self.assertEqual(breaker.status(), before)


class PersistenceTests(BreakerCase):
    def test_a_restart_and_start_cannot_get_around_the_pause(self):
        self.limit(self.breaker())
        again = self.breaker()
        again.operator_start()
        self.wall.advance(minutes=29)
        self.assertTrue(again.poll(may_probe=True))
        self.wall.advance(minutes=1)
        self.assertFalse(again.poll(may_probe=True))

    def test_a_broken_file_opens_and_says_so(self):
        for raw in (b"{", b"[]", b"x" * 5000, b'{"schema": 9}', b"\xff", b"[" * 4000):
            with self.subTest(raw=raw[:12]):
                (self.dir / "pause.json").write_bytes(raw)
                breaker = self.breaker()
                self.assertEqual(breaker.state, STATE_OPEN)
                self.assertTrue(breaker.status()["state_error"])

    def test_an_unwritable_file_still_pauses_this_process(self):
        blocker = self.dir / "file"
        blocker.write_text("x")
        breaker = UsageBreaker(blocker / "pause.json", clock=self.wall)
        self.limit(breaker)
        self.assertEqual(breaker.state, STATE_PAUSED)
        self.assertTrue(breaker.status()["state_error"])


class QuotaTests(BreakerCase):
    EMAIL = "world@example.com"

    def write(self, percent, allowed=True, email=EMAIL):
        save_quota(self.dir / "quota.json", QuotaReading(
            read_at=self.wall(), account_fingerprint=account_fingerprint(email),
            plan_type="plus", usage_allowed=allowed,
            five_hour=QuotaWindow(percent, 300, None), weekly=QuotaWindow(9, 10080, None)))

    def quota_breaker(self, **kwargs):
        return self.breaker(quota_path=self.dir / "quota.json",
                            fingerprint=lambda: account_fingerprint(self.EMAIL), **kwargs)

    def test_observing_never_pauses(self):
        breaker = self.quota_breaker()
        self.write(99, allowed=False)
        self.assertFalse(breaker.poll(may_probe=True))
        self.assertEqual(breaker.status()["quota"]["five_hour_percent"], 99)

    def test_enforcing_pauses_at_85_and_reopens_on_a_fresh_low_reading(self):
        breaker = self.quota_breaker(control=CONTROL_ENFORCE)
        self.write(84.9)
        self.assertFalse(breaker.poll(may_probe=True))
        self.wall.advance(minutes=5)
        self.write(85)
        self.assertTrue(breaker.poll(may_probe=True))
        self.assertEqual(breaker.status()["reason"], "quota_high")
        self.wall.advance(minutes=5)
        self.write(2, allowed=False)
        self.assertTrue(breaker.poll(may_probe=True))
        self.wall.advance(minutes=5)
        self.write(2)
        self.assertFalse(breaker.poll(may_probe=True))
        self.assertEqual(breaker.state, STATE_OPEN)

    def test_a_lost_reading_falls_back_to_timed_probes(self):
        breaker = self.quota_breaker(control=CONTROL_ENFORCE)
        self.write(90)
        breaker.poll(may_probe=True)
        self.wall.advance(minutes=20)
        self.assertTrue(breaker.poll(may_probe=True))
        self.wall.advance(minutes=30)
        self.assertFalse(breaker.poll(may_probe=True))
        self.assertEqual(breaker.state, STATE_PROBING)

    def test_a_good_reading_does_not_cut_a_real_limit_short(self):
        breaker = self.quota_breaker(control=CONTROL_ENFORCE)
        self.write(1)
        self.limit(breaker)
        self.assertTrue(breaker.poll(may_probe=True))

    def test_another_accounts_reading_is_ignored(self):
        breaker = self.quota_breaker(control=CONTROL_ENFORCE)
        self.write(99, allowed=False, email="someone@example.com")
        self.assertFalse(breaker.poll(may_probe=True))
        self.assertEqual(breaker.status()["quota"]["state"], "unknown")


class ErrorCodeTests(BreakerCase):
    """真的 OpenAI SDK，对着本机的一个假服务端。"""

    def serve(self, status, code):
        hits = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append(1)
                self.rfile.read(int(self.headers.get("content-length", 0)))
                body = json.dumps({"error": {"code": code, "message": CANARY}}).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/v1", hits

    def run_once(self, client, breaker, name):
        ledger = UsageLedger(self.dir / name)
        meter = UsageMeter(ledger, world_id="w", protocol="openai_siwc", prices={}, breaker=breaker)
        with self.assertRaises(Exception):
            with meter.operation(PATH_GENERATION, "ena", "m"):
                openai_responses.complete_text(
                    MeteredClient(client, meter), model="m", instructions="s",
                    input_items=[{"role": "user", "content": "hi"}])
        rows, bad = ledger.read()
        self.assertEqual((len(rows), bad), (1, 0))
        text = "".join(p.read_text() for p in (self.dir / name).iterdir())
        self.assertNotIn(CANARY, text)
        self.assertNotIn(CANARY, json.dumps(breaker.status()))
        return rows[0]

    def test_http_errors_are_classified_and_sent_once(self):
        cases = (
            (429, CODE_USAGE_LIMIT, "usage_limited", CODE_USAGE_LIMIT, "usage_limited"),
            (503, "subscription_sharing_usage_unavailable", "server",
             "subscription_sharing_usage_unavailable", None),
            (403, CODE_NOT_ELIGIBLE, "auth", CODE_NOT_ELIGIBLE, "not_eligible"),
            (429, CANARY, "rate_limited", CODE_UNLISTED, None),
        )
        with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
            for index, (status, code, failure, listed, reason) in enumerate(cases):
                with self.subTest(status=status, code=listed):
                    url, hits = self.serve(status, code)
                    breaker = UsageBreaker(self.dir / f"p{index}.json", clock=self.wall)
                    row = self.run_once(
                        openai_responses.create_responses_client("t", base_url=url),
                        breaker, f"l{index}")
                    self.assertEqual(len(hits), 1, "SDK 不许自己重试")
                    self.assertEqual(
                        (row.failure, row.status_code, row.error_code), (failure, status, listed))
                    self.assertEqual(breaker.status()["reason"], reason)

    def test_a_paused_line_sends_nothing_and_writes_no_row(self):
        breaker = self.breaker()
        self.limit(breaker)
        plan = ScriptedPlan()
        ledger = UsageLedger(self.dir / "ledger")
        meter = UsageMeter(ledger, world_id="w", protocol="openai_siwc", prices={}, breaker=breaker)
        with self.assertRaises(UsagePaused):
            with meter.operation(PATH_GENERATION, "ena", "m"):
                MeteredClient(plan, meter).responses.create(stream=True)
        self.assertEqual((plan.calls, ledger.read()), (0, ([], 0)))

    def test_a_limit_inside_the_stream_counts_even_when_it_carries_usage(self):
        usage = SimpleNamespace(input_tokens=3, output_tokens=0)
        streams = {
            "failed": _failed(CODE_USAGE_LIMIT),
            "failed_with_usage": _failed(CODE_USAGE_LIMIT, usage),
            "error_event": [{"type": "error", "code": CODE_USAGE_LIMIT, "message": CANARY}],
        }
        for name, events in streams.items():
            with self.subTest(name=name):
                client = SimpleNamespace(
                    responses=SimpleNamespace(create=lambda events=events, **_kw: iter(events)))
                breaker = UsageBreaker(self.dir / f"{name}.json", clock=self.wall)
                row = self.run_once(client, breaker, name)
                self.assertEqual(row.failure, "usage_limited")
                self.assertEqual(breaker.state, STATE_PAUSED)


class _Generator(LineGenerator):
    name = "siwc-test"

    def __init__(self, speak):
        self._speak = speak

    def generate(self, context):
        return {"text": self._speak(context.character_id)}


class PlanWorldCase(WorkerTestCase):
    """真的世界、真的时钟 worker、真的计量器；只有套餐那头是替身。"""

    renewal = None

    def setUp(self):
        super().setUp()
        self.plan, self.judge = ScriptedPlan(), ScriptedPlan()
        self.usage = self.root.parent / "usage"
        self.breaker = self.new_breaker()

    def new_breaker(self):
        return UsageBreaker(self.usage / "siwc_pause.json", clock=self.wall)

    def adapters(self):
        ledger = UsageLedger(self.usage, clock=self.wall)

        def call(plan, path, character_id):
            meter = UsageMeter(ledger, world_id="nightcord", protocol="openai_siwc",
                               prices={}, breaker=self.breaker)
            with meter.operation(path, character_id, "m") as op:
                result = openai_responses.complete_text(
                    MeteredClient(plan, meter), model="m", instructions="s",
                    input_items=[{"role": "user", "content": "hi"}])
                op.settle(True)
                return result.text

        def judge(request):
            # 跟 router.judge 一样：调用失败被吞掉，变成一份"没判完"的结果。
            try:
                call(self.judge, PATH_JUDGE, request.character_id)
            except Exception:
                return {"drift_score": 0, "dimensions_complete": False}
            return {"drift_score": 0, "dimensions_complete": True, "confidence": 1.0}

        return RuntimeAdapters(
            auditor=RouterAuditor(judge),
            policy_factory=lambda state: AuthoredLinePolicy(
                _Generator(lambda cid: call(self.plan, PATH_GENERATION, cid)),
                recall=MemoryRecall(state)),
            usage_breaker=self.breaker,
            allowance_renewal=self.renewal,
        )

    def open_siwc(self, allowance=50):
        world = self.service.create("nightcord", _cold_state(), adapters=self.adapters(),
                                    clock=FAST, wall_clock=self.wall)
        world.clock_worker.start_cognition(allowance)
        return world

    def wake(self, world, name, minutes, character_id="mizuki"):
        self.schedule(world, name, minutes, character_id)

    def go(self, world, minutes):
        """把现实时间拨到开局后第 minutes 分钟，等世界跟上并处理完。"""
        self.wall.set(WALL + timedelta(minutes=minutes))
        wait_for(lambda: self.clock(world) >= _cold_clock() + timedelta(minutes=minutes)
                 and not world.runtime.agency.pending_due(), what=f"走到第 {minutes} 分钟")

    def spoken(self, world):
        return len(world.state.events.by_type(EventType.MESSAGE_SENT))


class WorldTests(PlanWorldCase):
    def test_a_limit_sends_one_request_then_none_and_nothing_is_said_late(self):
        world = self.open_siwc()
        self.plan.fail = LIMIT
        self.wake(world, "a", 5)
        for index in range(4):
            self.wake(world, f"b{index}", 10 + index, "ena")
        self.go(world, 20)
        self.assertEqual(self.plan.calls, 1)
        for name in ("a", "b0", "b3"):
            record = self.record(world, name)
            self.assertIs(record.outcome, AgencyOutcome.REJECTED_UNAVAILABLE)
            self.assertEqual(list(record.detail["causes"]), ["fault"])
            self.assertFalse(consumes_allowance(record))
        outcomes = {r["outcome"] for r in world.runtime.recent_outcomes()}
        self.assertNotIn("failed_retryable", outcomes, "撞限的那条当场收尾，不留到下一轮")
        status = world.clock_worker.status()
        self.assertEqual(status["usage_pause"]["reason"], "usage_limited")
        self.assertEqual(status["run_budget"]["used"], 0)
        self.assertEqual(status["clock_state"], "healthy")

        self.plan.fail = OK
        # 一口气补跑到第 20 分钟才撞限，所以第 50 分钟起才试探。
        self.wake(world, "c", 58)
        self.go(world, 55)
        self.assertEqual(self.plan.calls, 1, "没有到期就不试探")
        self.go(world, 59)
        self.assertEqual((self.plan.calls, self.spoken(world)), (2, 1), "只说新的这一句")
        self.assertEqual(self.breaker.state, STATE_OPEN)
        self.assertEqual(world.clock_worker.status()["cognition_causes"], [])

    def test_a_judge_limit_keeps_the_line_out_of_the_world(self):
        world = self.open_siwc()
        self.judge.fail = LIMIT
        self.wake(world, "a", 5)
        self.go(world, 6)
        self.assertEqual((self.plan.calls, self.judge.calls), (1, 1))
        self.assertEqual(self.spoken(world), 0)
        self.assertIs(self.record(world, "a").outcome, AgencyOutcome.REJECTED_UNAVAILABLE)

    def test_a_failed_probe_spends_one_request(self):
        world = self.open_siwc()
        self.plan.fail = LIMIT
        self.wake(world, "a", 5)
        for index in range(3):
            self.wake(world, f"p{index}", 50, "ena")
        self.go(world, 6)
        self.go(world, 49)
        self.go(world, 51)
        self.assertEqual(self.plan.calls, 2)
        self.assertIsNotNone(self.breaker.status()["next_probe_at"])

    def test_no_probe_after_stop(self):
        world = self.open_siwc()
        self.plan.fail = LIMIT
        self.wake(world, "a", 5)
        self.go(world, 6)
        world.clock_worker.stop_cognition()
        self.wake(world, "b", 60)
        self.go(world, 61)
        self.assertEqual((self.plan.calls, self.breaker.state), (1, STATE_PAUSED))

    def test_a_restarted_world_stays_paused_after_start(self):
        world = self.open_siwc()
        self.plan.fail = LIMIT
        self.wake(world, "a", 5)
        self.wake(world, "b", 15)
        self.go(world, 6)
        self.service.close("nightcord")
        self.breaker = self.new_breaker()
        world = self.service.restore("nightcord", adapters=self.adapters(), clock=FAST,
                                     wall_clock=self.wall)
        world.clock_worker.start_cognition(50)
        self.go(world, 16)
        self.assertEqual(self.plan.calls, 1)
        self.assertIs(self.record(world, "b").outcome, AgencyOutcome.REJECTED_UNAVAILABLE)

    def test_the_clock_fault_and_the_usage_fault_are_cleared_separately(self):
        world = self.open_siwc()
        self.plan.fail = LIMIT
        self.wake(world, "a", 5)
        self.go(world, 6)
        runtime = world.runtime
        runtime.begin_fault(wall=self.wall())
        runtime.clear_fault(wall=self.wall())
        self.assertIn("fault", world.clock_worker.status()["cognition_causes"])
        runtime.begin_fault(wall=self.wall())
        runtime.clear_fault(wall=self.wall(), source=FAULT_USAGE)
        self.assertIn("fault", world.clock_worker.status()["cognition_causes"])
        runtime.clear_fault(wall=self.wall())


def _cold_clock():
    from tests.test_clock_worker import CLOCK

    return CLOCK


if __name__ == "__main__":
    unittest.main()
