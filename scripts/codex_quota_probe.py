#!/usr/bin/env python3
# scripts/codex_quota_probe.py — 通过 codex app-server (stdio) 读取一次额度并原子落盘
#
# 只发协议规定的三个请求和一个通知：
#   initialize -> 等回应 -> initialized -> account/read -> account/rateLimits/read
# 不开对话、不登录、不登出、不用重置券。失败时不碰旧输出文件，且 stderr 只打一行
# 固定文案加封闭枚举原因，不泄漏任何服务端原文、邮箱或 accountId。
from __future__ import annotations

import argparse
import json
import math
import os
import selectors
import subprocess
import sys
import time
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence, Union

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pns.runtime.codex_quota import (  # noqa: E402
    QuotaReading,
    QuotaValidationError,
    QuotaWindow,
    parse_rpc_reading,
    save_quota,
)

DEFAULT_CODEX_BIN = "codex"
DEFAULT_TIMEOUT_SECONDS = 20.0
TERMINATE_GRACE_SECONDS = 1.0
MAX_LINE_BYTES = 1024 * 1024
_READ_CHUNK_BYTES = 8192

_CLIENT_INFO = {
    "name": "pns-codex-quota-probe",
    "title": "PNS Codex Quota Probe",
    "version": "1.0.0",
}


class ProbeFailureReason(str, Enum):
    TIMEOUT = "timeout"
    NOT_LOGGED_IN = "not_logged_in"
    BAD_RESPONSE = "bad_response"
    RPC_ERROR = "rpc_error"
    SPAWN_FAILED = "spawn_failed"
    WRITE_FAILED = "write_failed"
    INVALID_ARGS = "invalid_args"


