# tests/test_usage_ledger.py — 用量账本的纯函数部分（COST-1）
#
# 守的线：
#   1. 两种协议的 usage 口径：MiMo/anthropic 的 input_tokens 不含缓存命中；
#      openai 的 prompt_tokens 含 cached_tokens，且 cached 不能大于 prompt；
#   2. 拿不到就是 null 不是 0：形状不对、null、bool、负数、没定价都不算成 0；
#   3. 失败分类是封闭枚举，异常里的任何字符串都出不来；
#   4. 只有 operation=ok 能让连续失败归零，读账按 at 排序不按行序；
#   5. 账本按北京日期分文件，截断的尾行跳过并计数，并发追加不串行；
#   6. 余额锚点的校验与估算。
#
# 运行: python -m unittest discover -s tests -p test_usage_ledger.py
import json
import random
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import anthropic
import httpx
import httpx2
import openai

from pns.runtime import usage_ledger as ul

KEY = "sk-test-0123456789abcdef"
MIMO_PRO = ul.Prices(input=3.0, cache_write=0.0, cache_read=0.025, output=6.0)
UTC = timezone.utc


def _at(hour, minute=0, day=8):
    return datetime(2026, 10, day, hour, minute, tzinfo=UTC)


def _record(at, *, operation=ul.OPERATION_OK, transport=ul.TRANSPORT_RESPONSE,
            failure=None, usage=ul.Usage(100, 0, 900, 50), prices=MIMO_PRO,
            character="kanade", path=ul.PATH_GENERATION, world="yoake-mae",
            card=None, source=None):
    kwargs = {"card": card}
    if source is not None:
        kwargs["source"] = source
    return ul.LedgerRecord(
        at=at, world_id=world, character_id=character, path=path,
        model="mimo-v2.5-pro", protocol="anthropic", transport=transport,
        failure=failure, operation=operation, usage=usage, prices=prices,
        cost_yuan=ul.estimate_cost(usage, prices),
        **kwargs,
    )


def _failed(at, failure=ul.FAILURE_PAYMENT, *, path=ul.PATH_GENERATION,
            world="yoake-mae", card=None, source=None):
    return _record(at, operation=ul.OPERATION_FAILED, transport=ul.TRANSPORT_ERROR,
                   failure=failure, usage=None, path=path, world=world, card=card,
                   source=source)


def _status_error(code, sdk="anthropic"):
    if sdk == "anthropic":
        response = httpx2.Response(code, request=httpx2.Request("POST", "http://x"))
        return anthropic.APIStatusError(KEY, response=response, body={"error": KEY})
    response = httpx.Response(code, request=httpx.Request("POST", "http://x"))
    return openai.APIStatusError(KEY, response=response, body={"error": KEY})


class AnthropicUsageTest(unittest.TestCase):
    def test_mimo_cache_read_is_on_top_of_input_tokens(self):
        usage = ul.normalize_usage(
            "anthropic",
            SimpleNamespace(input_tokens=200, output_tokens=150,
                            cache_read_input_tokens=9800,
                            cache_creation_input_tokens=None),
        )
        self.assertEqual(usage, ul.Usage(200, 0, 9800, 150))
        # 200×3 + 9800×0.025 + 150×6 = 600 + 245 + 900 = 1745 元/百万
        self.assertAlmostEqual(ul.estimate_cost(usage, MIMO_PRO), 0.001745)

    def test_missing_cache_creation_counts_as_zero(self):
        usage = ul.normalize_usage(
            "anthropic", {"input_tokens": 1, "output_tokens": 2, "cache_read_input_tokens": 3}
        )
        self.assertEqual(usage, ul.Usage(1, 0, 3, 2))

    def test_null_cache_read_means_no_cache_hit(self):
        # 生产实测（10-09）：MiMo 没命中缓存时这一项是 null。
        usage = ul.normalize_usage(
            "anthropic",
            {"input_tokens": 1, "output_tokens": 2, "cache_read_input_tokens": None},
        )
        self.assertEqual(usage, ul.Usage(1, 0, 0, 2))

    def test_a_missing_cache_read_key_is_still_malformed(self):
        self.assertIsNone(
            ul.normalize_usage("anthropic", {"input_tokens": 1, "output_tokens": 2})
        )

    def test_malformed_values_make_the_whole_usage_unknown(self):
        good = {"input_tokens": 1, "output_tokens": 2, "cache_read_input_tokens": 3}
        for key in good:
            for bad in (True, -1, "5", 1.0, None):
                if key == "cache_read_input_tokens" and bad is None:
                    continue  # null 是"没命中"，单独测
                with self.subTest(key=key, bad=bad):
                    self.assertIsNone(ul.normalize_usage("anthropic", {**good, key: bad}))
        self.assertIsNone(ul.normalize_usage("anthropic", None))
        self.assertIsNone(ul.normalize_usage("anthropic", {"output_tokens": 2}))


class OpenAIUsageTest(unittest.TestCase):
    def test_cached_tokens_are_subtracted_not_double_counted(self):
        usage = ul.normalize_usage(
            "openai",
            {"prompt_tokens": 10000, "completion_tokens": 40,
             "prompt_tokens_details": {"cached_tokens": 9800}},
        )
        self.assertEqual(usage, ul.Usage(200, 0, 9800, 40))

    def test_cached_larger_than_prompt_is_rejected(self):
        usage = ul.normalize_usage(
            "openai",
            {"prompt_tokens": 100, "completion_tokens": 10,
             "prompt_tokens_details": {"cached_tokens": 200}},
        )
        self.assertIsNone(usage)

    def test_missing_details_means_no_cache(self):
        self.assertEqual(
            ul.normalize_usage("openai", {"prompt_tokens": 7, "completion_tokens": 3}),
            ul.Usage(7, 0, 0, 3),
        )
        self.assertEqual(
            ul.normalize_usage("openai", {"prompt_tokens": 7, "completion_tokens": 3,
                                          "prompt_tokens_details": None}),
            ul.Usage(7, 0, 0, 3),
        )

    def test_bool_cached_tokens_is_malformed(self):
        self.assertIsNone(
            ul.normalize_usage("openai", {"prompt_tokens": 7, "completion_tokens": 3,
                                          "prompt_tokens_details": {"cached_tokens": True}})
        )


