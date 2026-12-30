#!/usr/bin/env python3
# scripts/codex_quota_loop.py — 定时调用 codex_quota_probe 并将读数写入共享卷
#
# 只做三件事：启动时把镜像里固定的 config.toml 覆盖进 CODEX_HOME、按间隔循环调
# run_probe、以及在 --healthcheck 模式下检查读数文件是否新鲜。不包含登录或登出。
# 收到 SIGTERM / SIGINT 时用自定义 BaseException 立即打断等待或进行中的探测，
# 让 probe 自己的 finally 把 codex 子进程收干净，在 2 秒内退出。
from __future__ import annotations

import argparse
import os
import random
import re
import signal
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, TextIO, Union

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
for _path in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from codex_quota_probe import (  # noqa: E402
    DEFAULT_CODEX_BIN,
    DEFAULT_TIMEOUT_SECONDS,
    ProbeError,
    ProbeFailureReason,
    format_failure_line,
    format_success_line,
    run_probe,
)
from pns.runtime.codex_quota import (  # noqa: E402
    MAX_FUTURE_SKEW,
    QuotaReading,
    load_quota,
)

DEFAULT_INTERVAL_SECONDS = 300
MIN_INTERVAL_SECONDS = 60
# 比健康检查的 20 分钟短，留出错开和一次失败的余量。
MAX_INTERVAL_SECONDS = 900
MAX_JITTER_SECONDS = 30.0
MAX_BACKOFF_SECONDS = 1800
HEALTHCHECK_MAX_AGE = timedelta(minutes=20)
DEFAULT_OUT_PATH = "/app/quota/codex_quota.json"

INTERVAL_ENV_NAME = "PNS_CODEX_QUOTA_INTERVAL_SECONDS"
OUT_ENV_NAME = "PNS_CODEX_QUOTA_FILE"
CODEX_HOME_ENV_NAME = "CODEX_HOME"
CONFIG_TEMPLATE_ENV_NAME = "PNS_CODEX_CONFIG_TEMPLATE"

INVALID_INTERVAL_MESSAGE = (
    "codex-quota-loop config error: PNS_CODEX_QUOTA_INTERVAL_SECONDS must be an integer between 60 and 900"
)
CONFIG_SYNC_ERROR_MESSAGE = (
    "codex-quota-loop config error: failed to sync config.toml into CODEX_HOME"
)
INVALID_ARGS_MESSAGE = "codex-quota-loop config error: invalid arguments"

_INT_RE = re.compile(r"^\d+$")
_MAX_BACKOFF_EXPONENT = 20


class LoopConfigError(ValueError):
    """配置错误，只携带固定文案，不回显原始环境变量值。"""


class _ShutdownRequested(BaseException):
    """由 SIGTERM / SIGINT 抛出，用于立即中断睡眠或正在进行的探测。"""


def parse_interval_seconds(
    env: Optional[Mapping[str, str]] = None,
    *,
    override: Optional[str] = None,
) -> int:
    """解析并校验轮询基准间隔（60–900 秒）；不合法时抛固定文案错误。"""
    source = os.environ if env is None else env
    raw = override if override is not None else source.get(INTERVAL_ENV_NAME)
    if raw is None:
        return DEFAULT_INTERVAL_SECONDS
    if not isinstance(raw, str):
        raise LoopConfigError(INVALID_INTERVAL_MESSAGE)
    stripped = raw.strip()
    if not _INT_RE.fullmatch(stripped):
        raise LoopConfigError(INVALID_INTERVAL_MESSAGE)
    value = int(stripped)
    if value < MIN_INTERVAL_SECONDS or value > MAX_INTERVAL_SECONDS:
        raise LoopConfigError(INVALID_INTERVAL_MESSAGE)
    return value


def compute_sleep_seconds(
    base_interval: int,
    consecutive_failures: int,
    *,
    jitter_fn: Callable[[float, float], float] = random.uniform,
) -> float:
    """计算下一轮等待秒数：正常为基准间隔，连续失败按 2^n 翻倍封顶 1800 秒，再加 0–30 秒错开。"""
    if consecutive_failures <= 0:
        interval = float(base_interval)
    else:
        # 基准间隔高于 1800 秒时不因失败反而变快。
        cap = max(MAX_BACKOFF_SECONDS, base_interval)
        exponent = min(consecutive_failures, _MAX_BACKOFF_EXPONENT)
        interval = float(min(base_interval * (2**exponent), cap))
    jitter = float(jitter_fn(0.0, MAX_JITTER_SECONDS))
    if jitter < 0.0:
        jitter = 0.0
    elif jitter > MAX_JITTER_SECONDS:
        jitter = MAX_JITTER_SECONDS
    return interval + jitter


def sync_config_toml(
    template_path: Union[str, Path],
    codex_home: Union[str, Path],
) -> Path:
    """将镜像里固定的 config.toml 原子覆盖进 CODEX_HOME，防止卷内残留配置生效。"""
    src = Path(template_path)
    home_dir = Path(codex_home)
    try:
        if not src.is_file():
            raise LoopConfigError(CONFIG_SYNC_ERROR_MESSAGE)
        data = src.read_bytes()
        if not data:
            raise LoopConfigError(CONFIG_SYNC_ERROR_MESSAGE)
        home_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(home_dir), prefix=".config.toml.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                if hasattr(os, "fchmod"):
                    os.fchmod(handle.fileno(), 0o600)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            dest = home_dir / "config.toml"
            os.replace(tmp_name, dest)
            return dest
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except LoopConfigError:
        raise
    except OSError:
        raise LoopConfigError(CONFIG_SYNC_ERROR_MESSAGE) from None