class ProbeError(RuntimeError):
    """探针失败，只携带封闭枚举原因，不带服务端原始消息。"""

    def __init__(self, reason: ProbeFailureReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


def _reject_json_constant(_value: str) -> Any:
    raise ValueError("JSON 不允许 NaN 或 Infinity")


def _write_message(stdin_fd: int, payload: Dict[str, Any], deadline: float) -> None:
    raw = (json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    view = memoryview(raw)
    sent = 0
    with selectors.DefaultSelector() as selector:
        selector.register(stdin_fd, selectors.EVENT_WRITE)
        while sent < len(view):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProbeError(ProbeFailureReason.TIMEOUT)
            events = selector.select(timeout=remaining)
            if not events:
                raise ProbeError(ProbeFailureReason.TIMEOUT)
            try:
                written = os.write(stdin_fd, view[sent:])
            except BlockingIOError:
                continue
            except OSError:
                raise ProbeError(ProbeFailureReason.BAD_RESPONSE) from None
            if written <= 0:
                raise ProbeError(ProbeFailureReason.BAD_RESPONSE)
            sent += written


class _StdioLineReader:
    """带总时限与单行上限的非阻塞行读取器，防止半行或通知洪泛拖死探针。"""

    def __init__(self, fd: int, *, max_line_bytes: int = MAX_LINE_BYTES) -> None:
        self._fd = fd
        self._max_line_bytes = max_line_bytes
        self._buf = bytearray()
        self._selector = selectors.DefaultSelector()
        self._selector.register(fd, selectors.EVENT_READ)

    def close(self) -> None:
        self._selector.close()

    def __enter__(self) -> "_StdioLineReader":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def read_line(self, deadline: float) -> bytes:
        while True:
            if time.monotonic() >= deadline:
                raise ProbeError(ProbeFailureReason.TIMEOUT)
            newline_idx = self._buf.find(b"\n")
            if newline_idx != -1:
                if newline_idx > self._max_line_bytes:
                    raise ProbeError(ProbeFailureReason.BAD_RESPONSE)
                line = bytes(self._buf[:newline_idx])
                del self._buf[: newline_idx + 1]
                if line.endswith(b"\r"):
                    line = line[:-1]
                return line
            if len(self._buf) > self._max_line_bytes:
                raise ProbeError(ProbeFailureReason.BAD_RESPONSE)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProbeError(ProbeFailureReason.TIMEOUT)
            events = self._selector.select(timeout=remaining)
            if not events:
                raise ProbeError(ProbeFailureReason.TIMEOUT)
            try:
                chunk = os.read(self._fd, _READ_CHUNK_BYTES)
            except BlockingIOError:
                continue
            except OSError:
                raise ProbeError(ProbeFailureReason.BAD_RESPONSE) from None
            if not chunk:
                # 还没等到目标回应就 EOF（包括只吐半行后退出）。
                raise ProbeError(ProbeFailureReason.BAD_RESPONSE)
            self._buf.extend(chunk)


def _read_response(reader: _StdioLineReader, expected_id: int, deadline: float) -> Any:
    """读取直到匹配 expected_id 的 JSON-RPC 回应；通知与服务端请求一律忽略。"""
    while True:
        raw_line = reader.read_line(deadline)
        if not raw_line.strip():
            continue
        try:
            text = raw_line.decode("utf-8")
            message = json.loads(text, parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError):
            raise ProbeError(ProbeFailureReason.BAD_RESPONSE) from None
        if not isinstance(message, dict):
            raise ProbeError(ProbeFailureReason.BAD_RESPONSE)
        # 带 method 的是通知（无 id）或服务端发起的请求（有 id），不能当回应。
        if "method" in message:
            continue
        msg_id = message.get("id")
        if type(msg_id) is not int or msg_id != expected_id:
            continue
        if "error" in message and message["error"] is not None:
            raise ProbeError(ProbeFailureReason.RPC_ERROR)
        if "result" not in message:
            raise ProbeError(ProbeFailureReason.BAD_RESPONSE)
        return message["result"]


def _cleanup_process(proc: subprocess.Popen[bytes]) -> None:
    """不论成败都把子进程收干净：先关 stdin、terminate，1 秒后 kill，再 wait。"""
    if proc.stdin is not None:
        try:
            proc.stdin.close()
        except OSError:
            pass
    try:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=TERMINATE_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    pass
        else:
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass


def query_codex_quota(
    codex_bin: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> QuotaReading:
    """启动 codex app-server 询问一次额度并校验返回，不写文件。"""
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ProbeError(ProbeFailureReason.INVALID_ARGS)

    deadline = time.monotonic() + float(timeout)
    try:
        proc = subprocess.Popen(
            [codex_bin, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except OSError:
        raise ProbeError(ProbeFailureReason.SPAWN_FAILED) from None

    try:
        if proc.stdin is None or proc.stdout is None:
            raise ProbeError(ProbeFailureReason.SPAWN_FAILED)
        stdin_fd = proc.stdin.fileno()
        stdout_fd = proc.stdout.fileno()
        os.set_blocking(stdin_fd, False)
        os.set_blocking(stdout_fd, False)

        with _StdioLineReader(stdout_fd) as reader:
            _write_message(
                stdin_fd,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": _CLIENT_INFO},
                },
                deadline,
            )
            _read_response(reader, 1, deadline)

            _write_message(
                stdin_fd,
                {"jsonrpc": "2.0", "method": "initialized"},
                deadline,
            )

            _write_message(
                stdin_fd,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "account/read",
                    "params": {},
                },
                deadline,
            )
            account_result = _read_response(reader, 2, deadline)
            if not isinstance(account_result, dict) or "account" not in account_result:
                raise ProbeError(ProbeFailureReason.BAD_RESPONSE)
            if account_result["account"] is None:
                raise ProbeError(ProbeFailureReason.NOT_LOGGED_IN)
            if not isinstance(account_result["account"], dict):
                raise ProbeError(ProbeFailureReason.BAD_RESPONSE)

            _write_message(
                stdin_fd,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "account/rateLimits/read",
                },
                deadline,
            )
            rate_limits_result = _read_response(reader, 3, deadline)
            read_at = clock()
    finally:
        _cleanup_process(proc)

    try:
        return parse_rpc_reading(account_result, rate_limits_result, read_at=read_at)
    except QuotaValidationError:
        raise ProbeError(ProbeFailureReason.BAD_RESPONSE) from None


def _format_window_percent(window: Optional[QuotaWindow]) -> str:
    if window is None:
        return "null"
    return f"{window.used_percent:g}%"


def _format_usage_allowed(value: Optional[bool]) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return "null"


def format_success_line(reading: QuotaReading) -> str:
    return (
        f"five_hour={_format_window_percent(reading.five_hour)} "
        f"weekly={_format_window_percent(reading.weekly)} "
        f"usage_allowed={_format_usage_allowed(reading.usage_allowed)}"
    )


def format_failure_line(reason: ProbeFailureReason) -> str:
    return f"codex-quota-probe failed: {reason.value}"


def run_probe(
    codex_bin: str,
    out_path: Union[str, Path],
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> QuotaReading:
    reading = query_codex_quota(codex_bin, timeout=timeout, clock=clock)
    try:
        save_quota(out_path, reading)
    except (OSError, QuotaValidationError):
        raise ProbeError(ProbeFailureReason.WRITE_FAILED) from None
    return reading


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="通过 codex app-server (stdio) 读取一次额度并原子写入 JSON 文件"
    )
    parser.add_argument(
        "--codex",
        default=DEFAULT_CODEX_BIN,
        help="codex 可执行文件路径（默认 codex）",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="输出文件路径（例如 codex_quota.json）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="整次探测总时限（秒，默认 20）",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return code

    try:
        reading = run_probe(args.codex, args.out, timeout=args.timeout)
    except ProbeError as exc:
        print(format_failure_line(exc.reason), file=sys.stderr)
        return 1
    except Exception:
        print(format_failure_line(ProbeFailureReason.BAD_RESPONSE), file=sys.stderr)
        return 1

    print(format_success_line(reading))
    return 0


if __name__ == "__main__":
    sys.exit(main())
