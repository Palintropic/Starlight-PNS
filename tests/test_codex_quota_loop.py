# tests/test_codex_quota_loop.py — 读额度循环、退避、信号收尾与日志脱敏测试
#
# 所有时间等待均用假时钟 / 假 sleep，不真等；只有 SIGTERM / SIGINT 中途打断
# 探测的测试起真实子进程配假 codex，验证 2 秒内退出并把探测子进程收干净。
#
# 运行: python -m unittest tests.test_codex_quota_loop -v
from __future__ import annotations

import io
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (str(REPO_ROOT), str(REPO_ROOT / "scripts")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import codex_quota_loop  # noqa: E402
from codex_quota_probe import (  # noqa: E402
    ProbeError,
    ProbeFailureReason,
    format_failure_line,
    format_success_line,
    run_probe,
)
from pns.runtime.codex_quota import (  # noqa: E402
    QuotaReading,
    QuotaWindow,
    account_fingerprint,
    save_quota,
)

LOOP_SCRIPT = REPO_ROOT / "scripts" / "codex_quota_loop.py"


def _sample_reading(read_at: datetime | None = None) -> QuotaReading:
    ts = read_at or datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
    return QuotaReading(
        read_at=ts,
        account_fingerprint=account_fingerprint("secret.user@example.com"),
        plan_type="plus",
        usage_allowed=True,
        five_hour=QuotaWindow(
            used_percent=25.0,
            window_minutes=300,
            resets_at=ts + timedelta(hours=3),
        ),
        weekly=QuotaWindow(
            used_percent=40.0,
            window_minutes=10080,
            resets_at=ts + timedelta(days=4),
        ),
    )


def _write_fake_codex(directory: Path, body: str) -> Path:
    script = directory / "fake_codex"
    script.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    script.chmod(0o755)
    return script


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_for_file_pid(pid_file: Path, timeout: float = 3.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pid_file.exists():
            text = pid_file.read_text(encoding="utf-8").strip()
            if text.isdigit():
                return int(text)
        time.sleep(0.02)
    raise AssertionError(f"等待假 codex 写入 PID 超时：{pid_file}")


class IntervalConfigTests(unittest.TestCase):
    def test_default_and_valid_boundaries(self):
        self.assertEqual(codex_quota_loop.parse_interval_seconds({}), 300)
        self.assertEqual(
            codex_quota_loop.parse_interval_seconds(
                {"PNS_CODEX_QUOTA_INTERVAL_SECONDS": "60"}
            ),
            60,
        )
        self.assertEqual(
            codex_quota_loop.parse_interval_seconds(
                {"PNS_CODEX_QUOTA_INTERVAL_SECONDS": "300"}
            ),
            300,
        )
        self.assertEqual(
            codex_quota_loop.parse_interval_seconds(
                {"PNS_CODEX_QUOTA_INTERVAL_SECONDS": "3600"}
            ),
            3600,
        )

    def test_invalid_interval_exits_with_fixed_message_without_echoing_value(self):
        bad_values = [
            "",
            "   ",
            "59",
            "3601",
            "0",
            "-300",
            "300.5",
            "abc",
            "sk-secret-token-leak-12345",
            "alice@example.com",
        ]
        for raw in bad_values:
            with self.subTest(raw=raw):
                stdout = io.StringIO()
                stderr = io.StringIO()
                rc = codex_quota_loop.main(
                    ["--out", "/tmp/unused.json"],
                    env={"PNS_CODEX_QUOTA_INTERVAL_SECONDS": raw},
                    stdout=stdout,
                    stderr=stderr,
                    install_signals=False,
                )
                self.assertNotEqual(rc, 0)
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(
                    stderr.getvalue().strip(),
                    codex_quota_loop.INVALID_INTERVAL_MESSAGE,
                )
                if len(raw.strip()) >= 2:
                    self.assertNotIn(raw.strip(), stderr.getvalue())


class LoopBackoffAndRecoveryTests(unittest.TestCase):
    def test_startup_probes_immediately_then_backoff_caps_at_1800_and_recovers(self):
        reading = _sample_reading()
        outcomes = [
            reading,  # 1: 启动立即成功 -> 300 + jitter
            ProbeError(ProbeFailureReason.NOT_LOGGED_IN),  # 2: fail #1 -> 600 + jitter
            ProbeError(ProbeFailureReason.TIMEOUT),  # 3: fail #2 -> 1200 + jitter
            ProbeError(ProbeFailureReason.RPC_ERROR),  # 4: fail #3 -> 1800 + jitter (cap)
            ProbeError(ProbeFailureReason.RPC_ERROR),  # 5: fail #4 -> 1800 + jitter (stay capped)
            reading,  # 6: 恢复成功 -> 300 + jitter
        ]
        jitters = [5.0, 10.0, 15.0, 20.0, 25.0, 3.0]
        events = []
        sleeps = []

        def fake_probe(_bin, _out, *, timeout):
            events.append(("probe", timeout))
            item = outcomes.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        def fake_jitter(lo, hi):
            self.assertEqual((lo, hi), (0.0, 30.0))
            return jitters.pop(0)

        def fake_sleep(seconds):
            events.append(("sleep", seconds))
            sleeps.append(seconds)
            if not outcomes:
                raise codex_quota_loop._ShutdownRequested()

        stdout = io.StringIO()
        stderr = io.StringIO()
        rc = codex_quota_loop.run_loop(
            "codex",
            "/tmp/quota.json",
            base_interval=300,
            probe_fn=fake_probe,
            sleep_fn=fake_sleep,
            jitter_fn=fake_jitter,
            stdout=stdout,
            stderr=stderr,
        )
        self.assertEqual(rc, 0)
        # 启动必须先读一次再睡。
        self.assertEqual(events[0][0], "probe")
        self.assertEqual(
            sleeps,
            [305.0, 610.0, 1215.0, 1820.0, 1825.0, 303.0],
        )
        self.assertEqual(
            stdout.getvalue().splitlines(),
            [format_success_line(reading), format_success_line(reading)],
        )
        self.assertEqual(
            stderr.getvalue().splitlines(),
            [
                format_failure_line(ProbeFailureReason.NOT_LOGGED_IN),
                format_failure_line(ProbeFailureReason.TIMEOUT),
                format_failure_line(ProbeFailureReason.RPC_ERROR),
                format_failure_line(ProbeFailureReason.RPC_ERROR),
            ],
        )

    def test_not_logged_in_keeps_running_instead_of_exiting(self):
        attempts = 0
        sleeps = []

        def fake_probe(_bin, _out, *, timeout):
            nonlocal attempts
            attempts += 1
            raise ProbeError(ProbeFailureReason.NOT_LOGGED_IN)

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                raise codex_quota_loop._ShutdownRequested()

        stderr = io.StringIO()
        rc = codex_quota_loop.run_loop(
            "codex",
            "/tmp/quota.json",
            base_interval=120,
            probe_fn=fake_probe,
            sleep_fn=fake_sleep,
            jitter_fn=lambda _a, _b: 0.0,
            stdout=io.StringIO(),
            stderr=stderr,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(attempts, 3)
        self.assertEqual(sleeps, [240.0, 480.0, 960.0])
        self.assertEqual(
            stderr.getvalue().splitlines(),
            [format_failure_line(ProbeFailureReason.NOT_LOGGED_IN)] * 3,
        )

    def test_large_base_interval_never_speeds_up_on_failure(self):
        self.assertEqual(
            codex_quota_loop.compute_sleep_seconds(
                2400, 1, jitter_fn=lambda _a, _b: 0.0
            ),
            2400.0,
        )
        self.assertEqual(
            codex_quota_loop.compute_sleep_seconds(
                3600, 3, jitter_fn=lambda _a, _b: 12.0
            ),
            3612.0,
        )


class LogRedactionTests(unittest.TestCase):
    def test_logs_never_contain_fake_email_token_or_server_raw_message(self):
        fake_email = "canary.user@secret-domain.invalid"
        fake_token = "eyJhbGciOiJSUzI1NiJ9.FAKE_CANARY_TOKEN_999"
        fake_account = "acct_canary_secret_777"
        fake_raw_err = f"upstream exploded for {fake_email} {fake_token} {fake_account}"

        fake_codex_body = f"""
import json, os, sys
mode = os.environ["TEST_FAKE_MODE"]
sys.stderr.write("stderr leak: {fake_email} {fake_token} {fake_account}\\n")
sys.stderr.flush()
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"banner": "{fake_token}"}}}}), flush=True)
    elif method == "initialized":
        continue
    elif method == "account/read":
        if mode == "rpc_error":
            print(json.dumps({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32000, "message": "{fake_raw_err}"}}}}), flush=True)
            continue
        if mode == "not_logged_in":
            print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"account": None}}}}), flush=True)
            continue
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"account": {{"type": "chatgpt", "email": "{fake_email}", "accountId": "{fake_account}", "planType": "plus"}}}}}}), flush=True)
    elif method == "account/rateLimits/read":
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"ordinaryUsageAllowed": True, "rateLimits": {{"primary": {{"usedPercent": 12, "windowDurationMins": 300, "resetsAt": 1767090000}}, "secondary": {{"usedPercent": 34, "windowDurationMins": 10080, "resetsAt": 1767500000}}}}}}}}), flush=True)
"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bin = _write_fake_codex(tmp_path, fake_codex_body)
            out_file = tmp_path / "codex_quota.json"

            modes = ["ok", "rpc_error", "not_logged_in", "unexpected_exception"]
            stdout = io.StringIO()
            stderr = io.StringIO()

            def probe_dispatch(codex_bin, out_path, *, timeout):
                mode = modes.pop(0)
                if mode == "unexpected_exception":
                    raise RuntimeError(fake_raw_err)
                old = os.environ.get("TEST_FAKE_MODE")
                os.environ["TEST_FAKE_MODE"] = mode
                try:
                    return run_probe(codex_bin, out_path, timeout=timeout)
                finally:
                    if old is None:
                        os.environ.pop("TEST_FAKE_MODE", None)
                    else:
                        os.environ["TEST_FAKE_MODE"] = old

            def stop_after_modes(_seconds):
                if not modes:
                    raise codex_quota_loop._ShutdownRequested()

            rc = codex_quota_loop.run_loop(
                str(fake_bin),
                out_file,
                base_interval=300,
                timeout=5.0,
                probe_fn=probe_dispatch,
                sleep_fn=stop_after_modes,
                jitter_fn=lambda _a, _b: 0.0,
                stdout=stdout,
                stderr=stderr,
            )
            self.assertEqual(rc, 0)
            combined = stdout.getvalue() + "\n" + stderr.getvalue()
            for secret in (fake_email, fake_token, fake_account, "upstream exploded"):
                self.assertNotIn(secret, combined)
            self.assertIn("five_hour=12% weekly=34% usage_allowed=true", stdout.getvalue())
            self.assertEqual(
                stderr.getvalue().splitlines(),
                [
                    "codex-quota-probe failed: rpc_error",
                    "codex-quota-probe failed: not_logged_in",
                    "codex-quota-probe failed: bad_response",
                ],
            )


class SignalShutdownTests(unittest.TestCase):
    def _run_mid_probe_signal_case(self, sig: int, *, ignore_sigterm: bool) -> None:
        fake_body = """
import os, signal, time
if os.environ.get("FAKE_IGNORE_SIGTERM") == "1":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(os.environ["FAKE_PID_FILE"], "w", encoding="utf-8") as fh:
    fh.write(str(os.getpid()))
    fh.flush()
time.sleep(60)
"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bin = _write_fake_codex(tmp_path, fake_body)
            pid_file = tmp_path / "child.pid"
            out_file = tmp_path / "codex_quota.json"
            env = os.environ.copy()
            env["FAKE_PID_FILE"] = str(pid_file)
            if ignore_sigterm:
                env["FAKE_IGNORE_SIGTERM"] = "1"
            else:
                env.pop("FAKE_IGNORE_SIGTERM", None)

            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(LOOP_SCRIPT),
                    "--codex",
                    str(fake_bin),
                    "--out",
                    str(out_file),
                    "--timeout",
                    "30",
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                child_pid = _wait_for_file_pid(pid_file, timeout=3.0)
                self.assertTrue(_pid_alive(child_pid))

                started = time.monotonic()
                proc.send_signal(sig)
                proc.wait(timeout=2.0)
                elapsed = time.monotonic() - started
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

            self.assertEqual(proc.returncode, 0)
            self.assertLess(elapsed, 2.0, f"收到信号后超过 2 秒才退出：{elapsed:.2f}s")
            # 等待极短片刻确认内核已完成进程回收。
            reap_deadline = time.monotonic() + 0.5
            while _pid_alive(child_pid) and time.monotonic() < reap_deadline:
                time.sleep(0.02)
            self.assertFalse(_pid_alive(child_pid), f"探测子进程 {child_pid} 未收干净")

    def test_sigterm_mid_probe_exits_within_2s_and_reaps_child(self):
        self._run_mid_probe_signal_case(signal.SIGTERM, ignore_sigterm=False)

    def test_sigterm_mid_probe_kills_stubborn_child_within_2s(self):
        self._run_mid_probe_signal_case(signal.SIGTERM, ignore_sigterm=True)

    def test_sigint_mid_probe_exits_within_2s_and_reaps_child(self):
        self._run_mid_probe_signal_case(signal.SIGINT, ignore_sigterm=False)


class ConfigSyncAndHealthcheckTests(unittest.TestCase):
    def test_sync_config_toml_overwrites_existing_file_and_sets_0600(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            template = tmp_path / "template.toml"
            template.write_text('cli_auth_credentials_store = "file"\n', encoding="utf-8")
            codex_home = tmp_path / "codex-home"
            codex_home.mkdir()
            old = codex_home / "config.toml"
            old.write_text('web_search = "live"\n', encoding="utf-8")

            dest = codex_quota_loop.sync_config_toml(template, codex_home)
            self.assertEqual(dest, old)
            self.assertEqual(dest.read_text(encoding="utf-8"), template.read_text(encoding="utf-8"))
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)

    def test_healthcheck_freshness_window_with_fake_clock(self):
        base_now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            quota_file = Path(tmp) / "codex_quota.json"
            self.assertEqual(codex_quota_loop.check_health(quota_file, now=base_now), 1)

            save_quota(quota_file, _sample_reading(base_now - timedelta(minutes=19, seconds=59)))
            self.assertEqual(codex_quota_loop.check_health(quota_file, now=base_now), 0)

            save_quota(quota_file, _sample_reading(base_now - timedelta(minutes=20)))
            self.assertEqual(codex_quota_loop.check_health(quota_file, now=base_now), 0)

            save_quota(quota_file, _sample_reading(base_now - timedelta(minutes=20, seconds=1)))
            self.assertEqual(codex_quota_loop.check_health(quota_file, now=base_now), 1)

            save_quota(quota_file, _sample_reading(base_now + timedelta(minutes=3)))
            self.assertEqual(codex_quota_loop.check_health(quota_file, now=base_now), 1)

            quota_file.write_text("{broken json", encoding="utf-8")
            self.assertEqual(codex_quota_loop.check_health(quota_file, now=base_now), 1)

    def test_loop_script_has_no_login_or_logout_capability(self):
        source = LOOP_SCRIPT.read_text(encoding="utf-8")
        for forbidden in ("account/login", "account/logout", "codex login", "codex logout", "--device-auth"):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
