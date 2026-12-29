import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from pns.runtime.codex_quota import (
    QuotaState,
    account_fingerprint,
    load_quota,
    quota_state,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PROBE_SCRIPT = REPO_ROOT / "scripts" / "codex_quota_probe.py"

FAKE_CODEX_BODY = r'''import json
import os
import signal
import sys
import time

if os.environ.get("FAKE_IGNORE_SIGTERM") == "1":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

pid_file = os.environ.get("FAKE_PID_FILE")
if pid_file:
    with open(pid_file, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
        fh.flush()

meta_file = os.environ.get("FAKE_META_FILE")
if meta_file:
    with open(meta_file, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "argv": sys.argv[1:],
                "codex_home": os.environ.get("CODEX_HOME"),
            },
            fh,
        )
        fh.flush()

stderr_text = os.environ.get("FAKE_STDERR")
if stderr_text:
    sys.stderr.write(stderr_text + "\n")
    sys.stderr.flush()

mode = os.environ.get("FAKE_MODE", "ok")
req_log = os.environ.get("FAKE_REQ_LOG")


def record_msg(msg):
    if req_log:
        with open(req_log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(msg) + "\n")
            fh.flush()


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


if mode == "silent":
    time.sleep(60)
    sys.exit(0)

if mode == "half_line":
    sys.stdout.write('{"jsonrpc":"2.0","id":1,"result":')
    sys.stdout.flush()
    time.sleep(60)
    sys.exit(0)

if mode == "flood_notifications":
    payload = json.dumps({"jsonrpc": "2.0", "method": "heartbeat", "params": {"n": 1}}) + "\n"
    while True:
        try:
            sys.stdout.write(payload)
            sys.stdout.flush()
        except BrokenPipeError:
            break
        time.sleep(0.002)
    sys.exit(0)

email = os.environ.get("FAKE_EMAIL", "Alice@Example.COM")
account_id = os.environ.get("FAKE_ACCOUNT_ID", "acct_secret_42")
secret_token = os.environ.get("FAKE_TOKEN", "sk-secret-token-999")

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    record_msg(msg)
    method = msg.get("method")
    msg_id = msg.get("id")

    if method == "initialize":
        if mode == "interleaved_same_id":
            send({"jsonrpc": "2.0", "method": "server/notice", "params": {"step": 1}})
            send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "method": "account/chatgptAuthTokens/refresh",
                    "params": {},
                }
            )
        send({"jsonrpc": "2.0", "id": msg_id, "result": {"userAgent": "fake-codex"}})
        if mode == "exit_midway":
            sys.exit(0)
    elif method == "initialized":
        continue
    elif method == "account/read":
        if mode == "account_null":
            send({"jsonrpc": "2.0", "id": msg_id, "result": {"account": None}})
            continue
        if mode == "rpc_error_account":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {
                        "code": -32000,
                        "message": f"failed for {email} {account_id} {secret_token}",
                    },
                }
            )
            continue
        if mode == "interleaved_same_id":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "method": "item/tool/call",
                    "params": {"name": "shell"},
                }
            )
        send(
            {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "account": {
                        "type": "chatgpt",
                        "planType": "plus",
                        "email": email,
                    }
                },
            }
        )
    elif method == "account/rateLimits/read":
        if mode == "rpc_error":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {
                        "code": -32001,
                        "message": f"boom {email} {account_id} {secret_token}",
                        "data": {"email": email, "accountId": account_id, "token": secret_token},
                    },
                }
            )
            continue
        if mode == "bad_percent_nan":
            sys.stdout.write(
                '{"jsonrpc":"2.0","id":'
                + str(msg_id)
                + ',"result":{"ordinaryUsageAllowed":true,"rateLimits":{"limitId":"codex",'
                + '"primary":{"usedPercent":NaN,"windowDurationMins":300,"resetsAt":1798571855},'
                + '"secondary":null,"planType":"plus"}}}\n'
            )
            sys.stdout.flush()
            continue
        if mode == "bad_percent_bool":
            bad_val = True
        elif mode == "bad_percent_neg":
            bad_val = -1
        elif mode == "bad_percent_str":
            bad_val = "10"
        else:
            bad_val = None

        if bad_val is not None:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "ordinaryUsageAllowed": True,
                        "rateLimits": {
                            "limitId": "codex",
                            "primary": {
                                "usedPercent": bad_val,
                                "windowDurationMins": 300,
                                "resetsAt": 1798571855,
                            },
                            "secondary": {
                                "usedPercent": 9,
                                "windowDurationMins": 10080,
                                "resetsAt": 1799122461,
                            },
                            "planType": "plus",
                        },
                        "accountId": account_id,
                    },
                }
            )
            continue

        if mode == "interleaved_same_id":
            send({"jsonrpc": "2.0", "method": "account/rateLimits/updated", "params": {}})
            send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "method": "account/chatgptAuthTokens/refresh",
                    "params": {"reason": "unauthorized"},
                }
            )

        codex_bucket = {
            "limitId": "codex",
            "primary": {
                "usedPercent": 0,
                "windowDurationMins": 300,
                "resetsAt": 1798571855,
            },
            "secondary": {
                "usedPercent": 9,
                "windowDurationMins": 10080,
                "resetsAt": 1799122461,
            },
            "planType": "plus",
            "rateLimitReachedType": None,
        }
        if mode == "prefer_codex":
            other_bucket = {
                "limitId": "other",
                "primary": {
                    "usedPercent": 77,
                    "windowDurationMins": 300,
                    "resetsAt": 1798571855,
                },
                "secondary": {
                    "usedPercent": 88,
                    "windowDurationMins": 10080,
                    "resetsAt": 1799122461,
                },
                "planType": "team",
            }
            result = {
                "ordinaryUsageAllowed": True,
                "rateLimits": other_bucket,
                "rateLimitsByLimitId": {"codex": codex_bucket},
                "accountId": account_id,
            }
        else:
            result = {
                "ordinaryUsageAllowed": True,
                "rateLimits": codex_bucket,
                "rateLimitsByLimitId": {"codex": codex_bucket},
                "accountId": account_id,
            }
        send({"jsonrpc": "2.0", "id": msg_id, "result": result})
'''


def _process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class TestCodexQuotaProbe(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.fake_codex = self.root / "fake-codex"
        self.fake_codex.write_text(
            f"#!{sys.executable}\n{FAKE_CODEX_BODY}",
            encoding="utf-8",
        )
        os.chmod(self.fake_codex, 0o755)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _run_probe(
        self,
        *,
        out_path: Path,
        timeout: float = 5.0,
        codex_bin: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], float]:
        env = dict(os.environ)
        if extra_env:
            env.update(extra_env)
        cmd = [
            sys.executable,
            str(PROBE_SCRIPT),
            "--codex",
            codex_bin if codex_bin is not None else str(self.fake_codex),
            "--out",
            str(out_path),
            "--timeout",
            str(timeout),
        ]
        started = time.monotonic()
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=env,
            timeout=max(timeout + 5.0, 6.0),
        )
        elapsed = time.monotonic() - started
        return completed, elapsed

    def _assert_child_reaped(self, pid_file: Path) -> None:
        if not pid_file.exists():
            return
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        # 给内核极短时间回收退出态，随后确认进程确实不存在。
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline and _process_exists(pid):
            time.sleep(0.02)
        self.assertFalse(_process_exists(pid), f"子进程 {pid} 仍有残留")

    def test_normal_probe_end_to_end_and_protocol_discipline(self) -> None:
        out_path = self.root / "codex_quota.json"
        pid_file = self.root / "child.pid"
        meta_file = self.root / "meta.json"
        req_log = self.root / "requests.jsonl"
        codex_home = str(self.root / "custom-codex-home")
        email = "Secret.Alice@Example.COM"
        account_id = "acct_secret_end2end"
        secret_token = "sk-secret-stderr-token"

        completed, _ = self._run_probe(
            out_path=out_path,
            extra_env={
                "CODEX_HOME": codex_home,
                "FAKE_MODE": "ok",
                "FAKE_PID_FILE": str(pid_file),
                "FAKE_META_FILE": str(meta_file),
                "FAKE_REQ_LOG": str(req_log),
                "FAKE_EMAIL": email,
                "FAKE_ACCOUNT_ID": account_id,
                "FAKE_STDERR": f"debug stderr {email} {account_id} {secret_token}",
            },
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stderr, "")
        self.assertEqual(
            completed.stdout.strip(),
            "five_hour=0% weekly=9% usage_allowed=true",
        )
        self.assertEqual(len(completed.stdout.splitlines()), 1)
        self._assert_child_reaped(pid_file)

        # 验证子进程参数与 CODEX_HOME 继承。
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        self.assertEqual(meta["argv"], ["app-server", "--listen", "stdio://"])
        self.assertEqual(meta["codex_home"], codex_home)

        # 验证只发了协议规定的 3 个请求 + 1 个通知。
        sent = [json.loads(line) for line in req_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(
            [m.get("method") for m in sent],
            ["initialize", "initialized", "account/read", "account/rateLimits/read"],
        )
        self.assertIn("clientInfo", sent[0]["params"])
        self.assertEqual(
            set(sent[0]["params"]["clientInfo"].keys()),
            {"name", "title", "version"},
        )
        self.assertNotIn("id", sent[1])
        self.assertEqual(sent[2]["params"], {})
        self.assertNotIn("params", sent[3])

        # 验证文件权限、读回与状态判断，以及零敏感信息泄漏。
        self.assertEqual(stat.S_IMODE(out_path.stat().st_mode), 0o600)
        file_text = out_path.read_text(encoding="utf-8")
        for secret in (email, email.lower(), account_id, secret_token):
            self.assertNotIn(secret, completed.stdout)
            self.assertNotIn(secret, completed.stderr)
            self.assertNotIn(secret, file_text)

        reading = load_quota(out_path)
        self.assertIsNotNone(reading)
        self.assertEqual(reading.account_fingerprint, account_fingerprint(email))
        self.assertEqual(reading.five_hour.used_percent, 0.0)
        self.assertEqual(reading.weekly.used_percent, 9.0)
        self.assertEqual(
            quota_state(
                reading,
                now=datetime.now(timezone.utc),
                expected_fingerprint=account_fingerprint(email),
            ),
            QuotaState.ALLOWED,
        )

    def test_interleaved_server_request_with_same_id_is_ignored(self) -> None:
        out_path = self.root / "codex_quota.json"
        pid_file = self.root / "child.pid"
        completed, _ = self._run_probe(
            out_path=out_path,
            extra_env={
                "FAKE_MODE": "interleaved_same_id",
                "FAKE_PID_FILE": str(pid_file),
            },
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(
            completed.stdout.strip(),
            "five_hour=0% weekly=9% usage_allowed=true",
        )
        self._assert_child_reaped(pid_file)
        reading = load_quota(out_path)
        self.assertIsNotNone(reading)
        self.assertEqual(reading.weekly.used_percent, 9.0)

    def test_prefers_codex_bucket_end_to_end(self) -> None:
        out_path = self.root / "codex_quota.json"
        pid_file = self.root / "child.pid"
        completed, _ = self._run_probe(
            out_path=out_path,
            extra_env={
                "FAKE_MODE": "prefer_codex",
                "FAKE_PID_FILE": str(pid_file),
            },
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self._assert_child_reaped(pid_file)
        reading = load_quota(out_path)
        self.assertIsNotNone(reading)
        self.assertEqual(reading.five_hour.used_percent, 0.0)
        self.assertEqual(reading.weekly.used_percent, 9.0)

    def test_failure_modes_preserve_old_file_timeout_and_reap_child(self) -> None:
        old_bytes = b'{"sentinel":"keep-me-intact-byte-for-byte"}\n'
        cases = [
            ("silent", "timeout", 0.6),
            ("half_line", "timeout", 0.6),
            ("flood_notifications", "timeout", 0.6),
            ("exit_midway", "bad_response", 2.0),
            ("rpc_error", "rpc_error", 2.0),
            ("account_null", "not_logged_in", 2.0),
        ]
        secret_email = "leak-check@example.com"
        secret_account_id = "acct_leak_check_777"
        secret_token = "sk-leak-check-token-888"

        for mode, expected_reason, timeout_sec in cases:
            with self.subTest(mode=mode):
                out_path = self.root / f"out_{mode}.json"
                out_path.write_bytes(old_bytes)
                pid_file = self.root / f"pid_{mode}.txt"

                completed, elapsed = self._run_probe(
                    out_path=out_path,
                    timeout=timeout_sec,
                    extra_env={
                        "FAKE_MODE": mode,
                        "FAKE_PID_FILE": str(pid_file),
                        "FAKE_EMAIL": secret_email,
                        "FAKE_ACCOUNT_ID": secret_account_id,
                        "FAKE_TOKEN": secret_token,
                        "FAKE_STDERR": f"{secret_email} {secret_account_id} {secret_token}",
                    },
                )

                self.assertNotEqual(completed.returncode, 0)
                self.assertLess(elapsed, timeout_sec + 2.0)
                self.assertEqual(completed.stdout, "")
                self.assertEqual(
                    completed.stderr.strip(),
                    f"codex-quota-probe failed: {expected_reason}",
                )
                self.assertEqual(len(completed.stderr.splitlines()), 1)
                self.assertEqual(out_path.read_bytes(), old_bytes)
                self._assert_child_reaped(pid_file)

                for secret in (secret_email, secret_account_id, secret_token):
                    self.assertNotIn(secret, completed.stdout)
                    self.assertNotIn(secret, completed.stderr)
                    self.assertNotIn(secret, out_path.read_text(encoding="utf-8"))

    def test_sigterm_ignoring_child_is_killed_after_grace(self) -> None:
        out_path = self.root / "out_sigkill.json"
        old_bytes = b"old-content"
        out_path.write_bytes(old_bytes)
        pid_file = self.root / "pid_sigkill.txt"

        completed, elapsed = self._run_probe(
            out_path=out_path,
            timeout=0.3,
            extra_env={
                "FAKE_MODE": "silent",
                "FAKE_IGNORE_SIGTERM": "1",
                "FAKE_PID_FILE": str(pid_file),
            },
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(completed.stderr.strip(), "codex-quota-probe failed: timeout")
        self.assertLess(elapsed, 3.0)
        self.assertEqual(out_path.read_bytes(), old_bytes)
        self._assert_child_reaped(pid_file)

    def test_bad_numeric_values_rejected_without_touching_old_file(self) -> None:
        old_bytes = b"untouched-bytes"
        for mode in (
            "bad_percent_bool",
            "bad_percent_nan",
            "bad_percent_neg",
            "bad_percent_str",
        ):
            with self.subTest(mode=mode):
                out_path = self.root / f"out_{mode}.json"
                out_path.write_bytes(old_bytes)
                pid_file = self.root / f"pid_{mode}.txt"
                completed, _ = self._run_probe(
                    out_path=out_path,
                    timeout=2.0,
                    extra_env={"FAKE_MODE": mode, "FAKE_PID_FILE": str(pid_file)},
                )
                self.assertNotEqual(completed.returncode, 0)
                self.assertEqual(completed.stdout, "")
                self.assertEqual(
                    completed.stderr.strip(),
                    "codex-quota-probe failed: bad_response",
                )
                self.assertEqual(out_path.read_bytes(), old_bytes)
                self._assert_child_reaped(pid_file)

    def test_spawn_failed_and_write_failed(self) -> None:
        out_path = self.root / "out_spawn.json"
        old_bytes = b"keep-spawn"
        out_path.write_bytes(old_bytes)
        completed, _ = self._run_probe(
            out_path=out_path,
            codex_bin=str(self.root / "does-not-exist-codex"),
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout, "")
        self.assertEqual(completed.stderr.strip(), "codex-quota-probe failed: spawn_failed")
        self.assertEqual(out_path.read_bytes(), old_bytes)

        # --out 指向一个已存在的目录，os.replace 必然失败 -> write_failed。
        out_dir = self.root / "existing_dir"
        out_dir.mkdir()
        pid_file = self.root / "pid_write_fail.txt"
        completed_w, _ = self._run_probe(
            out_path=out_dir,
            extra_env={"FAKE_MODE": "ok", "FAKE_PID_FILE": str(pid_file)},
        )
        self.assertNotEqual(completed_w.returncode, 0)
        self.assertEqual(completed_w.stdout, "")
        self.assertEqual(
            completed_w.stderr.strip(),
            "codex-quota-probe failed: write_failed",
        )
        self._assert_child_reaped(pid_file)


if __name__ == "__main__":
    unittest.main()