class PriceTableTest(unittest.TestCase):
    def test_parses_and_freezes(self):
        table = ul.parse_price_table(
            {"mimo-v2.5-pro": {"input": 3, "cache_write": 0, "cache_read": 0.025, "output": 6}}
        )
        self.assertEqual(table["mimo-v2.5-pro"], MIMO_PRO)
        with self.assertRaises(TypeError):
            table["x"] = MIMO_PRO

    def test_none_is_empty(self):
        self.assertEqual(dict(ul.parse_price_table(None)), {})

    def test_rejects_bad_shapes(self):
        full = {"input": 1, "cache_write": 0, "cache_read": 0.1, "output": 2}
        for bad in (
            [],
            {"m": []},
            {"m": {k: v for k, v in full.items() if k != "output"}},
            {"m": {**full, "extra": 1}},
            {"m": {**full, "input": -1}},
            {"m": {**full, "input": True}},
            {"m": {**full, "input": "3"}},
            {"m": {**full, "input": float("nan")}},
            {"m": {**full, "input": float("inf")}},
            {"": full},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ul.parse_price_table(bad)

    def test_unpriced_model_costs_none_not_zero(self):
        self.assertIsNone(ul.estimate_cost(ul.Usage(1, 0, 0, 1), None))
        self.assertIsNone(ul.estimate_cost(None, MIMO_PRO))


class ClassifyFailureTest(unittest.TestCase):
    def test_status_codes_map_to_fixed_categories(self):
        cases = {
            401: ul.FAILURE_AUTH, 403: ul.FAILURE_AUTH, 402: ul.FAILURE_PAYMENT,
            429: ul.FAILURE_RATE_LIMITED, 400: ul.FAILURE_BAD_REQUEST,
            500: ul.FAILURE_SERVER, 503: ul.FAILURE_SERVER, 418: ul.FAILURE_UNKNOWN,
        }
        for sdk in ("anthropic", "openai"):
            for code, expected in cases.items():
                with self.subTest(sdk=sdk, code=code):
                    self.assertEqual(ul.classify_failure(_status_error(code, sdk)), expected)

    def test_connection_and_timeout_are_network(self):
        request = httpx2.Request("POST", "http://x")
        self.assertEqual(
            ul.classify_failure(anthropic.APITimeoutError(request=request)), ul.FAILURE_NETWORK
        )
        self.assertEqual(
            ul.classify_failure(
                openai.APIConnectionError(request=httpx.Request("POST", "http://x"))
            ),
            ul.FAILURE_NETWORK,
        )

    def test_non_int_status_code_is_unknown(self):
        error = _status_error(402)
        for bad in (KEY, "402", True, 402.0, None):
            error.status_code = bad
            with self.subTest(bad=bad):
                self.assertEqual(ul.classify_failure(error), ul.FAILURE_UNKNOWN)

    def test_foreign_exceptions_carry_nothing_out(self):
        hostile = type(KEY, (RuntimeError,), {"status_code": 402})(KEY)
        category = ul.classify_failure(hostile)
        self.assertEqual(category, ul.FAILURE_UNKNOWN)
        self.assertIn(category, ul.FAILURES)

    def test_every_result_is_in_the_closed_set(self):
        for error in (_status_error(402), ValueError(KEY), KeyboardInterrupt()):
            self.assertIn(ul.classify_failure(error), ul.FAILURES)


class FailureStreakTest(unittest.TestCase):
    def test_only_operation_ok_resets(self):
        records = [
            _record(_at(1)),
            _failed(_at(2)),
            _record(_at(3), operation=ul.OPERATION_UNUSABLE),
            _record(_at(4), operation=ul.OPERATION_TRUNCATED),
            _failed(_at(5)),
        ]
        streak = ul.failure_streak(records)
        self.assertEqual(streak["consecutive"], 4)
        self.assertEqual(streak["since"], _at(2).isoformat())
        self.assertEqual(streak["last_failure"], ul.FAILURE_PAYMENT)

    def test_unusable_last_reports_operation(self):
        streak = ul.failure_streak([_record(_at(1), operation=ul.OPERATION_UNUSABLE)])
        self.assertEqual(streak["last_failure"], ul.OPERATION_UNUSABLE)

    def test_ok_after_failures_clears(self):
        streak = ul.failure_streak([_failed(_at(1)), _record(_at(2))])
        self.assertEqual(streak, {"consecutive": 0, "since": None, "last_failure": None})


class LedgerFileTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "usage"
        self.ledger = ul.UsageLedger(self.root, clock=lambda: _at(14))

    def tearDown(self):
        self._tmp.cleanup()

    def test_files_split_on_beijing_midnight(self):
        self.ledger.append(_record(datetime(2026, 10, 8, 15, 59, tzinfo=UTC)))
        self.ledger.append(_record(datetime(2026, 10, 8, 16, 1, tzinfo=UTC)))
        self.assertEqual(
            sorted(p.name for p in self.root.glob("*.jsonl")),
            ["2026-10-08.jsonl", "2026-10-09.jsonl"],
        )

    def test_round_trip_keeps_only_listed_fields(self):
        record = _record(_at(3))
        self.ledger.append(record)
        line = json.loads((self.root / "2026-10-08.jsonl").read_text().strip())
        self.assertEqual(
            set(line),
            {"at", "world_id", "character_id", "path", "model", "protocol", "transport",
             "failure", "operation", "fresh_input", "cache_write", "cache_read", "output",
             "prices", "cost_yuan"},
        )
        records, corrupt = self.ledger.read()
        self.assertEqual((records, corrupt), ([record], 0))

    def test_truncated_tail_line_is_skipped_and_counted(self):
        self.ledger.append(_record(_at(1)))
        self.ledger.append(_record(_at(2)))
        path = self.root / "2026-10-08.jsonl"
        path.write_text(path.read_text() + '{"at": "2026-10-08T03:00:00+00:00", "wor')
        records, corrupt = self.ledger.read()
        self.assertEqual(len(records), 2)
        self.assertEqual(corrupt, 1)

    def test_rows_with_foreign_values_are_corrupt_not_trusted(self):
        self.ledger.append(_record(_at(1)))
        path = self.root / "2026-10-08.jsonl"
        row = json.loads(path.read_text())
        bad_rows = [
            {**row, "failure": KEY},
            {**row, "operation": "great"},
            {**row, "at": "2026-10-08T01:00:00"},
            {**row, "fresh_input": True},
            {**row, "cost_yuan": "1"},
        ]
        path.write_text("".join(json.dumps(r) + "\n" for r in bad_rows))
        records, corrupt = self.ledger.read()
        self.assertEqual((records, corrupt), ([], len(bad_rows)))

    def test_read_sorts_by_at_not_by_line_order(self):
        # 两次并发调用：失败的那次先写进文件，但成功那次的 at 更早。
        self.ledger.append(_failed(_at(5)))
        self.ledger.append(_record(_at(4)))
        records, _ = self.ledger.read()
        self.assertEqual([r.at for r in records], [_at(4), _at(5)])
        # 按行序会把 ok 当成最后一行而归零；按 at 才知道失败在后面。
        self.assertEqual(ul.failure_streak(records)["consecutive"], 1)

    def test_concurrent_appends_produce_whole_lines(self):
        def worker(n):
            for i in range(50):
                self.ledger.append(_record(_at(1, minute=i % 60), character=f"c{n}"))

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        records, corrupt = self.ledger.read()
        self.assertEqual((len(records), corrupt), (400, 0))

    def test_unwritable_root_counts_failure_and_does_not_raise(self):
        blocker = Path(self._tmp.name) / "blocked"
        blocker.write_text("not a directory")
        ledger = ul.UsageLedger(blocker / "usage")
        import contextlib
        import io

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertFalse(ledger.append(_record(_at(1))))
        self.assertEqual(ledger.write_failures, 1)
        self.assertEqual(err.getvalue().strip(), ul.LEDGER_WRITE_FAILED)


class ProvenanceFieldsTest(unittest.TestCase):
    """CFG-1 §8.3 / §11.9：line / account / host / multiplier 可选；旧行照读，新行旧读取器照读。"""

    AT = datetime(2026, 10, 26, 15, tzinfo=timezone.utc)

    def test_new_fields_round_trip_and_old_rows_still_read(self):
        from dataclasses import replace

        old = _record(self.AT)
        new = replace(old, line="judge", account="ds", host="judge.example", multiplier="1.2")
        self.assertEqual(ul._record_from_dict(json.loads(json.dumps(new.to_dict()))), new)
        old_row = old.to_dict()
        fields = {"line", "account", "host", "multiplier"}
        self.assertFalse(fields & set(old_row))
        self.assertEqual(ul._record_from_dict(old_row), old)
        # 旧读取器只认它知道的键：去掉新键之后，其余每个键的值和类型都没变。
        new_row = new.to_dict()
        self.assertEqual({k: v for k, v in new_row.items() if k not in fields}, old_row)
        self.assertIsInstance(new_row["cost_yuan"], (float, type(None)))

    def test_a_row_with_a_bad_provenance_value_is_corrupt(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ledger = ul.UsageLedger(Path(tmp.name), clock=lambda: self.AT)
        self.assertTrue(ledger.append(_record(self.AT)))
        with open(next(Path(tmp.name).rglob("*.jsonl")), "a", encoding="utf-8") as fh:
            for bad in ({"account": 7}, {"multiplier": 1.2}):
                fh.write(json.dumps({**_record(self.AT).to_dict(), **bad}) + "\n")
        records, corrupt = ledger.read()
        self.assertEqual((len(records), corrupt), (1, 2))


class AnchorTest(unittest.TestCase):
    NOW = _at(14)

    def test_rejects_non_finite_and_out_of_range(self):
        for bad in (float("nan"), float("inf"), -float("inf"), True, "100",
                    ul.ANCHOR_MAX_YUAN + 1, ul.ANCHOR_MIN_YUAN - 1):
            with self.subTest(bad=bad), self.assertRaises(ul.AnchorError):
                ul.validate_anchor(bad, None, self.NOW)

    def test_rejects_naive_and_future_time(self):
        with self.assertRaises(ul.AnchorError):
            ul.validate_anchor(100, datetime(2026, 10, 8, 1), self.NOW)
        with self.assertRaises(ul.AnchorError):
            ul.validate_anchor(100, datetime(2099, 1, 1, tzinfo=UTC), self.NOW)
        # 五分钟以内的钟差可以接受
        ul.validate_anchor(100, self.NOW + timedelta(minutes=4), self.NOW)

    def test_defaults_to_now(self):
        self.assertEqual(ul.validate_anchor(99.42, None, self.NOW).at, self.NOW)

    def test_save_and_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            anchor = ul.BalanceAnchor(99.42, self.NOW)
            ul.save_anchor(Path(tmp), anchor)
            self.assertEqual(ul.load_anchor(Path(tmp)), anchor)
            self.assertFalse(list(Path(tmp).glob(".*.tmp")))

    def test_estimate_only_counts_calls_after_anchor(self):
        records = [_record(_at(1)), _record(_at(3)), _failed(_at(4), ul.FAILURE_NETWORK),
                   _record(_at(5), prices=None)]
        anchor = ul.BalanceAnchor(99.42, _at(2))
        estimate = ul.balance_estimate(records, anchor, earliest=_at(1), warn_yuan=10)
        per_call = ul.estimate_cost(ul.Usage(100, 0, 900, 50), MIMO_PRO)
        self.assertAlmostEqual(estimate["spent_since_anchor_yuan"], per_call)
        self.assertAlmostEqual(estimate["estimated_yuan"], 99.42 - per_call)
        self.assertEqual(estimate["uncounted_calls"], 2)
        self.assertEqual(estimate["billing_uncertain_calls"], 1)
        self.assertFalse(estimate["anchor_before_ledger"])
        self.assertFalse(estimate["low"])

    def test_anchor_before_ledger_is_flagged(self):
        estimate = ul.balance_estimate(
            [_record(_at(5))], ul.BalanceAnchor(5, _at(1)), earliest=_at(5), warn_yuan=10
        )
        self.assertTrue(estimate["anchor_before_ledger"])
        self.assertTrue(estimate["low"])


class SummaryTest(unittest.TestCase):
    def test_buckets_and_counters(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = ul.UsageLedger(Path(tmp), clock=lambda: _at(14))
            ledger.append(_record(_at(1), character="kanade"))
            ledger.append(_record(_at(2), character="mafuyu", path=ul.PATH_JUDGE))
            ledger.append(_record(_at(3), usage=None))  # 有响应、没 usage
            ledger.append(_failed(_at(4), ul.FAILURE_SERVER))
            ledger.append(_record(_at(1, day=1)))  # 窗口之外
            summary = ul.summarize(ledger, days=7, anchor=None, alert_threshold=1)
        total = summary["total"]
        self.assertEqual(total["calls"], 4)
        self.assertEqual(total["no_usage"], 1)
        self.assertEqual(total["failed"], 1)
        self.assertEqual(total["billing_uncertain"], 1)
        self.assertAlmostEqual(total["cache_hit_rate"], 0.9)
        self.assertEqual(set(summary["by_character"]), {"kanade", "mafuyu"})
        self.assertEqual(set(summary["by_path"]), {"generation", "judge"})
        self.assertTrue(summary["failure_streak"]["alert"])
        self.assertIsNone(summary["balance"])
        self.assertNotIn(KEY, json.dumps(summary))


class EdgeSemanticsTest(unittest.TestCase):
    """ena 实现审 F2/F3 与未来记录、读回一致性。"""

    def test_anchor_excludes_a_call_ending_at_the_same_instant(self):
        records = [_record(_at(3)), _record(_at(4))]
        estimate = ul.balance_estimate(
            records, ul.BalanceAnchor(100, _at(3)), earliest=_at(3), warn_yuan=10
        )
        per_call = ul.estimate_cost(ul.Usage(100, 0, 900, 50), MIMO_PRO)
        self.assertAlmostEqual(estimate["spent_since_anchor_yuan"], per_call)

    def test_ties_do_not_depend_on_line_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            results = []
            for order in ((_failed(_at(5)), _record(_at(5))), (_record(_at(5)), _failed(_at(5)))):
                root = Path(tmp) / str(len(results))
                ledger = ul.UsageLedger(root)
                for record in order:
                    ledger.append(record)
                records, _ = ledger.read()
                results.append(ul.failure_streak(records))
        self.assertEqual(results[0], results[1])
        # 平局偏保守：跟失败同时结束的成功不清掉这次失败。
        self.assertEqual(results[0]["consecutive"], 1)

    def test_future_rows_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = ul.UsageLedger(Path(tmp), clock=lambda: _at(14))
            ledger.append(_record(_at(13)))
            ledger.append(_failed(_at(15)))
            summary = ul.summarize(ledger, days=1, anchor=None)
        self.assertEqual(summary["total"]["calls"], 1)
        self.assertEqual(summary["failure_streak"]["consecutive"], 0)

    def test_inconsistent_rows_are_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = ul.UsageLedger(Path(tmp))
            ledger.append(_record(_at(1)))
            path = Path(tmp) / "2026-10-08.jsonl"
            row = json.loads(path.read_text())
            bad = [
                {**row, "failure": "payment"},  # 有响应却有失败分类
                {**row, "transport": "error", "failure": None, "operation": "failed"},
                {**row, "transport": "error", "failure": "payment", "operation": "ok"},
                {**row, "fresh_input": None, "cache_write": None, "cache_read": None,
                 "output": None},  # 没有用量却有花费
            ]
            path.write_text("".join(json.dumps(r) + "\n" for r in bad))
            records, corrupt = ledger.read()
        self.assertEqual((records, corrupt), ([], len(bad)))


class BoundedReadTest(unittest.TestCase):
    """汇总只读需要的那几天，但连续失败段和锚点不能因此读错。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ledger = ul.UsageLedger(self.root, clock=lambda: _at(14, day=20))

    def tearDown(self):
        self._tmp.cleanup()

    def _poison(self, day):
        with open(self.root / f"2026-10-{day:02d}.jsonl", "a") as fh:
            fh.write("{broken\n")

    def test_old_files_are_not_opened_when_today_is_healthy(self):
        self.ledger.append(_record(_at(1, day=3)))
        self._poison(3)
        self.ledger.append(_record(_at(1, day=20)))
        self.ledger.append(_record(_at(1, minute=1, day=20), path=ul.PATH_JUDGE))
        summary = ul.summarize(self.ledger, days=1, anchor=None)
        self.assertEqual(summary["corrupt_lines"], 0)
        self.assertEqual(summary["total"]["calls"], 2)

    def test_judge_streak_older_than_window_found_despite_generation_ok_today(self):
        self.ledger.append(_record(_at(1, day=10), path=ul.PATH_JUDGE, card="c-judge"))
        for day in range(11, 20):
            self.ledger.append(_failed(_at(2, day=day), path=ul.PATH_JUDGE, card="c-judge"))
        self.ledger.append(_record(_at(3, day=20), path=ul.PATH_GENERATION, card="c-gen"))
        summary = ul.summarize(
            self.ledger, days=1, anchor=None, generation_card="c-gen", judge_card="c-judge"
        )
        self.assertEqual(summary["failure_streaks"]["generation"]["consecutive"], 0)
        self.assertEqual(summary["failure_streaks"]["judge"]["consecutive"], 9)
        self.assertEqual(summary["failure_streak"]["consecutive"], 9)
        self.assertEqual(summary["failure_streak"]["since"], _at(2, day=11).isoformat())

    def test_a_streak_older_than_the_window_is_still_found(self):
        self.ledger.append(_record(_at(1, day=10)))
        for day in range(11, 21):
            self.ledger.append(_failed(_at(2, day=day)))
        streak = ul.summarize(self.ledger, days=1, anchor=None)["failure_streak"]
        self.assertEqual(streak["consecutive"], 10)
        self.assertEqual(streak["since"], _at(2, day=11).isoformat())

    def test_anchor_older_than_the_window_still_counts_its_spending(self):
        self.ledger.append(_record(_at(1, day=5)))
        self.ledger.append(_record(_at(3, day=12)))
        self.ledger.append(_record(_at(1, day=20)))
        anchor = ul.BalanceAnchor(10.0, _at(2, day=5))
        balance = ul.summarize(self.ledger, days=1, anchor=anchor)["balance"]
        per_call = ul.estimate_cost(ul.Usage(100, 0, 900, 50), MIMO_PRO)
        self.assertAlmostEqual(balance["spent_since_anchor_yuan"], 2 * per_call)
        self.assertFalse(balance["anchor_before_ledger"])

    def test_anchor_before_the_first_row_is_flagged(self):
        self.ledger.append(_record(_at(5, day=12)))
        anchor = ul.BalanceAnchor(10.0, _at(1, day=12))
        balance = ul.summarize(self.ledger, days=1, anchor=anchor)["balance"]
        self.assertTrue(balance["anchor_before_ledger"])


class FailureStreakAckTest(unittest.TestCase):
    """连续失败段确认：原子写小文件、坏文件当未确认、只认同一段且无新增失败。"""

    def test_save_and_load_round_trip_is_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "usage"
            ack = ul.FailureStreakAck(
                path=ul.PATH_GENERATION,
                card="env",
                since=_at(2),
                consecutive=12,
                acknowledged_at=_at(5),
            )
            ul.save_streak_ack(root, ack)
            self.assertEqual(ul.load_streak_ack(root), ack)
            self.assertEqual(ul.load_streak_acks(root), {ul.PATH_GENERATION: ack})
            self.assertFalse(list(root.glob(".*.tmp")))

    def test_missing_or_corrupt_ack_file_is_treated_as_unacknowledged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(ul.load_streak_ack(root))
            path = root / ul.STREAK_ACK_FILE
            for bad in (
                "{broken json",
                "[]",
                json.dumps({"path": ul.PATH_GENERATION, "card": "env", "since": _at(2).isoformat()}),
                json.dumps({"path": ul.PATH_GENERATION, "card": "env", "since": "2026-10-08T02:00:00", "consecutive": 6}),  # 无时区
                json.dumps({"path": ul.PATH_GENERATION, "card": "env", "since": _at(2).isoformat(), "consecutive": True}),
                json.dumps({"path": ul.PATH_GENERATION, "card": "env", "since": _at(2).isoformat(), "consecutive": 0}),
                json.dumps({"path": ul.PATH_GENERATION, "card": "env", "since": _at(2).isoformat(), "consecutive": -3}),
                json.dumps({"path": ul.PATH_GENERATION, "card": "env", "since": _at(2).isoformat(), "consecutive": "6"}),
                json.dumps({"path": ul.PATH_GENERATION, "card": "env", "since": _at(2).isoformat(), "consecutive": 6, "acknowledged_at": "bad"}),
            ):
                with self.subTest(bad=bad):
                    path.write_text(bad, encoding="utf-8")
                    self.assertIsNone(ul.load_streak_ack(root))

    def test_validate_streak_ack_rejects_bad_inputs(self):
        for bad_path in ("warm", "unknown", "", None, 1):
            with self.subTest(bad_path=bad_path), self.assertRaises(ul.StreakAckError):
                ul.validate_streak_ack(bad_path, "env", _at(2), 6)
        for bad_card in ("", "   ", None, 123):
            with self.subTest(bad_card=bad_card), self.assertRaises(ul.StreakAckError):
                ul.validate_streak_ack(ul.PATH_GENERATION, bad_card, _at(2), 6)
        with self.assertRaises(ul.StreakAckError):
            ul.validate_streak_ack(ul.PATH_GENERATION, "env", datetime(2026, 10, 8, 2, 0), 6)  # naive
        for bad_count in (0, -1, True, 6.0, "6", None):
            with self.subTest(bad_count=bad_count), self.assertRaises(ul.StreakAckError):
                ul.validate_streak_ack(ul.PATH_GENERATION, "env", _at(2), bad_count)

    def test_summarize_acknowledged_semantics_and_alert_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = ul.UsageLedger(root, clock=lambda: _at(14))
            for minute in range(6):
                ledger.append(_failed(_at(2, minute=minute)))

            # 未确认：alert=True, acknowledged=False
            s0 = ul.summarize(ledger, days=1, streak_ack=ul.load_streak_ack(root))
            self.assertTrue(s0["failure_streak"]["alert"])
            self.assertFalse(s0["failure_streak"]["acknowledged"])

            # 确认当前段 (generation, env, since=02:00, consecutive=6)：alert 保持 True，acknowledged=True
            ul.save_streak_ack(
                root,
                ul.FailureStreakAck(
                    path=ul.PATH_GENERATION, card="env", since=_at(2, minute=0), consecutive=6
                ),
            )
            s1 = ul.summarize(ledger, days=1, streak_ack=ul.load_streak_ack(root))
            self.assertTrue(s1["failure_streak"]["alert"])
            self.assertTrue(s1["failure_streak"]["acknowledged"])

            # 同一段出现新失败（consecutive 变成 7 > 6）：重新未确认
            ledger.append(_failed(_at(2, minute=6)))
            s2 = ul.summarize(ledger, days=1, streak_ack=ul.load_streak_ack(root))
            self.assertTrue(s2["failure_streak"]["alert"])
            self.assertEqual(s2["failure_streak"]["consecutive"], 7)
            self.assertFalse(s2["failure_streak"]["acknowledged"])

            # 确认到 7 后，再次成功归零：alert=False, acknowledged=False
            ul.save_streak_ack(
                root,
                ul.FailureStreakAck(
                    path=ul.PATH_GENERATION, card="env", since=_at(2, minute=0), consecutive=7
                ),
            )
            ledger.append(_record(_at(3, minute=0)))
            s3 = ul.summarize(ledger, days=1, streak_ack=ul.load_streak_ack(root))
            self.assertEqual(s3["failure_streak"]["consecutive"], 0)
            self.assertFalse(s3["failure_streak"]["alert"])
            self.assertFalse(s3["failure_streak"]["acknowledged"])

            # 新的一段连续失败（since 变了，即便 consecutive <= 7）：重新未确认
            for minute in range(6):
                ledger.append(_failed(_at(4, minute=minute)))
            s4 = ul.summarize(ledger, days=1, streak_ack=ul.load_streak_ack(root))
            self.assertEqual(s4["failure_streak"]["consecutive"], 6)
            self.assertTrue(s4["failure_streak"]["alert"])
            self.assertFalse(s4["failure_streak"]["acknowledged"])

    def test_legacy_ack_file_without_path_or_card_is_treated_as_unacknowledged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / ul.STREAK_ACK_FILE
            # 旧格式只有 since + consecutive（没有 path/card）：当未确认，不崩
            for legacy in (
                json.dumps({"since": _at(2).isoformat(), "consecutive": 6}),
                json.dumps({"path": ul.PATH_GENERATION, "since": _at(2).isoformat(), "consecutive": 6}),
                json.dumps({"card": "env", "since": _at(2).isoformat(), "consecutive": 6}),
                json.dumps({"path": "warm", "card": "env", "since": _at(2).isoformat(), "consecutive": 6}),
                json.dumps({"path": ul.PATH_GENERATION, "card": "", "since": _at(2).isoformat(), "consecutive": 6}),
            ):
                with self.subTest(legacy=legacy):
                    path.write_text(legacy, encoding="utf-8")
                    self.assertIsNone(ul.load_streak_ack(root))
                    self.assertEqual(ul.load_streak_acks(root), {})

    def test_acknowledged_longer_streak_does_not_mask_other_line_new_alert(self):
        """奏 P2-1 反例：生成线失败 10 次并确认后，判分线失败 6 次仍须在顶层告警。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = ul.UsageLedger(root, clock=lambda: _at(14))
            for minute in range(10):
                ledger.append(_failed(_at(1, minute=minute), path=ul.PATH_GENERATION, card="c-gen"))
            for minute in range(6):
                ledger.append(_failed(_at(2, minute=minute), path=ul.PATH_JUDGE, card="c-judge"))

            ul.save_streak_ack(
                root,
                ul.FailureStreakAck(
                    path=ul.PATH_GENERATION,
                    card="c-gen",
                    since=_at(1, minute=0),
                    consecutive=10,
                ),
            )
            s1 = ul.summarize(
                ledger,
                days=1,
                generation_card="c-gen",
                judge_card="c-judge",
                streak_acks=ul.load_streak_acks(root),
            )
            self.assertTrue(s1["failure_streaks"]["generation"]["acknowledged"])
            self.assertTrue(s1["failure_streaks"]["judge"]["alert"])
            self.assertFalse(s1["failure_streaks"]["judge"]["acknowledged"])
            # 顶层必须选未确认且告警的判分线，不能被已确认的生成线遮住
            self.assertEqual(s1["failure_streak"]["consecutive"], 6)
            self.assertEqual(s1["failure_streak"]["since"], _at(2, minute=0).isoformat())
            self.assertTrue(s1["failure_streak"]["alert"])
            self.assertFalse(s1["failure_streak"]["acknowledged"])

            # 再确认判分线：两条线都保持已确认，顶层回到更严重的生成线（且 acknowledged=True）
            ul.save_streak_ack(
                root,
                ul.FailureStreakAck(
                    path=ul.PATH_JUDGE,
                    card="c-judge",
                    since=_at(2, minute=0),
                    consecutive=6,
                ),
            )
            s2 = ul.summarize(
                ledger,
                days=1,
                generation_card="c-gen",
                judge_card="c-judge",
                streak_acks=ul.load_streak_acks(root),
            )
            self.assertTrue(s2["failure_streaks"]["generation"]["acknowledged"])
            self.assertTrue(s2["failure_streaks"]["judge"]["acknowledged"])
            self.assertEqual(s2["failure_streak"]["consecutive"], 10)
            self.assertTrue(s2["failure_streak"]["acknowledged"])

    def test_ack_requires_matching_path_and_card_even_with_same_since(self):
        """奏 P2-2 反例：生成卡 A 与判分卡 B 同起点 T，确认 A 不能串线确认 B。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = ul.UsageLedger(root, clock=lambda: _at(14))
            same_since = _at(2, minute=0)
            for minute in range(10):
                ledger.append(_failed(_at(2, minute=minute), path=ul.PATH_GENERATION, card="card-a"))
            for minute in range(6):
                ledger.append(_failed(_at(2, minute=minute), path=ul.PATH_JUDGE, card="card-b"))

            ul.save_streak_ack(
                root,
                ul.FailureStreakAck(
                    path=ul.PATH_GENERATION,
                    card="card-a",
                    since=same_since,
                    consecutive=10,
                ),
            )
            summary = ul.summarize(
                ledger,
                days=1,
                generation_card="card-a",
                judge_card="card-b",
                streak_acks=ul.load_streak_acks(root),
            )
            self.assertTrue(summary["failure_streaks"]["generation"]["acknowledged"])
            self.assertFalse(summary["failure_streaks"]["judge"]["acknowledged"])
            self.assertEqual(summary["failure_streak"]["consecutive"], 6)
            self.assertFalse(summary["failure_streak"]["acknowledged"])

            # 同张卡片跑两条线、同起点，也不能串线
            for minute in range(6):
                ledger.append(_failed(_at(2, minute=minute), path=ul.PATH_JUDGE, card="card-a"))
            same_card = ul.summarize(
                ledger,
                days=1,
                generation_card="card-a",
                judge_card="card-a",
                streak_acks=ul.load_streak_acks(root),
            )
            self.assertTrue(same_card["failure_streaks"]["generation"]["acknowledged"])
            self.assertFalse(same_card["failure_streaks"]["judge"]["acknowledged"])

            # 换卡后即便新卡同起点也不算已确认
            for minute in range(6):
                ledger.append(_failed(_at(2, minute=minute), path=ul.PATH_GENERATION, card="card-c"))
            other_card = ul.summarize(
                ledger,
                days=1,
                generation_card="card-c",
                judge_card="card-b",
                streak_acks=ul.load_streak_acks(root),
            )
            self.assertFalse(other_card["failure_streaks"]["generation"]["acknowledged"])


class ActiveCardFailureStreakTest(unittest.TestCase):
    """按当前生效卡片 + 生成/判分两条线各自计算连续失败，排除研究/模拟会话。"""

    def test_card_of_maps_none_to_env(self):
        legacy = _failed(_at(1), card=None)
        explicit = _failed(_at(2), card="c-alpha")
        self.assertEqual(ul.card_of(legacy), ul.LEGACY_CARD)
        self.assertEqual(ul.card_of(explicit), "c-alpha")

        with tempfile.TemporaryDirectory() as tmp:
            ledger = ul.UsageLedger(Path(tmp), clock=lambda: _at(14))
            for minute in range(6):
                ledger.append(_failed(_at(1, minute=minute), card=None))
            env_summary = ul.summarize(
                ledger, days=1, generation_card="env", judge_card="env"
            )
            self.assertEqual(env_summary["failure_streak"]["consecutive"], 6)
            self.assertTrue(env_summary["failure_streak"]["alert"])

            other_summary = ul.summarize(
                ledger, days=1, generation_card="c-alpha", judge_card="c-alpha"
            )
            self.assertEqual(other_summary["failure_streak"]["consecutive"], 0)
            self.assertFalse(other_summary["failure_streak"]["alert"])

            # 显式 card="env" 的成功可以清掉旧行 card=None 的连续失败
            ledger.append(_record(_at(2), card="env"))
            cleared = ul.summarize(
                ledger, days=1, generation_card="env", judge_card="env"
            )
            self.assertEqual(cleared["failure_streak"]["consecutive"], 0)

    def test_old_card_failures_stop_alerting_after_card_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = ul.UsageLedger(Path(tmp), clock=lambda: _at(14))
            for minute in range(6):
                ledger.append(_failed(_at(2, minute=minute), card="c-old"))
            before = ul.summarize(
                ledger, days=1, generation_card="c-old", judge_card="c-old"
            )
            self.assertEqual(before["failure_streak"]["consecutive"], 6)
            self.assertTrue(before["failure_streak"]["alert"])

            after = ul.summarize(
                ledger, days=1, generation_card="c-new", judge_card="c-new"
            )
            self.assertEqual(after["failure_streak"]["consecutive"], 0)
            self.assertFalse(after["failure_streak"]["alert"])
            self.assertIsNone(after["failure_streak"]["since"])
            self.assertEqual(after["failure_streaks"]["generation"]["card"], "c-new")
            self.assertEqual(after["failure_streaks"]["generation"]["consecutive"], 0)

    def test_generation_success_does_not_clear_judge_failure_streak(self):
        for gen_card, judge_card in (("c-gen", "c-judge"), ("c-same", "c-same")):
            with self.subTest(gen_card=gen_card, judge_card=judge_card), tempfile.TemporaryDirectory() as tmp:
                ledger = ul.UsageLedger(Path(tmp), clock=lambda: _at(14))
                for minute in range(6):
                    ledger.append(
                        _failed(_at(2, minute=minute), path=ul.PATH_JUDGE, card=judge_card)
                    )
                ledger.append(_record(_at(3), path=ul.PATH_GENERATION, card=gen_card))

                summary = ul.summarize(
                    ledger, days=1, generation_card=gen_card, judge_card=judge_card
                )
                self.assertEqual(summary["failure_streaks"]["generation"]["consecutive"], 0)
                self.assertEqual(summary["failure_streaks"]["judge"]["consecutive"], 6)
                self.assertTrue(summary["failure_streaks"]["judge"]["alert"])
                self.assertEqual(summary["failure_streak"]["consecutive"], 6)
                self.assertTrue(summary["failure_streak"]["alert"])
                self.assertEqual(summary["failure_streak"]["since"], _at(2, minute=0).isoformat())
                self.assertEqual(
                    set(summary["failure_streak"]),
                    {"consecutive", "since", "last_failure", "alert", "alert_threshold", "acknowledged"},
                )

    def test_summary_picks_more_severe_line_and_breaks_ties_by_earlier_since(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = ul.UsageLedger(Path(tmp), clock=lambda: _at(14))
            for minute in range(3):
                ledger.append(_failed(_at(2, minute=minute), path=ul.PATH_GENERATION, card="c-gen"))
            for minute in range(7):
                ledger.append(_failed(_at(3, minute=minute), path=ul.PATH_JUDGE, card="c-judge"))
            s1 = ul.summarize(ledger, days=1, generation_card="c-gen", judge_card="c-judge")
            self.assertEqual(s1["failure_streak"]["consecutive"], 7)
            self.assertEqual(s1["failure_streak"]["since"], _at(3, minute=0).isoformat())
            self.assertEqual(s1["failure_streaks"]["generation"]["consecutive"], 3)
            self.assertEqual(s1["failure_streaks"]["judge"]["consecutive"], 7)

            # 生成补到同样 7 次，但起点更早（02:00 < 03:00）：汇总报更早起点的那一段
            for minute in range(3, 7):
                ledger.append(_failed(_at(2, minute=minute), path=ul.PATH_GENERATION, card="c-gen"))
            s2 = ul.summarize(ledger, days=1, generation_card="c-gen", judge_card="c-judge")
            self.assertEqual(s2["failure_streak"]["consecutive"], 7)
            self.assertEqual(s2["failure_streak"]["since"], _at(2, minute=0).isoformat())

    def test_simulate_session_records_excluded_from_world_failure_streak(self):
        sim_session_id = "20261008_120000_nightcord_0123456789ab"
        with tempfile.TemporaryDirectory() as tmp:
            ledger = ul.UsageLedger(Path(tmp), clock=lambda: _at(14))
            # 显式标记 source="simulate" 与（拿得到持久世界列表且不在其中的）历史无 source 模拟会话失败都不染红世界
            for minute in range(3):
                ledger.append(
                    _failed(_at(1, minute=minute), world=sim_session_id, card="c-gen", source=ul.SOURCE_SIMULATE)
                )
            for minute in range(3, 6):
                ledger.append(
                    _failed(_at(1, minute=minute), world=sim_session_id, card="c-gen", source=None)
                )
            s_sim = ul.summarize(
                ledger,
                days=1,
                generation_card="c-gen",
                judge_card="c-gen",
                known_world_ids=frozenset({"yoake-mae"}),
            )
            self.assertEqual(s_sim["total"]["failed"], 6)
            self.assertEqual(s_sim["failure_streak"]["consecutive"], 0)
            self.assertFalse(s_sim["failure_streak"]["alert"])

            # 真实世界失败后，模拟会话的成功也不能洗白世界的告警
            for minute in range(6):
                ledger.append(_failed(_at(2, minute=minute), world="yoake-mae", card="c-gen", source=ul.SOURCE_WORLD))
            ledger.append(_record(_at(3), world=sim_session_id, card="c-gen", source=ul.SOURCE_SIMULATE))
            s_world = ul.summarize(
                ledger,
                days=1,
                generation_card="c-gen",
                judge_card="c-gen",
                known_world_ids=frozenset({"yoake-mae"}),
            )
            self.assertEqual(s_world["failure_streak"]["consecutive"], 6)
            self.assertTrue(s_world["failure_streak"]["alert"])

    def test_legacy_simulate_id_matching_existing_persistent_world_is_not_excluded(self):
        """奏 P3 反例：合法持久世界 ID 撞上旧模拟会话正则时，若属于已知世界或拿不到列表都不得排除。"""
        from pns.runtime.persistence import validate_world_id

        world_id = "20261008_120000_world_012345abcdef"
        self.assertEqual(validate_world_id(world_id), world_id)

        with tempfile.TemporaryDirectory() as tmp:
            ledger = ul.UsageLedger(Path(tmp), clock=lambda: _at(14, day=20))
            # 放前一天以同时验证旧日按天缓存不会串用 known_world_ids
            for minute in range(6):
                ledger.append(
                    _failed(_at(2, minute=minute, day=19), world=world_id, card="c-gen", source=None)
                )

            # 1) 已知世界列表里没有它：旧行按模拟会话排除
            s_not_world = ul.summarize(
                ledger,
                days=1,
                generation_card="c-gen",
                judge_card="c-gen",
                known_world_ids=frozenset({"yoake-mae"}),
            )
            self.assertEqual(s_not_world["failure_streak"]["consecutive"], 0)
            self.assertFalse(s_not_world["failure_streak"]["alert"])

            # 2) 它本身就是一个存在的持久世界：不得排除，连续失败为 6 且告警
            s_real_world = ul.summarize(
                ledger,
                days=1,
                generation_card="c-gen",
                judge_card="c-gen",
                known_world_ids=frozenset({world_id}),
            )
            self.assertEqual(s_real_world["failure_streak"]["consecutive"], 6)
            self.assertTrue(s_real_world["failure_streak"]["alert"])

            # 3) 拿不到持久世界列表（None）：保守当世界行，宁可多报不漏报
            s_unknown = ul.summarize(
                ledger,
                days=1,
                generation_card="c-gen",
                judge_card="c-gen",
                known_world_ids=None,
            )
            self.assertEqual(s_unknown["failure_streak"]["consecutive"], 6)
            self.assertTrue(s_unknown["failure_streak"]["alert"])

            # 4) 显式 source="simulate" 的行无论有无列表都排除
            self.assertTrue(
                ul.is_simulate_record(
                    _failed(_at(3, day=19), world=world_id, source=ul.SOURCE_SIMULATE),
                    known_world_ids=frozenset({world_id}),
                )
            )
            self.assertTrue(
                ul.is_simulate_record(
                    _failed(_at(3, day=19), world=world_id, source=ul.SOURCE_SIMULATE),
                    known_world_ids=None,
                )
            )

    def test_ack_follows_active_line_since_and_consecutive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = ul.UsageLedger(root, clock=lambda: _at(14))
            for minute in range(6):
                ledger.append(_failed(_at(2, minute=minute), path=ul.PATH_JUDGE, card="c-judge"))
            ul.save_streak_ack(
                root,
                ul.FailureStreakAck(
                    path=ul.PATH_JUDGE, card="c-judge", since=_at(2, minute=0), consecutive=6
                ),
            )

            s1 = ul.summarize(
                ledger, days=1, generation_card="c-gen", judge_card="c-judge",
                streak_acks=ul.load_streak_acks(root),
            )
            self.assertTrue(s1["failure_streak"]["acknowledged"])

            # 生成线后来出现更严重的一段（7 次）：顶层 since 切换，acknowledged 变回 False
            for minute in range(7):
                ledger.append(_failed(_at(3, minute=minute), path=ul.PATH_GENERATION, card="c-gen"))
            s2 = ul.summarize(
                ledger, days=1, generation_card="c-gen", judge_card="c-judge",
                streak_acks=ul.load_streak_acks(root),
            )
            self.assertEqual(s2["failure_streak"]["since"], _at(3, minute=0).isoformat())
            self.assertEqual(s2["failure_streak"]["consecutive"], 7)
            self.assertFalse(s2["failure_streak"]["acknowledged"])


class BackfillDayCacheTest(unittest.TestCase):
    """P2-3：单日直开文件 + 旧日按天缓存，二次轮询不重扫历史且与全量结果逐字段一致。"""

    def test_single_day_read_opens_day_file_directly_without_globbing_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = ul.UsageLedger(root, clock=lambda: _at(14, day=20))
            for day in range(10, 21):
                ledger.append(_record(_at(2, day=day), card="c-gen"))
            target_day = date(2026, 10, 15)
            missing_day = date(2026, 10, 1)
            day_start = datetime.combine(target_day, datetime.min.time(), ul.BEIJING)
            missing_start = datetime.combine(missing_day, datetime.min.time(), ul.BEIJING)

            glob_calls = 0
            real_glob = Path.glob

            def counting_glob(path_self, pattern):
                nonlocal glob_calls
                glob_calls += 1
                return real_glob(path_self, pattern)

            with patch.object(Path, "glob", counting_glob):
                rows, corrupt = ledger.read(since=day_start, until_day=target_day)
                empty_rows, empty_corrupt = ledger.read(since=missing_start, until_day=missing_day)

            self.assertEqual(glob_calls, 0)
            self.assertEqual(corrupt, 0)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].at, _at(2, day=15))
            self.assertEqual((empty_rows, empty_corrupt), ([], 0))

    def test_fallback_reads_rows_stamped_before_their_file_day(self):
        """奏 round-2 P3: rows stamped 10-08 sitting in 2026-10-09.jsonl. The fallback
        must count them exactly like a full read does."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = datetime(2026, 10, 20, 6, 0, tzinfo=timezone.utc)
            ledger = ul.UsageLedger(root, clock=lambda: now)
            misplaced = datetime(2026, 10, 8, 3, 0, tzinfo=timezone.utc)
            with (root / "2026-10-09.jsonl").open("w", encoding="utf-8") as fh:
                for i in range(6):
                    rec = _failed(misplaced + timedelta(minutes=i), card="c-gen")
                    fh.write(json.dumps(rec.to_dict(), ensure_ascii=False, sort_keys=True) + "\n")

            got = ul.summarize(ledger, days=1, generation_card="c-gen", judge_card="c-judge")
            all_records, _ = ledger.read()
            expected = ul.failure_streak(all_records, card="c-gen", path=ul.PATH_GENERATION)
            self.assertEqual(expected["consecutive"], 6)
            self.assertEqual(got["failure_streaks"][ul.PATH_GENERATION]["consecutive"], 6)
            self.assertEqual(got["failure_streaks"][ul.PATH_GENERATION]["since"], expected["since"])

    def test_external_append_to_cached_older_day_file_invalidates_cache(self):
        """A write to an older day file that does not go through this UsageLedger
        (another process sharing the ledger directory) must still be seen: the day
        cache is keyed on the file signature, not only on in-process appends."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            today_dt = datetime(2026, 10, 20, 6, 0, tzinfo=timezone.utc)
            today = today_dt.astimezone(ul.BEIJING).date()
            ledger = ul.UsageLedger(root, clock=lambda: today_dt)
            yesterday = today - timedelta(days=1)
            y_file = root / f"{yesterday.isoformat()}.jsonl"
            y_ts = datetime.combine(yesterday, datetime.min.time(), ul.BEIJING) + timedelta(hours=10)
            y_file.write_text(
                json.dumps(_record(y_ts.astimezone(timezone.utc), path=ul.PATH_JUDGE, card="c-judge").to_dict(),
                           ensure_ascii=False, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            ledger.append(_record(today_dt - timedelta(minutes=5), path=ul.PATH_GENERATION, card="c-gen"))

            first = ul.summarize(ledger, days=1, generation_card="c-gen", judge_card="c-judge")
            self.assertEqual(first["failure_streaks"][ul.PATH_JUDGE]["consecutive"], 0)

            with y_file.open("a", encoding="utf-8") as fh:
                for i in range(6):
                    rec = _failed((y_ts + timedelta(hours=1, minutes=i)).astimezone(timezone.utc),
                                  path=ul.PATH_JUDGE, card="c-judge")
                    fh.write(json.dumps(rec.to_dict(), ensure_ascii=False, sort_keys=True) + "\n")

            second = ul.summarize(ledger, days=1, generation_card="c-gen", judge_card="c-judge")
            self.assertEqual(second["failure_streaks"][ul.PATH_JUDGE]["consecutive"], 6)

    def test_second_summarize_does_not_reparse_older_day_files_when_line_never_called(self):
        """奏 P2-3 反例：366 天账本、生成线今天成功、判分卡从未调用，二次汇总不再重读旧日文件。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            today_dt = datetime(2026, 10, 20, 6, 0, tzinfo=timezone.utc)  # 北京 2026-10-20 14:00
            today = today_dt.astimezone(ul.BEIJING).date()
            ledger = ul.UsageLedger(root, clock=lambda: today_dt)

            # 写入 366 天账本：前 365 天只有其他卡片记录，今天生成线成功，判分卡 c-judge 从未调用
            for offset in range(365, 0, -1):
                d = today - timedelta(days=offset)
                ts = datetime.combine(d, datetime.min.time(), ul.BEIJING) + timedelta(hours=10)
                rec = _record(ts.astimezone(timezone.utc), path=ul.PATH_GENERATION, card="c-gen")
                (root / f"{d.isoformat()}.jsonl").write_text(
                    json.dumps(rec.to_dict(), ensure_ascii=False, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            ledger.append(_record(today_dt - timedelta(minutes=5), path=ul.PATH_GENERATION, card="c-gen"))

            opened_old_files: list[str] = []
            today_name = f"{today.isoformat()}.jsonl"
            real_read_text = Path.read_text

            def tracking_read_text(path_self, *args, **kwargs):
                if path_self.parent == root and path_self.suffix == ".jsonl" and path_self.name != today_name:
                    opened_old_files.append(path_self.name)
                return real_read_text(path_self, *args, **kwargs)

            with patch.object(Path, "read_text", tracking_read_text):
                first = ul.summarize(
                    ledger, days=1, generation_card="c-gen", judge_card="c-judge"
                )
                first_reads = len(opened_old_files)
                opened_old_files.clear()

                second = ul.summarize(
                    ledger, days=1, generation_card="c-gen", judge_card="c-judge"
                )
                second_reads = len(opened_old_files)

            self.assertEqual(first_reads, 365)
            self.assertEqual(second_reads, 0)
            self.assertEqual(first["failure_streaks"], second["failure_streaks"])
            self.assertEqual(first["failure_streak"], second["failure_streak"])

            # 如果某个旧日文件真的被追加了新失败，缓存必须按 size+mtime 失效并立即生效
            yesterday = today - timedelta(days=1)
            y_ts = datetime.combine(yesterday, datetime.min.time(), ul.BEIJING) + timedelta(hours=18)
            for i in range(6):
                ledger.append(
                    _failed(
                        (y_ts + timedelta(minutes=i)).astimezone(timezone.utc),
                        path=ul.PATH_JUDGE,
                        card="c-judge",
                    )
                )
            opened_old_files.clear()
            with patch.object(Path, "read_text", tracking_read_text):
                third = ul.summarize(
                    ledger, days=1, generation_card="c-gen", judge_card="c-judge"
                )
            self.assertEqual(opened_old_files, [f"{yesterday.isoformat()}.jsonl"])
            self.assertEqual(third["failure_streaks"]["judge"]["consecutive"], 6)
            self.assertTrue(third["failure_streaks"]["judge"]["alert"])

    def test_cached_backfill_matches_full_ledger_failure_streak_across_randomized_scenarios(self):
        """等价性测试：多天随机账本（含平局、多卡、多路径、坏行、模拟行），缓存路径与全量读逐字段一致。"""
        rng = random.Random(20261218)
        failures = (ul.FAILURE_PAYMENT, ul.FAILURE_NETWORK, ul.FAILURE_SERVER, ul.FAILURE_AUTH)
        cards = (None, "env", "card-a", "card-b")
        paths = (ul.PATH_GENERATION, ul.PATH_JUDGE, ul.PATH_WARM)

        for seed in range(25):
            with self.subTest(seed=seed), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                now = _at(14, day=20)
                ledger = ul.UsageLedger(root, clock=lambda: now)

                for day in range(8, 21):
                    count = rng.randint(0, 8)
                    for _ in range(count):
                        hour = rng.randint(0, 12 if day == 20 else 23)
                        minute = rng.choice((0, 5, 5, 10, 15))  # 刻意制造同秒平局
                        ts = _at(hour, minute=minute, day=day)
                        p = rng.choice(paths)
                        c = rng.choice(cards)
                        src = rng.choice((ul.SOURCE_WORLD, ul.SOURCE_WORLD, ul.SOURCE_SIMULATE))
                        op = rng.choice((
                            ul.OPERATION_OK,
                            ul.OPERATION_FAILED,
                            ul.OPERATION_FAILED,
                            ul.OPERATION_UNUSABLE,
                            ul.OPERATION_TRUNCATED,
                        ))
                        if op == ul.OPERATION_OK:
                            rec = _record(ts, path=p, card=c, source=src)
                        elif op == ul.OPERATION_FAILED:
                            rec = _failed(ts, failure=rng.choice(failures), path=p, card=c, source=src)
                        else:
                            rec = _record(ts, path=p, card=c, operation=op, source=src)
                        ledger.append(rec)
                    if rng.random() < 0.25:
                        with open(root / f"2026-10-{day:02d}.jsonl", "a", encoding="utf-8") as fh:
                            fh.write("{corrupt\n")

                full_records, _ = ledger.read()
                full_records = [r for r in full_records if r.at <= now]

                for gen_card, judge_card in (
                    ("card-a", "card-b"),
                    ("env", "card-unused"),
                    (None, None),
                ):
                    days = rng.choice((1, 3, 7))
                    expected_gen = ul.failure_streak(
                        full_records, card=gen_card, path=ul.PATH_GENERATION
                    )
                    expected_judge = ul.failure_streak(
                        full_records, card=judge_card, path=ul.PATH_JUDGE
                    )
                    cold = ul.summarize(
                        ledger, days=days, generation_card=gen_card, judge_card=judge_card
                    )
                    warm = ul.summarize(
                        ledger, days=days, generation_card=gen_card, judge_card=judge_card
                    )
                    self.assertEqual(cold["failure_streaks"], warm["failure_streaks"])
                    self.assertEqual(cold["failure_streak"], warm["failure_streak"])
                    self.assertEqual(cold["corrupt_lines"], warm["corrupt_lines"])
                    for key in ("consecutive", "since", "last_failure"):
                        self.assertEqual(cold["failure_streaks"]["generation"][key], expected_gen[key])
                        self.assertEqual(cold["failure_streaks"]["judge"][key], expected_judge[key])
                        self.assertEqual(warm["failure_streaks"]["generation"][key], expected_gen[key])
                        self.assertEqual(warm["failure_streaks"]["judge"][key], expected_judge[key])


if __name__ == "__main__":
    unittest.main()
