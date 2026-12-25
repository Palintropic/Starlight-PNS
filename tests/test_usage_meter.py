# tests/test_usage_meter.py — 用量计量的接线（COST-1）
#
# 守的线：
#   1. 生成、判分两条路都记账，记的模型名来自配置而不是响应；
#   2. 计量挂在 SDK 调用点：判分时 provider 抛 402，router.judge 会把它吞成
#      固定结果，但账本里照样是 failure=payment；
#   3. HTTP 200 但没有可用结果（没文本、判分不是 JSON）记 unusable，不让
#      连续失败归零；截断记 truncated；
#   4. 计量对调用结果透明：同一个响应原样返回，同一个异常原样抛出；
#   5. 账本写不进去时世界照常拿到结果；
#   6. 账本和汇总里没有异常或响应带来的任何字符串；
#   7. 每行账记着发出请求的那条线路、它的计费账户、上游主机和账户倍率（CFG-1
#      §8.3），取自建 client 的同一份快照；花费乘过倍率；判分跟随生成时，线路
#      仍是判分、账户、主机和倍率是生成那边的。
#
# 运行: python -m unittest discover -s tests -p test_usage_meter.py
import dataclasses
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (str(REPO_ROOT), str(REPO_ROOT / "scripts")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import anthropic  # noqa: E402
import httpx2  # noqa: E402

from pns.interfaces.composition import WorldControlPlane  # noqa: E402
from pns.models.action import ActionId  # noqa: E402
from pns.runtime.autonomy.audit import AuditRequest  # noqa: E402
from pns.runtime.autonomy.generation import GenerationError  # noqa: E402
from pns.runtime.provider_settings import AccountCatalog, Line, Secret, env_account  # noqa: E402
from pns.runtime.reload import BOUNDARY  # noqa: E402
from pns.runtime import usage_ledger as ul  # noqa: E402

KEY = "sk-meter-canary-0123456789"
ROUTER_MARK = "监督者Router"
from pns.logic.router import DIMENSION_KEYS  # noqa: E402

VERDICT = json.dumps(
    {
        "drift_score": 1, "confidence": 0.9, "drift_type": "无", "reason": "ok",
        "dimensions": {key: {"score": 1, "reason": "像"} for key in DIMENSION_KEYS},
    },
    ensure_ascii=False,
)


class _Block:
    def __init__(self, text):
        self.text = text


def _response(text, *, usage=None, stop_reason="end_turn", model=KEY):
    return SimpleNamespace(
        content=[_Block(text)] if text is not None else [],
        stop_reason=stop_reason,
        usage=usage,
        model=model,  # 响应里的 model 字段不可信，不许进账本
    )


def _usage(fresh=120, cached=3000, out=40):
    return SimpleNamespace(
        input_tokens=fresh, output_tokens=out,
        cache_read_input_tokens=cached, cache_creation_input_tokens=None,
    )


def _status_error(code):
    response = httpx2.Response(code, request=httpx2.Request("POST", "http://x"))
    error = anthropic.APIStatusError(KEY, response=response, body={"error": {"message": KEY}})
    return error


class _Messages:
    def __init__(self, provider):
        self._provider = provider

    def create(self, *, system="", **kwargs):
        kind = "judge" if ROUTER_MARK in system else "generate"
        behaviour = self._provider.behaviour[kind]
        if isinstance(behaviour, BaseException):
            raise behaviour
        return behaviour


class FakeClient:
    def __init__(self):
        self.messages = _Messages(self)
        self.behaviour = {
            "generate": _response("今天也在这里哦", usage=_usage()),
            "judge": _response(VERDICT, usage=_usage(fresh=500, cached=0, out=80)),
        }
        self.other = "passthrough"


class MeterWiringTest(unittest.TestCase):
    def setUp(self):
        self.registry = BOUNDARY.active()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = patch.dict(os.environ, {self.registry.models.env_key_name: KEY})
        env.start()
        self.addCleanup(env.stop)
        self.client = FakeClient()
        self.ledger = ul.UsageLedger(
            self.tmp / "usage", clock=lambda: datetime(2026, 10, 8, 14, tzinfo=timezone.utc)
        )
        self.plane = WorldControlPlane(
            root=self.tmp / "worlds",
            client_factory=lambda *a, **k: self.client,
            usage_ledger=self.ledger,
        )
        self._wire(self.registry)

    def _wire(self, registry):
        self.registry = registry
        adapters = self.plane.build_adapters(registry, world_id="yoake-mae")
        self.judge = adapters.auditor._judge
        self.call_model = self._call_model_of(self.plane, adapters)

    def _call_model_of(self, plane, adapters):
        state = plane.new_session_state(
            world_id="w", scene_id=self.registry.default_scene,
            character_ids=["kanade"], registry=self.registry,
        )
        return adapters.policy_factory(state)._generator._call

    def generate(self):
        return self.call_model("kanade", self.registry.scene(None), [{"role": "user", "content": "在吗"}])

    def audit(self):
        return self.judge(
            AuditRequest(
                character_id="mafuyu", proposal_id="p1", payload={"text": "嗯。"},
                action_id=ActionId.SPEAK_HERE,
                now=datetime(2026, 10, 8, 23, tzinfo=timezone.utc),
            )
        )

    def rows(self):
        records, corrupt = self.ledger.read()
        self.assertEqual(corrupt, 0)
        return records

    def test_generation_and_judge_are_both_recorded(self):
        self.generate()
        self.audit()
        gen, judge = self.rows()
        models = self.registry.models
        self.assertEqual((gen.path, gen.character_id, gen.world_id), ("generation", "kanade", "yoake-mae"))
        self.assertEqual((judge.path, judge.character_id), ("judge", "mafuyu"))
        self.assertEqual(gen.model, models.generator_model)
        self.assertEqual(judge.model, models.evaluator_model)
        self.assertEqual(gen.usage, ul.Usage(120, 0, 3000, 40))
        self.assertEqual((gen.operation, judge.operation), ("ok", "ok"))
        self.assertIsNotNone(gen.cost_yuan)

    def _panel_models(self, *, follows):
        models = self.registry.models
        generation = Line(
            name="generation", account="gen-acct", api_format="anthropic",
            base_url="https://gen.example/anthropic", model=models.generator_model,
            token=Secret(KEY), provider="mimo", card="c-gen",
        )
        judge = dataclasses.replace(generation, name="judge", model=models.evaluator_model)
        if not follows:
            judge = dataclasses.replace(
                judge, account="judge-acct", base_url="https://judge.example/anthropic",
                provider="deepseek", card="c-judge",
            )
        models = dataclasses.replace(models, generation=generation, judge=judge, source="panel")
        base = env_account(created_at="2026-10-25T00:00:00+00:00")
        accounts = AccountCatalog(accounts={
            "env": base,
            "gen-acct": dataclasses.replace(base, account_id="gen-acct", kind="mimo", multiplier="1.5"),
            "judge-acct": dataclasses.replace(base, account_id="judge-acct", kind="deepseek", multiplier="0.8"),
        })
        return dataclasses.replace(self.registry, models=models, accounts=accounts)

    def assertCost(self, row, multiplier):
        base = ul.estimate_cost(row.usage, row.prices)
        self.assertIsNotNone(base)
        self.assertAlmostEqual(row.cost_yuan, base * multiplier, places=12)

    def test_rows_name_their_line_account_and_host(self):
        self.generate()
        self.audit()
        gen, judge = self.rows()
        env_host = self.registry.models.generation.host
        self.assertTrue(env_host)
        self.assertEqual((gen.line, gen.account, gen.host, gen.multiplier), ("generation", "env", env_host, "1"))
        self.assertEqual((judge.line, judge.account, judge.host, judge.multiplier), ("judge", "env", env_host, "1"))
        self.assertEqual((gen.card, judge.card), ("env", "env"))
        self.assertCost(gen, 1)

        # 两条线路账户、主机、倍率都不同：任何一个字段串到另一条线路上都对不上。
        env_registry = self.registry
        self._wire(self._panel_models(follows=False))
        self.generate()
        self.audit()
        gen, judge = self.rows()[2:]
        self.assertEqual((gen.path, gen.line, gen.account, gen.host, gen.multiplier),
                         ("generation", "generation", "gen-acct", "gen.example", "1.5"))
        self.assertEqual((judge.path, judge.line, judge.account, judge.host, judge.multiplier),
                         ("judge", "judge", "judge-acct", "judge.example", "0.8"))
        self.assertEqual((gen.card, judge.card), ("c-gen", "c-judge"))
        self.assertCost(gen, 1.5)

        self.registry = env_registry
        self._wire(self._panel_models(follows=True))
        self.audit()
        judge = self.rows()[-1]
        self.assertEqual((judge.line, judge.account, judge.host, judge.multiplier),
                         ("judge", "gen-acct", "gen.example", "1.5"))
        # 跟随时判分行的 line 是 judge，card 是实际用的那张生成卡片。
        self.assertEqual(judge.card, "c-gen")
        # 新字段读回来照样在。
        reread = self.rows()[-1]
        self.assertEqual(reread.card, "c-gen")

    def test_judge_payment_failure_is_seen_although_router_swallows_it(self):
        self.client.behaviour["judge"] = _status_error(402)
        result = self.audit()
        self.assertEqual(result["drift_type"], "error")  # router.judge 自己吞掉了
        (row,) = self.rows()
        self.assertEqual(
            (row.transport, row.failure, row.operation, row.cost_yuan),
            ("error", "payment", "failed", None),
        )

    def test_generation_failure_reraises_the_same_exception(self):
        error = _status_error(402)
        self.client.behaviour["generate"] = error
        with self.assertRaises(Exception) as caught:
            self.generate()
        self.assertIs(caught.exception, error)
        (row,) = self.rows()
        self.assertEqual((row.failure, row.operation), ("payment", "failed"))

    def test_http_200_without_text_is_unusable_and_does_not_reset(self):
        self.client.behaviour["generate"] = _status_error(402)
        with self.assertRaises(Exception):
            self.generate()
        self.client.behaviour["generate"] = _response(None, usage=_usage())
        with self.assertRaises(Exception):
            self.generate()
        self.client.behaviour["judge"] = _response("不是 JSON", usage=_usage())
        self.audit()
        rows = self.rows()
        self.assertEqual([r.operation for r in rows], ["failed", "unusable", "unusable"])
        self.assertEqual(ul.failure_streak(rows)["consecutive"], 3)

    def test_structurally_empty_verdict_is_unusable(self):
        # 合法 JSON，但没有七维：router.judge 会补出默认字段，世界照样不接受。
        self.client.behaviour["judge"] = _response("{}", usage=_usage())
        result = self.audit()
        self.assertFalse(result["dimensions_complete"])
        (row,) = self.rows()
        self.assertEqual(row.operation, "unusable")

    def test_concurrent_operations_do_not_cross(self):
        import threading

        from pns.interfaces.usage_meter import MeteredClient, UsageMeter

        barrier = threading.Barrier(2)

        class Slow:
            def __init__(self):
                self.messages = self

            def create(self, *, tag, **kwargs):
                barrier.wait(timeout=5)
                return _response("x", usage=_usage(fresh=tag, cached=0, out=tag))

        meter = UsageMeter(self.ledger, world_id="w", protocol="anthropic", prices={})
        wrapped = MeteredClient(Slow(), meter)

        def worker(character, tag):
            with meter.operation("generation", character, "m") as op:
                wrapped.messages.create(tag=tag)
                op.settle(True)

        threads = [
            threading.Thread(target=worker, args=("kanade", 11)),
            threading.Thread(target=worker, args=("mafuyu", 22)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        by_character = {r.character_id: r.usage.fresh_input for r in self.rows()}
        self.assertEqual(by_character, {"kanade": 11, "mafuyu": 22})

    def test_truncation_is_recorded_and_billed(self):
        self.client.behaviour["generate"] = _response("说到一半", usage=_usage(), stop_reason="max_tokens")
        with self.assertRaises(GenerationError):
            self.generate()
        (row,) = self.rows()
        self.assertEqual(row.operation, "truncated")
        self.assertIsNotNone(row.cost_yuan)

    def test_budget_spent_on_thinking_alone_is_truncation(self):
        # MiMo 把整个 max_tokens 花在 thinking 块上：没有正文，但这是截断，
        # 不是"通了但结果不能用"。
        thinking_only = SimpleNamespace(
            content=[SimpleNamespace(type="thinking", thinking="嗯……")],
            stop_reason="max_tokens", usage=_usage(out=1024), model=KEY,
        )
        self.client.behaviour["generate"] = thinking_only
        with self.assertRaises(GenerationError) as caught:
            self.generate()
        self.assertTrue(caught.exception.retryable)
        (row,) = self.rows()
        self.assertEqual(row.operation, "truncated")

    def test_response_passes_through_unchanged(self):
        self.assertEqual(self.generate(), "今天也在这里哦")
        self.assertEqual(self.audit()["drift_type"], "无")

    def test_unwritable_ledger_does_not_change_results(self):
        blocker = self.tmp / "blocked"
        blocker.write_text("x")
        plane = WorldControlPlane(
            root=self.tmp / "worlds2",
            client_factory=lambda *a, **k: self.client,
            usage_ledger=ul.UsageLedger(blocker / "usage"),
        )
        adapters = plane.build_adapters(self.registry, world_id="w")
        call_model = self._call_model_of(plane, adapters)
        with patch("sys.stderr"):
            text = call_model("kanade", self.registry.scene(None), [{"role": "user", "content": "在吗"}])
        self.assertEqual(text, "今天也在这里哦")
        self.assertEqual(plane.usage_ledger.write_failures, 1)

    def test_nothing_from_the_provider_reaches_the_ledger(self):
        self.generate()
        self.client.behaviour["judge"] = _status_error(402)
        self.audit()
        hostile = type(KEY, (RuntimeError,), {"status_code": 402})(KEY)
        self.client.behaviour["generate"] = hostile
        with self.assertRaises(Exception):
            self.generate()
        for path in (self.tmp / "usage").glob("*.jsonl"):
            self.assertNotIn(KEY, path.read_text())
        summary = ul.summarize(self.ledger, days=1, anchor=None)
        self.assertNotIn(KEY, json.dumps(summary))
        self.assertEqual(self.rows()[-1].failure, "unknown")

    def test_other_client_attributes_pass_through(self):
        from pns.interfaces.usage_meter import MeteredClient, UsageMeter

        meter = UsageMeter(self.ledger, world_id="w", protocol="anthropic", prices={})
        wrapped = MeteredClient(self.client, meter)
        self.assertEqual(wrapped.other, "passthrough")
        # 没有 operation 上下文的调用照常放行、不记账。
        wrapped.messages.create(system="", messages=[])
        self.assertEqual(self.rows(), [])

    def test_meter_tags_world_and_simulate_source(self):
        from pns.interfaces.usage_meter import MeteredClient, UsageMeter

        self.generate()
        self.audit()
        world_rows = self.rows()
        self.assertEqual([r.source for r in world_rows], [ul.SOURCE_WORLD, ul.SOURCE_WORLD])

        sim_meter = UsageMeter(
            self.ledger, world_id="20261008_120000_nightcord_0123456789ab",
            protocol="anthropic", prices={}, source=ul.SOURCE_SIMULATE,
        )
        sim_client = MeteredClient(self.client, sim_meter)
        with sim_meter.operation("generation", "kanade", "m") as op:
            sim_client.messages.create(system="", messages=[])
            op.settle(True)
        self.assertEqual(self.rows()[-1].source, ul.SOURCE_SIMULATE)


if __name__ == "__main__":
    unittest.main()
