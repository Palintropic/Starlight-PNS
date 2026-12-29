import hashlib
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from pns.runtime.codex_quota import (
    DEFAULT_MAX_AGE,
    FIVE_HOUR_MINUTES,
    MAX_QUOTA_FILE_BYTES,
    SCHEMA_VERSION,
    WEEKLY_MINUTES,
    QuotaReading,
    QuotaState,
    QuotaValidationError,
    QuotaWindow,
    account_fingerprint,
    load_quota,
    parse_rpc_reading,
    quota_state,
    save_quota,
)


def _sample_account_result(
    *,
    email: str = "Alice@Example.COM",
    plan_type: str = "plus",
) -> dict:
    return {
        "account": {
            "type": "chatgpt",
            "planType": plan_type,
            "email": email,
        }
    }


def _sample_rate_limits_result(
    *,
    ordinary_usage_allowed=True,
    primary=None,
    secondary=None,
    use_default_windows: bool = True,
    by_limit_id=None,
    account_id: str = "acct_secret_12345",
) -> dict:
    if use_default_windows:
        if primary is None:
            primary = {
                "usedPercent": 0,
                "windowDurationMins": 300,
                "resetsAt": 1798571855,
            }
        if secondary is None:
            secondary = {
                "usedPercent": 9,
                "windowDurationMins": 10080,
                "resetsAt": 1799122461,
            }
    bucket = {
        "limitId": "codex",
        "primary": primary,
        "secondary": secondary,
        "planType": "plus",
        "rateLimitReachedType": None,
    }
    payload = {
        "ordinaryUsageAllowed": ordinary_usage_allowed,
        "rateLimits": bucket,
        "accountId": account_id,
    }
    if by_limit_id is not None:
        payload["rateLimitsByLimitId"] = by_limit_id
    else:
        payload["rateLimitsByLimitId"] = {"codex": dict(bucket)}
    return payload