def check_health(
    quota_path: Union[str, Path],
    *,
    now: Optional[datetime] = None,
    max_age: timedelta = HEALTHCHECK_MAX_AGE,
) -> int:
    """0 = 健康：读数文件合法且在 20 分钟内更新过；其他一律返回 1。"""
    reading = load_quota(quota_path)
    if reading is None:
        return 1
    now_utc = (
        datetime.now(timezone.utc)
        if now is None
        else now.astimezone(timezone.utc)
    )
    if reading.read_at - now_utc > MAX_FUTURE_SKEW:
        return 1
    if now_utc - reading.read_at > max_age:
        return 1
    return 0


def _probe_once(
    probe_fn: Callable[..., QuotaReading],
    codex_bin: str,
    out_path: Union[str, Path],
    *,
    timeout: float,
    stdout: TextIO,
    stderr: TextIO,
) -> bool:
    try:
        reading = probe_fn(codex_bin, out_path, timeout=timeout)
    except ProbeError as exc:
        print(format_failure_line(exc.reason), file=stderr, flush=True)
        return False
    except Exception:
        # 未知异常一律收束到固定失败行，绝不打印异常原文或堆栈。
        print(
            format_failure_line(ProbeFailureReason.BAD_RESPONSE),
            file=stderr,
            flush=True,
        )
        return False
    print(format_success_line(reading), file=stdout, flush=True)
    return True


def run_loop(
    codex_bin: str,
    out_path: Union[str, Path],
    *,
    base_interval: int = DEFAULT_INTERVAL_SECONDS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    probe_fn: Callable[..., QuotaReading] = run_probe,
    sleep_fn: Callable[[float], Any] = time.sleep,
    jitter_fn: Callable[[float, float], float] = random.uniform,
    stop_requested: Optional[Callable[[], bool]] = None,
    stdout: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
) -> int:
    """启动立刻探测一次，随后按间隔与失败退避持续循环，直到收到停止信号。"""
    out_stream = sys.stdout if stdout is None else stdout
    err_stream = sys.stderr if stderr is None else stderr
    consecutive_failures = 0

    try:
        while True:
            if stop_requested is not None and stop_requested():
                return 0
            succeeded = _probe_once(
                probe_fn,
                codex_bin,
                out_path,
                timeout=timeout,
                stdout=out_stream,
                stderr=err_stream,
            )
            if succeeded:
                consecutive_failures = 0
            else:
                consecutive_failures += 1

            if stop_requested is not None and stop_requested():
                return 0
            delay = compute_sleep_seconds(
                base_interval,
                consecutive_failures,
                jitter_fn=jitter_fn,
            )
            sleep_fn(delay)
    except _ShutdownRequested:
        return 0


def _install_signal_handlers() -> Callable[[], bool]:
    """只在首次收到 SIGTERM / SIGINT 时抛出中断异常，避免二次信号打断子进程收尾。"""
    state = {"stopping": False}

    def _handle_signal(_signum: int, _frame: Any) -> None:
        if state["stopping"]:
            return
        state["stopping"] = True
        raise _ShutdownRequested()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    return lambda: state["stopping"]


def _build_parser(env: Mapping[str, str]) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="定时读取 Codex 额度并写入共享文件（只看表，不登录不登出）"
    )
    parser.add_argument(
        "--codex",
        default=DEFAULT_CODEX_BIN,
        help="codex 可执行文件路径（默认 codex）",
    )
    parser.add_argument(
        "--out",
        default=env.get(OUT_ENV_NAME) or DEFAULT_OUT_PATH,
        help="输出文件路径（默认读 PNS_CODEX_QUOTA_FILE 或 /app/quota/codex_quota.json）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="单次探测总时限（秒，默认 20）",
    )
    parser.add_argument(
        "--config-template",
        default=env.get(CONFIG_TEMPLATE_ENV_NAME) or None,
        help="启动时覆盖到 CODEX_HOME/config.toml 的模板路径（可选）",
    )
    parser.add_argument(
        "--healthcheck",
        action="store_true",
        help="仅检查读数文件是否存在且在 20 分钟内更新过，不启动循环",
    )
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    stdout: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
    install_signals: bool = True,
    probe_fn: Callable[..., QuotaReading] = run_probe,
    sleep_fn: Callable[[float], Any] = time.sleep,
    jitter_fn: Callable[[float, float], float] = random.uniform,
) -> int:
    active_env = os.environ if env is None else env
    out_stream = sys.stdout if stdout is None else stdout
    err_stream = sys.stderr if stderr is None else stderr

    parser = _build_parser(active_env)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return code

    if args.healthcheck:
        return check_health(args.out)

    try:
        base_interval = parse_interval_seconds(active_env)
    except LoopConfigError as exc:
        print(str(exc), file=err_stream, flush=True)
        return 2

    if args.timeout <= 0:
        print(INVALID_ARGS_MESSAGE, file=err_stream, flush=True)
        return 2

    stop_requested: Optional[Callable[[], bool]] = None
    if install_signals:
        stop_requested = _install_signal_handlers()

    try:
        if args.config_template:
            codex_home = active_env.get(CODEX_HOME_ENV_NAME)
            if not codex_home:
                print(CONFIG_SYNC_ERROR_MESSAGE, file=err_stream, flush=True)
                return 2
            sync_config_toml(args.config_template, codex_home)
    except LoopConfigError as exc:
        print(str(exc), file=err_stream, flush=True)
        return 2
    except _ShutdownRequested:
        return 0

    return run_loop(
        args.codex,
        args.out,
        base_interval=base_interval,
        timeout=args.timeout,
        probe_fn=probe_fn,
        sleep_fn=sleep_fn,
        jitter_fn=jitter_fn,
        stop_requested=stop_requested,
        stdout=out_stream,
        stderr=err_stream,
    )


if __name__ == "__main__":
    sys.exit(main())
