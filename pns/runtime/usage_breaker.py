# pns/runtime/usage_breaker.py — ChatGPT 套餐线路的闸门（COG-2）
#
# 套餐撞到用量上限之后，继续发请求只会继续失败。这个闸门回答一个问题：**现在还
# 能不能向套餐线路发请求**。它不认识世界、不认识时间线；协调器问它，再把答案
# 写成认知时间线上的一段 fault。
#
# 三个状态：
#
#   open     照常放行。
#   paused   一个请求都不发。
#   probing  等够了，放行**一条**真实的到期去试。试成了回 open，没成回 paused，
#            下次等得更久。不为试探单独造请求。
#
# 几条约束：
#
#   * 判断"撞限"只看账本那边的封闭枚举，不读错误消息。
#   * 暂停写进一个小文件，重启不能绕过它。文件坏了按没有暂停处理并如实标出来：
#     一个坏掉的运维文件不该让世界开不了口。
#   * 额度读数（codex_quota）默认只展示、不控制。操作者改成 enforce 之后才据此停，
#     每天的次数（usage_pace）也只在那时生效。
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional

from pns.runtime.codex_quota import QuotaReading, QuotaState, load_quota, quota_state
from pns.runtime.usage_pace import UsagePacer

STATE_FILE = "siwc_pause.json"
STATE_SCHEMA = 1
MAX_STATE_BYTES = 4096

STATE_OPEN = "open"
STATE_PAUSED = "paused"
STATE_PROBING = "probing"

REASON_USAGE_LIMITED = "usage_limited"
REASON_NOT_ELIGIBLE = "not_eligible"
REASON_FAILURES = "failures"
REASON_QUOTA_BLOCKED = "quota_blocked"
REASON_QUOTA_HIGH = "quota_high"
REASONS = (
    REASON_USAGE_LIMITED,
    REASON_NOT_ELIGIBLE,
    REASON_FAILURES,
    REASON_QUOTA_BLOCKED,
    REASON_QUOTA_HIGH,
)
_QUOTA_REASONS = frozenset({REASON_QUOTA_BLOCKED, REASON_QUOTA_HIGH})

# 第 n 次连续没试成之后等多久；用完之后一直用最后一个。
PROBE_DELAYS = (timedelta(minutes=30), timedelta(minutes=60), timedelta(minutes=120))
FAILURE_THRESHOLD = 3
FIVE_HOUR_PAUSE_PERCENT = 85.0
QUOTA_POLL_INTERVAL = timedelta(seconds=30)

CONTROL_OBSERVE = "observe"
CONTROL_ENFORCE = "enforce"
CONTROLS = (CONTROL_OBSERVE, CONTROL_ENFORCE)


class UsagePaused(RuntimeError):
    """闸门关着，这个请求没有发出去。"""


@dataclass(frozen=True)
class _Pause:
    reason: str
    since: datetime
    next_probe_at: Optional[datetime]
    step: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": STATE_SCHEMA,
            "reason": self.reason,
            "since": self.since.isoformat(),
            "next_probe_at": self.next_probe_at.isoformat() if self.next_probe_at else None,
            "step": self.step,
        }


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_time(raw: Any) -> datetime:
    if not isinstance(raw, str):
        raise ValueError("time")
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        raise ValueError("time")
    return value.astimezone(timezone.utc)


def _pause_from_dict(raw: Any) -> _Pause:
    if not isinstance(raw, dict) or set(raw) != {
        "schema", "reason", "since", "next_probe_at", "step",
    }:
        raise ValueError("shape")
    if type(raw["schema"]) is not int or raw["schema"] != STATE_SCHEMA:
        raise ValueError("schema")
    if raw["reason"] not in REASONS:
        raise ValueError("reason")
    if type(raw["step"]) is not int or raw["step"] < 0:
        raise ValueError("step")
    probe = raw["next_probe_at"]
    return _Pause(
        reason=raw["reason"],
        since=_parse_time(raw["since"]),
        next_probe_at=_parse_time(probe) if probe is not None else None,
        step=raw["step"],
    )