class TestCodexQuota(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 29, 15, 0, 0, tzinfo=timezone.utc)
        self.email = "Alice@Example.COM"
        self.fp = hashlib.sha256(b"alice@example.com").hexdigest()[:16]

    def test_account_fingerprint_normalizes_and_rejects_empty(self) -> None:
        self.assertEqual(account_fingerprint("  Alice@Example.COM \n"), self.fp)
        self.assertEqual(account_fingerprint("alice@example.com"), self.fp)
        self.assertEqual(len(self.fp), 16)

        for bad in ("", "   ", "\t\n", None, 123):
            with self.subTest(bad=bad):
                with self.assertRaises(QuotaValidationError) as ctx:
                    account_fingerprint(bad)
                self.assertNotIn("example.com", str(ctx.exception))

    def test_parse_rpc_reading_normal_and_swapped_slots(self) -> None:
        normal = parse_rpc_reading(
            _sample_account_result(email=self.email),
            _sample_rate_limits_result(),
            read_at=self.now,
        )
        swapped = parse_rpc_reading(
            _sample_account_result(email=self.email),
            _sample_rate_limits_result(
                primary={
                    "usedPercent": 9,
                    "windowDurationMins": 10080,
                    "resetsAt": 1799122461,
                },
                secondary={
                    "usedPercent": 0,
                    "windowDurationMins": 300,
                    "resetsAt": 1798571855,
                },
            ),
            read_at=self.now,
        )

        self.assertEqual(normal, swapped)
        self.assertEqual(normal.schema, SCHEMA_VERSION)
        self.assertEqual(normal.account_fingerprint, self.fp)
        self.assertEqual(normal.plan_type, "plus")
        self.assertTrue(normal.usage_allowed)
        self.assertIsNotNone(normal.five_hour)
        self.assertIsNotNone(normal.weekly)
        self.assertEqual(normal.five_hour.used_percent, 0.0)
        self.assertEqual(normal.five_hour.window_minutes, FIVE_HOUR_MINUTES)
        self.assertEqual(
            normal.five_hour.resets_at,
            datetime.fromtimestamp(1798571855, tz=timezone.utc),
        )
        self.assertEqual(normal.weekly.used_percent, 9.0)
        self.assertEqual(normal.weekly.window_minutes, WEEKLY_MINUTES)
        self.assertEqual(
            normal.weekly.resets_at,
            datetime.fromtimestamp(1799122461, tz=timezone.utc),
        )

    def test_parse_rpc_reading_weekly_only_and_ignores_other_durations(self) -> None:
        reading = parse_rpc_reading(
            _sample_account_result(email=self.email),
            _sample_rate_limits_result(
                use_default_windows=False,
                primary={
                    "usedPercent": 42.5,
                    "windowDurationMins": 10080,
                    "resetsAt": 1799122461,
                },
                secondary=None,
            ),
            read_at=self.now,
        )
        self.assertIsNone(reading.five_hour)
        self.assertIsNotNone(reading.weekly)
        self.assertEqual(reading.weekly.used_percent, 42.5)

        with_extra_duration = parse_rpc_reading(
            _sample_account_result(email=self.email),
            _sample_rate_limits_result(
                use_default_windows=False,
                primary={
                    "usedPercent": 15,
                    "windowDurationMins": 60,
                    "resetsAt": 1798571855,
                },
                secondary={
                    "usedPercent": 42.5,
                    "windowDurationMins": 10080,
                    "resetsAt": 1799122461,
                },
            ),
            read_at=self.now,
        )
        self.assertEqual(reading, with_extra_duration)

    def test_parse_rpc_reading_prefers_rate_limits_by_limit_id_codex(self) -> None:
        codex_bucket = {
            "limitId": "codex",
            "primary": {
                "usedPercent": 18,
                "windowDurationMins": 300,
                "resetsAt": 1798571855,
            },
            "secondary": {
                "usedPercent": 33,
                "windowDurationMins": 10080,
                "resetsAt": 1799122461,
            },
            "planType": "pro",
        }
        other_bucket = {
            "limitId": "other",
            "primary": {
                "usedPercent": 99,
                "windowDurationMins": 300,
                "resetsAt": 1798571855,
            },
            "secondary": {
                "usedPercent": 88,
                "windowDurationMins": 10080,
                "resetsAt": 1799122461,
            },
            "planType": "plus",
        }
        payload = {
            "ordinaryUsageAllowed": True,
            "rateLimits": other_bucket,
            "rateLimitsByLimitId": {"codex": codex_bucket, "other": other_bucket},
        }

        reading = parse_rpc_reading(
            _sample_account_result(email=self.email),
            payload,
            read_at=self.now,
        )
        self.assertEqual(reading.plan_type, "pro")
        self.assertEqual(reading.five_hour.used_percent, 18.0)
        self.assertEqual(reading.weekly.used_percent, 33.0)

        # 没有 rateLimitsByLimitId["codex"] 时退回 rateLimits。
        payload_fallback = {
            "ordinaryUsageAllowed": True,
            "rateLimits": other_bucket,
            "rateLimitsByLimitId": {"other": other_bucket},
        }
        fallback = parse_rpc_reading(
            _sample_account_result(email=self.email),
            payload_fallback,
            read_at=self.now,
        )
        self.assertEqual(fallback.five_hour.used_percent, 99.0)
        self.assertEqual(fallback.weekly.used_percent, 88.0)

    def test_parse_rpc_reading_allows_over_100_percent_and_null_resets_at(self) -> None:
        reading = parse_rpc_reading(
            _sample_account_result(email=self.email),
            _sample_rate_limits_result(
                primary={
                    "usedPercent": 125.5,
                    "windowDurationMins": 300,
                    "resetsAt": None,
                },
                secondary={
                    "usedPercent": 101,
                    "windowDurationMins": 10080,
                    "resetsAt": 1799122461,
                },
            ),
            read_at=self.now,
        )
        self.assertEqual(reading.five_hour.used_percent, 125.5)
        self.assertIsNone(reading.five_hour.resets_at)
        self.assertEqual(reading.weekly.used_percent, 101.0)

    def test_parse_rpc_reading_rejects_bad_numbers_and_malformed_windows(self) -> None:
        bad_percents = (
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
            -0.01,
            -5,
            "10",
            None,
        )
        for bad_val in bad_percents:
            with self.subTest(bad_percent=bad_val):
                with self.assertRaises(QuotaValidationError):
                    parse_rpc_reading(
                        _sample_account_result(email=self.email),
                        _sample_rate_limits_result(
                            primary={
                                "usedPercent": bad_val,
                                "windowDurationMins": 300,
                                "resetsAt": 1798571855,
                            }
                        ),
                        read_at=self.now,
                    )

        for bad_mins in (True, False, 0, -300, 300.0, "300", None):
            with self.subTest(bad_mins=bad_mins):
                with self.assertRaises(QuotaValidationError):
                    parse_rpc_reading(
                        _sample_account_result(email=self.email),
                        _sample_rate_limits_result(
                            primary={
                                "usedPercent": 10,
                                "windowDurationMins": bad_mins,
                                "resetsAt": 1798571855,
                            }
                        ),
                        read_at=self.now,
                    )

        for bad_resets in (True, False, 0, -1, 1798571855.5, "1798571855"):
            with self.subTest(bad_resets=bad_resets):
                with self.assertRaises(QuotaValidationError):
                    parse_rpc_reading(
                        _sample_account_result(email=self.email),
                        _sample_rate_limits_result(
                            primary={
                                "usedPercent": 10,
                                "windowDurationMins": 300,
                                "resetsAt": bad_resets,
                            }
                        ),
                        read_at=self.now,
                    )

        # 只要有一个窗口坏掉，整次读数就失败（不能静默忽略）。
        with self.assertRaises(QuotaValidationError):
            parse_rpc_reading(
                _sample_account_result(email=self.email),
                _sample_rate_limits_result(
                    primary="not-a-dict",
                    secondary={
                        "usedPercent": 9,
                        "windowDurationMins": 10080,
                        "resetsAt": 1799122461,
                    },
                ),
                read_at=self.now,
            )

        # 缺少邮箱或邮箱为空，且异常不带原文。
        with self.assertRaises(QuotaValidationError) as ctx:
            parse_rpc_reading(
                {"account": {"type": "chatgpt", "planType": "plus"}},
                _sample_rate_limits_result(account_id="acct_must_not_leak"),
                read_at=self.now,
            )
        self.assertNotIn("acct_must_not_leak", str(ctx.exception))

    def test_quota_window_constructor_rejects_bad_values(self) -> None:
        for bad_val in (True, float("nan"), -1, "10"):
            with self.subTest(bad_val=bad_val):
                with self.assertRaises(QuotaValidationError):
                    QuotaWindow(used_percent=bad_val, window_minutes=300, resets_at=None)

    def test_save_and_load_quota_roundtrip_mode_and_atomic_cleanup(self) -> None:
        reading = parse_rpc_reading(
            _sample_account_result(email=self.email),
            _sample_rate_limits_result(account_id="acct_secret_987"),
            read_at=self.now,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "nested" / "codex_quota.json"
            save_quota(target, reading)

            mode = stat.S_IMODE(target.stat().st_mode)
            self.assertEqual(mode, 0o600)

            raw_text = target.read_text(encoding="utf-8")
            self.assertNotIn(self.email, raw_text)
            self.assertNotIn(self.email.lower(), raw_text)
            self.assertNotIn("acct_secret_987", raw_text)

            raw_json = json.loads(raw_text)
            self.assertEqual(
                set(raw_json.keys()),
                {
                    "schema",
                    "read_at",
                    "account_fingerprint",
                    "plan_type",
                    "usage_allowed",
                    "five_hour",
                    "weekly",
                },
            )
            self.assertEqual(load_quota(target), reading)

            # 写入阶段 os.replace 失败时：旧文件不变、临时文件被清理。
            original_bytes = target.read_bytes()
            newer = parse_rpc_reading(
                _sample_account_result(email=self.email),
                _sample_rate_limits_result(ordinary_usage_allowed=False),
                read_at=self.now + timedelta(minutes=1),
            )
            with mock.patch("os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    save_quota(target, newer)
            self.assertEqual(target.read_bytes(), original_bytes)
            self.assertEqual([p.name for p in target.parent.iterdir()], ["codex_quota.json"])

    def test_load_quota_returns_none_on_invalid_or_oversized_files(self) -> None:
        reading = parse_rpc_reading(
            _sample_account_result(email=self.email),
            _sample_rate_limits_result(),
            read_at=self.now,
        )
        base_dict = reading.to_dict()

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            self.assertIsNone(load_quota(root / "missing.json"))
            self.assertIsNone(load_quota(root))

            bad_cases = {
                "bad_json": "{not json",
                "nan_json": json.dumps(base_dict).replace("0.0", "NaN"),
                "extra_key": json.dumps({**base_dict, "extra": 1}),
                "missing_key": json.dumps(
                    {k: v for k, v in base_dict.items() if k != "weekly"}
                ),
                "bad_schema": json.dumps({**base_dict, "schema": 2}),
                "bool_schema": json.dumps({**base_dict, "schema": True}),
                "naive_read_at": json.dumps(
                    {**base_dict, "read_at": "2026-12-29T15:00:00"}
                ),
                "bad_fingerprint": json.dumps(
                    {**base_dict, "account_fingerprint": "alice@example.com"}
                ),
                "bool_percent": json.dumps(
                    {
                        **base_dict,
                        "five_hour": {**base_dict["five_hour"], "used_percent": True},
                    }
                ),
                "neg_percent": json.dumps(
                    {
                        **base_dict,
                        "five_hour": {**base_dict["five_hour"], "used_percent": -1},
                    }
                ),
                "str_percent": json.dumps(
                    {
                        **base_dict,
                        "five_hour": {**base_dict["five_hour"], "used_percent": "5"},
                    }
                ),
                "wrong_slot_mins": json.dumps(
                    {
                        **base_dict,
                        "five_hour": {
                            **base_dict["five_hour"],
                            "window_minutes": WEEKLY_MINUTES,
                        },
                    }
                ),
                "extra_window_key": json.dumps(
                    {
                        **base_dict,
                        "five_hour": {**base_dict["five_hour"], "extra": 1},
                    }
                ),
                "int_usage_allowed": json.dumps({**base_dict, "usage_allowed": 1}),
            }
            for name, content in bad_cases.items():
                with self.subTest(case=name):
                    path = root / f"{name}.json"
                    path.write_text(content, encoding="utf-8")
                    self.assertIsNone(load_quota(path))

            # 超过 64 KB 必须返回 None；恰好 64 KB 的合法 JSON 仍可读。
            compact = json.dumps(base_dict, sort_keys=True).encode("utf-8")
            exact_path = root / "exact_64k.json"
            exact_path.write_bytes(compact + b" " * (MAX_QUOTA_FILE_BYTES - len(compact)))
            self.assertEqual(exact_path.stat().st_size, MAX_QUOTA_FILE_BYTES)
            self.assertEqual(load_quota(exact_path), reading)

            over_path = root / "over_64k.json"
            over_path.write_bytes(
                compact + b" " * (MAX_QUOTA_FILE_BYTES + 1 - len(compact))
            )
            self.assertEqual(over_path.stat().st_size, MAX_QUOTA_FILE_BYTES + 1)
            self.assertIsNone(load_quota(over_path))

    def test_load_quota_returns_none_when_json_nests_too_deep(self) -> None:
        # 新版 Python 对深嵌套抛 ValueError，旧版抛 RecursionError；直接模拟后者。
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex_quota.json"
            path.write_text("[" * 60000, encoding="utf-8")
            self.assertIsNone(load_quota(path))
            with mock.patch("pns.runtime.codex_quota.json.loads", side_effect=RecursionError):
                self.assertIsNone(load_quota(path))

    def test_quota_state_rules(self) -> None:
        base_five_hour = QuotaWindow(
            used_percent=0.0,
            window_minutes=FIVE_HOUR_MINUTES,
            resets_at=self.now - timedelta(minutes=10),
        )
        reading_allowed = QuotaReading(
            read_at=self.now,
            account_fingerprint=self.fp,
            plan_type="plus",
            usage_allowed=True,
            five_hour=base_five_hour,
            weekly=None,
        )
        reading_blocked = QuotaReading(
            read_at=self.now,
            account_fingerprint=self.fp,
            plan_type="plus",
            usage_allowed=False,
            five_hour=base_five_hour,
            weekly=None,
        )
        reading_null = QuotaReading(
            read_at=self.now,
            account_fingerprint=self.fp,
            plan_type="plus",
            usage_allowed=None,
            five_hour=base_five_hour,
            weekly=None,
        )

        # 正常 ALLOWED
        self.assertEqual(
            quota_state(
                reading_allowed,
                now=self.now + timedelta(minutes=5),
                expected_fingerprint=self.fp,
            ),
            QuotaState.ALLOWED,
        )
        # usage_allowed 为 null -> UNKNOWN（即使百分比 0%）
        self.assertEqual(
            quota_state(
                reading_null,
                now=self.now,
                expected_fingerprint=self.fp,
            ),
            QuotaState.UNKNOWN,
        )
        # 百分比 0% 且 resets_at 已过，但 usage_allowed=False -> 仍是 BLOCKED
        self.assertEqual(
            quota_state(
                reading_blocked,
                now=self.now,
                expected_fingerprint=self.fp,
            ),
            QuotaState.BLOCKED,
        )
        # reading 为 None -> UNKNOWN
        self.assertEqual(
            quota_state(None, now=self.now, expected_fingerprint=self.fp),
            QuotaState.UNKNOWN,
        )
        # 过期（超过 15 分钟）-> UNKNOWN；刚好 15 分钟仍有效
        self.assertEqual(
            quota_state(
                reading_allowed,
                now=self.now + DEFAULT_MAX_AGE,
                expected_fingerprint=self.fp,
            ),
            QuotaState.ALLOWED,
        )
        self.assertEqual(
            quota_state(
                reading_allowed,
                now=self.now + DEFAULT_MAX_AGE + timedelta(seconds=1),
                expected_fingerprint=self.fp,
            ),
            QuotaState.UNKNOWN,
        )
        # 来自未来（read_at 比 now 晚 2 分钟以上）-> UNKNOWN；刚好晚 2 分钟仍有效
        self.assertEqual(
            quota_state(
                reading_allowed,
                now=self.now - timedelta(minutes=2),
                expected_fingerprint=self.fp,
            ),
            QuotaState.ALLOWED,
        )
        self.assertEqual(
            quota_state(
                reading_allowed,
                now=self.now - timedelta(minutes=2, seconds=1),
                expected_fingerprint=self.fp,
            ),
            QuotaState.UNKNOWN,
        )
        # 指纹不一致 -> UNKNOWN
        other_fp = account_fingerprint("other@example.com")
        self.assertEqual(
            quota_state(
                reading_allowed,
                now=self.now,
                expected_fingerprint=other_fp,
            ),
            QuotaState.UNKNOWN,
        )
        # now 不带时区必须抛 ValueError
        with self.assertRaises(ValueError):
            quota_state(
                reading_allowed,
                now=datetime(2026, 12, 29, 15, 0, 0),
                expected_fingerprint=self.fp,
            )
        with self.assertRaises(ValueError):
            quota_state(
                None,
                now=datetime(2026, 12, 29, 15, 0, 0),
                expected_fingerprint=self.fp,
            )


if __name__ == "__main__":
    unittest.main()
