# tests/test_usage_api.py — 用量账本的 HTTP 边界（COST-1）
#
# 守的线：
#   1. 未登录拿不到汇总；observer 能看、不能设锚点；operator 能设；
#   2. 锚点的校验在边界上生效：字符串、布尔、NaN、未来、无时区一律 422；
#   3. 汇总里带着连续失败段和余额估算；
#   4. 阈值环境变量写错了，进程起不来。
#
# 运行: python -m unittest discover -s tests -p test_usage_api.py
import dataclasses
import os
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from tests.test_auth_api import ApiTestCase  # noqa: F401 - 只拿夹具，不重跑它的测试

from pns.interfaces import usage as usage_api
from pns.runtime import content_registry
from pns.runtime import usage_ledger as ul


def _failed(at, *, path=ul.PATH_GENERATION, card=None, world_id="yoake-mae"):
    return ul.LedgerRecord(
        at=at, world_id=world_id, character_id="kanade", path=path,
        model="mimo-v2.5-pro", protocol="anthropic", transport=ul.TRANSPORT_ERROR,
        failure=ul.FAILURE_PAYMENT, operation=ul.OPERATION_FAILED, usage=None,
        prices=None, cost_yuan=None, card=card,
    )


def _ok(at, *, path=ul.PATH_GENERATION, card=None, world_id="yoake-mae"):
    return ul.LedgerRecord(
        at=at, world_id=world_id, character_id="kanade", path=path,
        model="mimo-v2.5-pro", protocol="anthropic", transport=ul.TRANSPORT_RESPONSE,
        failure=None, operation=ul.OPERATION_OK, usage=ul.Usage(10, 0, 0, 5),
        prices=None, cost_yuan=None, card=card,
    )


class UsageApiTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        # 计费账户目录不读仓库里的 data/settings：空目录 = 只有内建 env 账户。
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = patch.object(content_registry, "SETTINGS_DIR", Path(tmp.name))
        settings.start()
        self.addCleanup(settings.stop)

    def test_summary_needs_a_principal(self):
        self.assertEqual(self.client.get("/api/usage/summary").status_code, 401)

    def test_observer_reads_but_cannot_set_the_anchor(self):
        observer = self.as_observer()
        self.assertEqual(observer.get("/api/usage/summary").status_code, 200)
        response = observer.post("/api/usage/balance-anchor", json={"balance_yuan": 99.42})
        self.assertEqual(response.status_code, 403)

    def test_operator_sets_the_anchor_and_summary_reports_it(self):
        operator = self.as_operator()
        response = operator.post("/api/usage/balance-anchor", json={"balance_yuan": 99.42})
        self.assertEqual(response.status_code, 200, response.text)
        balance = operator.get("/api/usage/summary").json()["balance"]
        self.assertEqual(balance["anchor"]["balance_yuan"], 99.42)
        self.assertEqual(balance["estimated_yuan"], 99.42)
        self.assertTrue(balance["anchor_before_ledger"])  # 账本还是空的

    def test_anchor_validation_happens_at_the_boundary(self):
        operator = self.as_operator()
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        for body in (
            {"balance_yuan": "100"},
            {"balance_yuan": True},
            {"balance_yuan": 2_000_000},
            {"balance_yuan": 100, "at": future},
            {"balance_yuan": 100, "at": "2026-10-08T12:00:00"},
        ):
            with self.subTest(body=body):
                response = operator.post("/api/usage/balance-anchor", json=body)
                self.assertEqual(response.status_code, 422, response.text)
        # Python 的 json 解析认 Infinity / NaN，所以它们真的会进到校验里。
        for raw in ('{"balance_yuan": Infinity}', '{"balance_yuan": NaN}'):
            with self.subTest(raw=raw):
                response = operator.post(
                    "/api/usage/balance-anchor", content=raw,
                    headers={"content-type": "application/json"},
                )
                self.assertEqual(response.status_code, 422, response.text)

    def test_failure_streak_is_in_the_summary(self):
        ledger = self.plane.usage_ledger
        now = datetime.now(timezone.utc)
        for minutes in range(6, 0, -1):
            ledger.append(_failed(now - timedelta(minutes=minutes)))
        streak = self.as_observer().get("/api/usage/summary").json()["failure_streak"]
        self.assertEqual(streak["consecutive"], 6)
        self.assertTrue(streak["alert"])
        self.assertEqual(streak["last_failure"], "payment")

    def test_days_is_bounded(self):
        observer = self.as_observer()
        self.assertEqual(observer.get("/api/usage/summary?days=0").status_code, 422)
        self.assertEqual(observer.get("/api/usage/summary?days=91").status_code, 422)

    def test_streak_ack_requires_auth_and_operate_scope(self):
        ledger = self.plane.usage_ledger
        now = datetime.now(timezone.utc)
        for minutes in range(6, 0, -1):
            ledger.append(_failed(now - timedelta(minutes=minutes)))
        since = (now - timedelta(minutes=6)).isoformat()
        self.assertEqual(
            self.client.post("/api/usage/failure-streak/ack", json={"since": since, "consecutive": 6}).status_code,
            401,
        )
        observer = self.as_observer()
        self.assertEqual(
            observer.post("/api/usage/failure-streak/ack", json={"since": since, "consecutive": 6}).status_code,
            403,
        )
        admin = self.as_admin()
        self.assertEqual(
            admin.post("/api/usage/failure-streak/ack", json={"since": since, "consecutive": 6}).status_code,
            200,
        )

    def test_streak_ack_persists_on_server_and_re_alerts_on_new_failure(self):
        ledger = self.plane.usage_ledger
        now = datetime.now(timezone.utc)
        for minutes in range(10, 4, -1):
            ledger.append(_failed(now - timedelta(minutes=minutes)))

        operator = self.as_operator()
        observer = self.as_observer()

        before = observer.get("/api/usage/summary").json()["failure_streak"]
        self.assertTrue(before["alert"])
        self.assertFalse(before["acknowledged"])

        ack_resp = operator.post(
            "/api/usage/failure-streak/ack",
            json={"since": before["since"], "consecutive": before["consecutive"]},
        )
        self.assertEqual(ack_resp.status_code, 200, ack_resp.text)

        # 换一个会话（模拟换设备/换浏览器）读汇总，同样看到 acknowledged=True，且 alert 语义不变
        after = observer.get("/api/usage/summary").json()["failure_streak"]
        self.assertTrue(after["alert"])
        self.assertTrue(after["acknowledged"])
        self.assertEqual(after["consecutive"], 6)

        # 新失败到达：consecutive 超过确认时，acknowledged 重新变回 False
        ledger.append(_failed(now - timedelta(minutes=3)))
        newer = observer.get("/api/usage/summary").json()["failure_streak"]
        self.assertTrue(newer["alert"])
        self.assertFalse(newer["acknowledged"])
        self.assertEqual(newer["consecutive"], 7)

    def test_streak_ack_validation_and_corrupt_file_fallback(self):
        operator = self.as_operator()
        now = datetime.now(timezone.utc)
        since = (now - timedelta(minutes=10)).isoformat()
        for body in (
            {"since": since},
            {"consecutive": 6},
            {"since": "2026-10-08T12:00:00", "consecutive": 6},
            {"since": since, "consecutive": 0},
            {"since": since, "consecutive": -1},
            {"since": since, "consecutive": True},
            {"since": since, "consecutive": "6"},
        ):
            with self.subTest(body=body):
                resp = operator.post("/api/usage/failure-streak/ack", json=body)
                self.assertEqual(resp.status_code, 422, resp.text)

        # 空请求体在没有活跃失败段时返回 409
        self.assertEqual(operator.post("/api/usage/failure-streak/ack").status_code, 409)

        # 有失败段后，空请求体自动确认当前段；确认文件损坏时回落为未确认
        ledger = self.plane.usage_ledger
        for minutes in range(6, 0, -1):
            ledger.append(_failed(now - timedelta(minutes=minutes)))
        self.assertEqual(operator.post("/api/usage/failure-streak/ack").status_code, 200)
        self.assertTrue(operator.get("/api/usage/summary").json()["failure_streak"]["acknowledged"])

        (ledger.root / ul.STREAK_ACK_FILE).write_text("{corrupt", encoding="utf-8")
        summary = operator.get("/api/usage/summary").json()["failure_streak"]
        self.assertTrue(summary["alert"])
        self.assertFalse(summary["acknowledged"])

    def _with_active_cards(self, gen_card: str, judge_card: str):
        base = self.registry
        models = dataclasses.replace(
            base.models,
            generation=dataclasses.replace(base.models.generation, card=gen_card),
            judge=dataclasses.replace(base.models.judge, card=judge_card),
        )
        switched = dataclasses.replace(base, models=models)
        self.plane._registry_provider = lambda: switched

    def test_summary_filters_failure_streak_by_active_cards_and_splits_lines(self):
        ledger = self.plane.usage_ledger
        now = datetime.now(timezone.utc)
        observer = self.as_observer()
        operator = self.as_operator()

        # 默认生效 env 卡：旧行 card=None 归 env
        for minutes in range(12, 6, -1):
            ledger.append(_failed(now - timedelta(minutes=minutes), card=None))
        s_env = observer.get("/api/usage/summary").json()
        self.assertEqual(s_env["failure_streak"]["consecutive"], 6)
        self.assertTrue(s_env["failure_streak"]["alert"])
        self.assertEqual(s_env["failure_streaks"]["generation"]["card"], "env")
        self.assertEqual(s_env["failure_streaks"]["judge"]["card"], "env")

        # 切到新卡后，旧 env 卡的失败不再亮
        self._with_active_cards("c-gen", "c-judge")
        s_switched = observer.get("/api/usage/summary").json()
        self.assertEqual(s_switched["failure_streak"]["consecutive"], 0)
        self.assertFalse(s_switched["failure_streak"]["alert"])
        self.assertEqual(s_switched["failure_streaks"]["generation"]["card"], "c-gen")
        self.assertEqual(s_switched["failure_streaks"]["judge"]["card"], "c-judge")

        # 判分卡连续失败 6 次后，生成卡成功一次不能清掉判分卡的告警
        for minutes in range(6, 0, -1):
            ledger.append(
                _failed(now - timedelta(minutes=minutes), path=ul.PATH_JUDGE, card="c-judge")
            )
        ledger.append(_ok(now - timedelta(seconds=10), path=ul.PATH_GENERATION, card="c-gen"))
        s_judge = observer.get("/api/usage/summary").json()
        self.assertEqual(s_judge["failure_streaks"]["generation"]["consecutive"], 0)
        self.assertEqual(s_judge["failure_streaks"]["judge"]["consecutive"], 6)
        self.assertEqual(s_judge["failure_streak"]["consecutive"], 6)
        self.assertTrue(s_judge["failure_streak"]["alert"])

        # ack 跟着新的活跃段走（无 body 确认当前判分段）
        self.assertEqual(operator.post("/api/usage/failure-streak/ack").status_code, 200)
        s_acked = observer.get("/api/usage/summary").json()
        self.assertTrue(s_acked["failure_streak"]["acknowledged"])

        # 再把判分卡切走：告警归零、不再亮
        self._with_active_cards("c-gen", "c-judge-2")
        s_after = observer.get("/api/usage/summary").json()
        self.assertEqual(s_after["failure_streak"]["consecutive"], 0)
        self.assertFalse(s_after["failure_streak"]["alert"])
        self.assertFalse(s_after["failure_streak"]["acknowledged"])

    def test_streak_ack_caps_consecutive_at_server_current_count(self):
        ledger = self.plane.usage_ledger
        now = datetime.now(timezone.utc)
        for minutes in range(10, 4, -1):
            ledger.append(_failed(now - timedelta(minutes=minutes)))

        operator = self.as_operator()
        observer = self.as_observer()
        before = observer.get("/api/usage/summary").json()["failure_streak"]
        self.assertEqual(before["consecutive"], 6)

        # 上报夸大的 consecutive=99999：服务器必须压到当前实际值 6
        resp = operator.post(
            "/api/usage/failure-streak/ack",
            json={"since": before["since"], "consecutive": 99999},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["consecutive"], 6)
        self.assertEqual(ul.load_streak_ack(ledger.root).consecutive, 6)
        self.assertTrue(observer.get("/api/usage/summary").json()["failure_streak"]["acknowledged"])

        # 再来一次新失败（第 7 次）：必须重新亮红（acknowledged=False）
        ledger.append(_failed(now - timedelta(minutes=3)))
        after = observer.get("/api/usage/summary").json()["failure_streak"]
        self.assertEqual(after["consecutive"], 7)
        self.assertTrue(after["alert"])
        self.assertFalse(after["acknowledged"])

    def test_streak_ack_keeps_smaller_reported_consecutive_when_newer_failures_exist(self):
        ledger = self.plane.usage_ledger
        now = datetime.now(timezone.utc)
        for minutes in range(10, 3, -1):
            ledger.append(_failed(now - timedelta(minutes=minutes)))

        operator = self.as_operator()
        observer = self.as_observer()
        current = observer.get("/api/usage/summary").json()["failure_streak"]
        self.assertEqual(current["consecutive"], 7)

        # 界面只看到 6 次并确认，但服务器已有 7 次：取 min(6, 7)=6，第 7 次仍未确认
        resp = operator.post(
            "/api/usage/failure-streak/ack",
            json={"since": current["since"], "consecutive": 6},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["consecutive"], 6)
        after = observer.get("/api/usage/summary").json()["failure_streak"]
        self.assertEqual(after["consecutive"], 7)
        self.assertFalse(after["acknowledged"])

    def test_streak_ack_rejects_mismatched_or_stale_since_with_409(self):
        ledger = self.plane.usage_ledger
        now = datetime.now(timezone.utc)
        operator = self.as_operator()

        # 当前没有活跃失败段时带 since/consecutive 返回 409，且不写确认文件
        resp_empty = operator.post(
            "/api/usage/failure-streak/ack",
            json={"since": (now - timedelta(minutes=10)).isoformat(), "consecutive": 6},
        )
        self.assertEqual(resp_empty.status_code, 409, resp_empty.text)
        self.assertIsNone(ul.load_streak_ack(ledger.root))

        # 有活跃段时，since 对不上返回 409，且不写确认文件
        for minutes in range(10, 4, -1):
            ledger.append(_failed(now - timedelta(minutes=minutes)))
        current = operator.get("/api/usage/summary").json()["failure_streak"]
        wrong_since = (datetime.fromisoformat(current["since"]) - timedelta(minutes=1)).isoformat()
        resp_mismatch = operator.post(
            "/api/usage/failure-streak/ack",
            json={"since": wrong_since, "consecutive": 6},
        )
        self.assertEqual(resp_mismatch.status_code, 409, resp_mismatch.text)
        self.assertIsNone(ul.load_streak_ack(ledger.root))

        # 同一时刻换时区写法（+08:00）视为同一个 since，允许确认
        beijing_since = datetime.fromisoformat(current["since"]).astimezone(ul.BEIJING).isoformat()
        resp_tz = operator.post(
            "/api/usage/failure-streak/ack",
            json={"since": beijing_since, "consecutive": 6},
        )
        self.assertEqual(resp_tz.status_code, 200, resp_tz.text)
        self.assertTrue(operator.get("/api/usage/summary").json()["failure_streak"]["acknowledged"])

        # 旧段恢复后进入新段：拿旧 since 来确认返回 409
        ledger.append(_ok(now - timedelta(minutes=3)))
        for minutes in range(2, 0, -1):
            ledger.append(_failed(now - timedelta(minutes=minutes)))
        resp_stale = operator.post(
            "/api/usage/failure-streak/ack",
            json={"since": current["since"], "consecutive": 6},
        )
        self.assertEqual(resp_stale.status_code, 409, resp_stale.text)

    def test_streak_ack_with_path_isolates_lines_and_keeps_other_line_alerting(self):
        ledger = self.plane.usage_ledger
        now = datetime.now(timezone.utc)
        self._with_active_cards("card-a", "card-b")
        operator = self.as_operator()
        observer = self.as_observer()

        # 同起点 T：生成卡 A 失败 10 次，判分卡 B 失败 6 次（奏 P2-1 + P2-2 反例）
        same_since = now - timedelta(minutes=20)
        for i in range(10):
            ledger.append(
                _failed(same_since + timedelta(minutes=i), path=ul.PATH_GENERATION, card="card-a")
            )
        for i in range(6):
            ledger.append(
                _failed(same_since + timedelta(minutes=i), path=ul.PATH_JUDGE, card="card-b")
            )

        # 非法 path 422
        for bad_path in ("warm", "unknown", "", 123):
            with self.subTest(bad_path=bad_path):
                bad = operator.post(
                    "/api/usage/failure-streak/ack",
                    json={"path": bad_path, "since": same_since.isoformat(), "consecutive": 6},
                )
                self.assertEqual(bad.status_code, 422, bad.text)

        # 确认生成线：只确认 (generation, card-a, T)，不串线确认判分线
        ack_gen = operator.post(
            "/api/usage/failure-streak/ack",
            json={"path": "generation", "card": "card-a", "since": same_since.isoformat(), "consecutive": 99},
        )
        self.assertEqual(ack_gen.status_code, 200, ack_gen.text)
        body = ack_gen.json()
        self.assertEqual(body["path"], "generation")
        self.assertEqual(body["card"], "card-a")
        self.assertEqual(body["consecutive"], 10)  # 取 min(99, 10)

        after_gen = observer.get("/api/usage/summary").json()
        self.assertTrue(after_gen["failure_streaks"]["generation"]["acknowledged"])
        self.assertTrue(after_gen["failure_streaks"]["judge"]["alert"])
        self.assertFalse(after_gen["failure_streaks"]["judge"]["acknowledged"])
        # 顶层切到未确认的判分线
        self.assertEqual(after_gen["failure_streak"]["consecutive"], 6)
        self.assertFalse(after_gen["failure_streak"]["acknowledged"])

        # 判分线用错 since 409
        wrong = operator.post(
            "/api/usage/failure-streak/ack",
            json={
                "path": "judge",
                "card": "card-b",
                "since": (same_since + timedelta(minutes=1)).isoformat(),
                "consecutive": 6,
            },
        )
        self.assertEqual(wrong.status_code, 409, wrong.text)

        # 旧前端不带 body：确认顶层那条未确认的判分线，且不覆盖生成线的确认
        ack_judge = operator.post("/api/usage/failure-streak/ack")
        self.assertEqual(ack_judge.status_code, 200, ack_judge.text)
        self.assertEqual(ack_judge.json()["path"], "judge")
        self.assertEqual(ack_judge.json()["card"], "card-b")
        self.assertEqual(ack_judge.json()["consecutive"], 6)

        after_both = observer.get("/api/usage/summary").json()
        self.assertTrue(after_both["failure_streaks"]["generation"]["acknowledged"])
        self.assertTrue(after_both["failure_streaks"]["judge"]["acknowledged"])
        self.assertTrue(after_both["failure_streak"]["acknowledged"])
        self.assertEqual(after_both["failure_streak"]["consecutive"], 10)

    def test_streak_ack_with_path_targets_that_line_even_when_other_line_is_top(self):
        """Both lines unacknowledged and alerting, generation is the top line: acking
        path=judge must record the judge segment, not the top-level one."""
        ledger = self.plane.usage_ledger
        now = datetime.now(timezone.utc)
        self._with_active_cards("card-a", "card-b")
        operator = self.as_operator()
        observer = self.as_observer()

        gen_since = now - timedelta(minutes=30)
        judge_since = now - timedelta(minutes=20)
        for i in range(10):
            ledger.append(_failed(gen_since + timedelta(minutes=i), path=ul.PATH_GENERATION, card="card-a"))
        for i in range(6):
            ledger.append(_failed(judge_since + timedelta(minutes=i), path=ul.PATH_JUDGE, card="card-b"))

        before = observer.get("/api/usage/summary").json()
        self.assertEqual(before["failure_streak"]["consecutive"], 10)

        ack = operator.post("/api/usage/failure-streak/ack", json={"path": "judge", "card": "card-b"})
        self.assertEqual(ack.status_code, 200, ack.text)
        self.assertEqual(ack.json()["path"], "judge")
        self.assertEqual(ack.json()["card"], "card-b")
        self.assertEqual(ack.json()["consecutive"], 6)

        after = observer.get("/api/usage/summary").json()
        self.assertTrue(after["failure_streaks"]["judge"]["acknowledged"])
        self.assertFalse(after["failure_streaks"]["generation"]["acknowledged"])
        self.assertFalse(after["failure_streak"]["acknowledged"])
        self.assertEqual(after["failure_streak"]["consecutive"], 10)

    def test_streak_ack_rejects_card_the_panel_showed_when_active_card_changed(self):
        """The panel showed card A's segment; the active card is now B with a segment
        starting at the same instant. Acking with card=A must not record B's segment."""
        ledger = self.plane.usage_ledger
        now = datetime.now(timezone.utc)
        operator = self.as_operator()
        observer = self.as_observer()
        since = now - timedelta(minutes=20)
        for i in range(6):
            ledger.append(_failed(since + timedelta(minutes=i), path=ul.PATH_GENERATION, card="card-a"))
            ledger.append(_failed(since + timedelta(minutes=i), path=ul.PATH_GENERATION, card="card-b"))

        self._with_active_cards("card-b", "card-j")
        summary = observer.get("/api/usage/summary").json()
        self.assertTrue(summary["failure_streak_ack_by_line"])

        stale = operator.post(
            "/api/usage/failure-streak/ack",
            json={"path": "generation", "card": "card-a", "since": since.isoformat(), "consecutive": 6},
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["detail"]["category"], "stale_streak_ack")
        after = observer.get("/api/usage/summary").json()
        self.assertFalse(after["failure_streaks"]["generation"]["acknowledged"])

        # 奏 round 3: a per-line ack without a card (omitted, null or empty) must not
        # fall through to the now-active card B.
        for missing in ({}, {"card": None}, {"card": ""}):
            with self.subTest(missing=missing):
                bare = operator.post(
                    "/api/usage/failure-streak/ack",
                    json={"path": "generation", "since": since.isoformat(), "consecutive": 6, **missing},
                )
                self.assertEqual(bare.status_code, 422, bare.text)
        self.assertFalse(observer.get("/api/usage/summary").json()["failure_streaks"]["generation"]["acknowledged"])

        ok = operator.post(
            "/api/usage/failure-streak/ack",
            json={"path": "generation", "card": "card-b", "since": since.isoformat(), "consecutive": 6},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["card"], "card-b")

    def test_summary_and_ack_keep_legacy_rows_for_existing_persistent_world(self):
        """奏 P3 反例：已存在的持久世界撞上旧模拟会话形态时，接口汇总与确认都必须计入。"""
        ledger = self.plane.usage_ledger
        now = datetime.now(timezone.utc)
        observer = self.as_observer()
        operator = self.as_operator()

        world_id = "20261008_120000_world_012345abcdef"
        world_dir = self.plane.root / world_id
        world_dir.mkdir(parents=True, exist_ok=True)
        (world_dir / self.plane.store.ARCHIVE_NAME).write_text("{}", encoding="utf-8")

        for minutes in range(10, 4, -1):
            ledger.append(_failed(now - timedelta(minutes=minutes), world_id=world_id))

        summary = observer.get("/api/usage/summary").json()
        self.assertEqual(summary["failure_streak"]["consecutive"], 6)
        self.assertTrue(summary["failure_streak"]["alert"])

        ack_resp = operator.post(
            "/api/usage/failure-streak/ack",
            json={
                "path": "generation",
                "card": summary["failure_streaks"]["generation"]["card"],
                "since": summary["failure_streaks"]["generation"]["since"],
                "consecutive": 6,
            },
        )
        self.assertEqual(ack_resp.status_code, 200, ack_resp.text)

        # 换一个不是已知持久世界的旧模拟会话 ID：正常拿到列表时排除，拿不到列表时保守计入
        sim_ledger_only = "20261008_120000_sim_abcdef012345"
        ledger.append(_ok(now - timedelta(minutes=3), world_id=world_id))
        for minutes in range(2, 0, -1):
            for sec in range(3):
                ledger.append(
                    _failed(
                        now - timedelta(minutes=minutes, seconds=sec),
                        world_id=sim_ledger_only,
                    )
                )
        s_listed = observer.get("/api/usage/summary").json()
        self.assertEqual(s_listed["failure_streak"]["consecutive"], 0)

        with patch.object(self.plane.store, "list_worlds", side_effect=OSError("disk error")):
            s_unavailable = observer.get("/api/usage/summary").json()
        self.assertEqual(s_unavailable["failure_streak"]["consecutive"], 6)
        self.assertTrue(s_unavailable["failure_streak"]["alert"])


class UsageSettingsTests(unittest.TestCase):
    def test_defaults(self):
        settings = usage_api.UsageSettings.from_env({})
        self.assertEqual((settings.failure_alert, settings.balance_warn_yuan), (6, 10.0))

    def test_bad_values_fail_loudly(self):
        for env in (
            {usage_api.FAILURE_ALERT_ENV: "6次"},
            {usage_api.FAILURE_ALERT_ENV: "0"},
            {usage_api.BALANCE_WARN_ENV: "十块"},
            {usage_api.BALANCE_WARN_ENV: "inf"},
        ):
            with self.subTest(env=env), self.assertRaises(usage_api.UsageSettingsError):
                usage_api.UsageSettings.from_env(env)

    def test_create_app_refuses_bad_thresholds(self):
        from pns.interfaces.app import create_app
        from pns.interfaces.composition import WorldControlPlane

        with patch.dict(os.environ, {usage_api.FAILURE_ALERT_ENV: "many"}):
            with self.assertRaises(usage_api.UsageSettingsError):
                create_app(WorldControlPlane())


if __name__ == "__main__":
    unittest.main()