class UsageBreaker:
    """一个进程里套餐线路的闸门。同一个套餐只有一份额度，所以各世界共用一个。"""

    def __init__(
        self,
        state_path: Path,
        *,
        clock: Callable[[], datetime] = _utcnow,
        quota_path: Optional[Path] = None,
        fingerprint: Optional[Callable[[], Optional[str]]] = None,
        control: str = CONTROL_OBSERVE,
        pacer: Optional[UsagePacer] = None,
    ) -> None:
        if control not in CONTROLS:
            raise ValueError("额度读数的控制方式只能是 observe 或 enforce")
        self._path = Path(state_path)
        self._clock = clock
        self._quota_path = Path(quota_path) if quota_path is not None else None
        self._fingerprint = fingerprint
        self._control = control
        self._pacer = pacer
        self._lock = threading.RLock()
        self._pause: Optional[_Pause] = None
        self._probing = False
        # 试探期间唯一放行的那个线程，以及它这一趟有没有真的说成话。
        self._holder: Optional[int] = None
        self._probe_ok = False
        self._failures = 0
        self._state_error = False
        self._quota: Optional[QuotaReading] = None
        self._quota_state = QuotaState.UNKNOWN
        self._quota_polled_at: Optional[datetime] = None
        self._load()

    # ── 读 ──────────────────────────────────────────────────────────────
    @property
    def state(self) -> str:
        with self._lock:
            return self._state_locked()

    @property
    def paused(self) -> bool:
        return self.state == STATE_PAUSED

    def _state_locked(self) -> str:
        if self._pause is None:
            return STATE_OPEN
        return STATE_PROBING if self._probing else STATE_PAUSED

    @property
    def pacer(self) -> Optional[UsagePacer]:
        """每天次数的安排。只展示（observe）时没有。"""
        return self._pacer if self._control == CONTROL_ENFORCE else None

    @property
    def trusted_reading(self) -> Optional[QuotaReading]:
        """最近一次可信的读数：新鲜、账号对得上。"""
        with self._lock:
            return self._quota if self._quota_state is not QuotaState.UNKNOWN else None

    def status(self) -> Dict[str, Any]:
        with self._lock:
            pause = self._pause
            reading = self._quota
            return {
                "state": self._state_locked(),
                "reason": pause.reason if pause else None,
                "since": pause.since.isoformat() if pause else None,
                "next_probe_at": (
                    pause.next_probe_at.isoformat()
                    if pause and pause.next_probe_at and not self._probing
                    else None
                ),
                "state_error": self._state_error,
                "quota": (
                    {
                        "state": self._quota_state.value,
                        "control": self._control,
                        "read_at": reading.read_at.isoformat() if reading else None,
                        "five_hour_percent": (
                            reading.five_hour.used_percent
                            if reading and reading.five_hour
                            else None
                        ),
                        "weekly_percent": (
                            reading.weekly.used_percent if reading and reading.weekly else None
                        ),
                    }
                    if self._quota_path is not None
                    else None
                ),
            }

    # ── 时钟 worker 每一轮问一次 ────────────────────────────────────────
    def poll(self, *, may_probe: bool) -> bool:
        """看一眼读数、看一眼到没到试探的时候。返回此刻是不是暂停。

        `may_probe` 由世界给：操作员没开、已经停、或时钟自己正故障时，不进入试探。
        """
        with self._lock:
            now = self._clock()
            self._poll_quota(now)
            pause = self._pause
            if pause is None or self._probing:
                return self._state_locked() == STATE_PAUSED
            if self._enforcing() and self._quota_holds():
                return True
            if may_probe and pause.next_probe_at is not None and now >= pause.next_probe_at:
                self._probing = True
                self._holder = None
                self._probe_ok = False
            return not self._probing

    def operator_start(self) -> None:
        """操作员按了 Start。

        只对"这个号没资格"有用：那一种不会自己试探，Start 就是"已经处理好了，再试
        一次"。撞限的等待时间不因 Start 缩短，否则重启加 Start 就能绕过它。
        """
        with self._lock:
            if self._pause is not None and self._pause.reason == REASON_NOT_ELIGIBLE:
                now = self._clock()
                self._pause = _Pause(
                    REASON_NOT_ELIGIBLE, self._pause.since, now, self._pause.step
                )
                self._save()

    # ── 一条到期 ────────────────────────────────────────────────────────
    @contextmanager
    def activation(self) -> Iterator[bool]:
        """处理一条到期的全程。交回 False：别的线程正在试探，这一条先等着。"""
        me = threading.get_ident()
        with self._lock:
            if self._state_locked() == STATE_PROBING:
                if self._holder is not None and self._holder != me:
                    granted, mine = False, False
                else:
                    granted, mine = True, self._holder is None
                    if mine:
                        self._holder = me
                        self._probe_ok = False
            else:
                granted, mine = True, False
        try:
            yield granted
        finally:
            if mine:
                with self._lock:
                    if self._holder == me:
                        self._holder = None
                        if self._probing and self._probe_ok:
                            self._reopen()

    def admit(self) -> None:
        """就要发出一个请求。不放行就抛 UsagePaused。"""
        with self._lock:
            state = self._state_locked()
            if state == STATE_OPEN:
                return
            if state == STATE_PROBING and self._holder == threading.get_ident():
                return
        raise UsagePaused("ChatGPT 套餐线路已暂停，这个请求没有发出")

    def observe(self, *, succeeded: bool, limited: bool, not_eligible: bool) -> None:
        """一次生成或判分结束了。参数全部来自账本的封闭枚举。"""
        with self._lock:
            state = self._state_locked()
            if state == STATE_PAUSED:
                # 暂停之前就在路上的那一条回来了：不能重新打开，也不该再加一档。
                return
            if state == STATE_PROBING and self._holder != threading.get_ident():
                return
            if limited:
                self._trip(REASON_USAGE_LIMITED)
            elif not_eligible:
                self._trip(REASON_NOT_ELIGIBLE)
            elif succeeded:
                self._failures = 0
                self._probe_ok = True
            elif state == STATE_PROBING:
                self._trip(REASON_FAILURES)
            else:
                self._failures += 1
                if self._failures >= FAILURE_THRESHOLD:
                    self._trip(REASON_FAILURES)

    # ── 内部（调用方持锁）────────────────────────────────────────────────
    def _trip(self, reason: str) -> None:
        now = self._clock()
        previous = self._pause
        step = previous.step + 1 if previous is not None else 0
        probe: Optional[datetime] = now + PROBE_DELAYS[min(step, len(PROBE_DELAYS) - 1)]
        if reason == REASON_NOT_ELIGIBLE or reason in _QUOTA_REASONS:
            probe = None
        self._pause = _Pause(reason, previous.since if previous else now, probe, step)
        self._probing = False
        self._probe_ok = False
        self._failures = 0
        self._save()

    def _reopen(self) -> None:
        self._pause = None
        self._probing = False
        self._probe_ok = False
        self._holder = None
        self._failures = 0
        self._save()

    def _enforcing(self) -> bool:
        return self._control == CONTROL_ENFORCE and self._quota_path is not None

    def _poll_quota(self, now: datetime) -> None:
        if self._quota_path is None:
            return
        last = self._quota_polled_at
        if last is None or not timedelta(0) <= now - last < QUOTA_POLL_INTERVAL:
            self._quota_polled_at = now
            self._quota = load_quota(self._quota_path)
            try:
                expected = self._fingerprint() if self._fingerprint is not None else None
            except Exception:  # 账号读不出来就是对不上，不影响世界
                expected = None
            self._quota_state = quota_state(
                self._quota, now=now, expected_fingerprint=expected
            )
        if self._enforcing():
            self._apply_quota(now)

    def _quota_holds(self) -> bool:
        """读数可信，而且它说该停。"""
        if self._quota_state is QuotaState.UNKNOWN:
            return False
        window = self._quota.five_hour if self._quota is not None else None
        return self._quota_state is QuotaState.BLOCKED or (
            window is not None and window.used_percent >= FIVE_HOUR_PAUSE_PERCENT
        )

    def _apply_quota(self, now: datetime) -> None:
        pause = self._pause
        if self._quota_state is QuotaState.UNKNOWN:
            # 按读数停下之后读数没了：改用计时试探，不能因为表坏了就一直停着。
            if (
                pause is not None
                and pause.reason in _QUOTA_REASONS
                and pause.next_probe_at is None
            ):
                self._pause = _Pause(
                    pause.reason, pause.since, now + PROBE_DELAYS[0], pause.step
                )
                self._save()
            return
        if self._quota_holds():
            if pause is None:
                self._trip(
                    REASON_QUOTA_BLOCKED
                    if self._quota_state is QuotaState.BLOCKED
                    else REASON_QUOTA_HIGH
                )
        elif pause is not None and pause.reason in _QUOTA_REASONS and self._holder is None:
            self._reopen()

    def _load(self) -> None:
        try:
            with open(self._path, "rb") as handle:
                raw = handle.read(MAX_STATE_BYTES + 1)
        except FileNotFoundError:
            return
        except OSError:
            self._state_error = True
            return
        try:
            if len(raw) > MAX_STATE_BYTES:
                raise ValueError("size")
            self._pause = _pause_from_dict(json.loads(raw.decode("utf-8")))
        except (ValueError, RecursionError):
            self._state_error = True

    def _save(self) -> None:
        """写不进去只标记，不抛：进程内的暂停照样生效，只是重启后记不住。"""
        try:
            if self._pause is None:
                self._path.unlink(missing_ok=True)
                self._state_error = False
                return
            payload = json.dumps(self._pause.to_dict(), sort_keys=True) + "\n"
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                dir=str(self._path.parent), prefix=f".{self._path.name}.", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, self._path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            self._state_error = False
        except OSError:
            self._state_error = True


__all__ = [
    "CONTROL_ENFORCE",
    "CONTROL_OBSERVE",
    "CONTROLS",
    "FAILURE_THRESHOLD",
    "FIVE_HOUR_PAUSE_PERCENT",
    "PROBE_DELAYS",
    "REASONS",
    "STATE_FILE",
    "STATE_OPEN",
    "STATE_PAUSED",
    "STATE_PROBING",
    "UsageBreaker",
    "UsagePaused",
]
