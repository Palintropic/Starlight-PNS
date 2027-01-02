# pns/runtime/usage_pace.py — 今天说几次、白天说几次（COG-2 B、C）
#
# 操作员 Start 时填的 N 是每个世界日的天花板，写在存档里。这里在天花板**下面**再
# 定一个数：按套餐周额度还剩多少、离重置还有几天，算出今天的次数；其中一部分只
# 留给深夜。只会比 N 少，不会比 N 多。
#
#   今天的次数 = 已用 + （周额度还能用的 ÷ 离重置的天数 × 今天剩下的比例）÷ 每次花多少
#
# 每次花多少按这个周窗的实际数字算（读数 ÷ 账本里的生成次数）；读数是整数，太小时
# 误差大，先用一个偏高的起始值。别的程序也在用这个号的话，算出来的单价会偏高、次数
# 偏少，方向是安全的。
#
# 白天的份分段放出（RELEASE_EVERY），免得一早就说完、之后整天没声。一段用完时还有人
# 等着接话，可以从后面的段预支几次（REPLY_LOAN）；放出的数是累计的，预支多少，后面
# 自然少多少。
#
# 几条约束：
#
#   * 同一个世界日里次数不变，除非一直没读数、刚读到，或周额度窗换了一个。公式里带
#     "今天剩下的比例"，所以一天中间重算也不会多给一整天的份。
#   * 没有可信读数时退回固定次数，不推算。
#   * 不改存档格式：停下来时借用时间线上的 fault，跟撞限暂停一样。
import json
import os
import tempfile
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from pns.runtime.codex_quota import QuotaReading

PACE_FILE = "siwc_pace.json"
PACE_SCHEMA = 1
MAX_PACE_BYTES = 64 * 1024

SOURCE_QUOTA = "quota"
SOURCE_FALLBACK = "fallback"

# 周额度用到这里为止，剩下的是余量。
WEEKLY_TARGET_PERCENT = 90.0
WEEK = timedelta(days=7)
DAY = timedelta(days=1)
# 没有可信读数时一天几次。
FALLBACK_PER_DAY = 200
# 一次生成（连同它的判分）约占周额度几个百分点。2026-12-30 实测 50 次对应读数 2%。
DEFAULT_PERCENT_PER_CALL = 0.04
# 读数和次数都够大才拿来算单价。
CALIBRATE_MIN_PERCENT = 5.0
CALIBRATE_MIN_CALLS = 50
# 周窗的重置时刻挪动超过这么多，算换了一个窗。
WINDOW_MOVED = timedelta(hours=1)

# 世界时间 23:00 到次日边界（05:00）是深夜；在那之前最多用掉今天的这个比例。
NIGHT_FROM = time(23, 0)
DAYTIME_SHARE = 0.5
# 白天的份每隔这么久放出一段，没用完的留着往后用。分段而不是匀速滴，是为了一段对话
# 能接着说完；段太长又会一早说完、之后整天没声。
RELEASE_EVERY = timedelta(hours=2)
# 一段用完之后，回话最多再用几次。上限越大，聊完之后安静得越久。
REPLY_LOAN = 4


@dataclass(frozen=True)
class DayPace:
    """一个世界一天的安排。`day_start` 是世界时间，`weekly_resets_at` 是现实时间。"""

    day_start: str
    target: int
    source: str
    weekly_resets_at: Optional[str] = None

    def __post_init__(self) -> None:
        if type(self.target) is not int or self.target < 0:
            raise ValueError("target")
        if self.source not in (SOURCE_QUOTA, SOURCE_FALLBACK):
            raise ValueError("source")
        datetime.fromisoformat(self.day_start)
        if self.source == SOURCE_QUOTA:
            if datetime.fromisoformat(self.weekly_resets_at).tzinfo is None:
                raise ValueError("weekly_resets_at")
        elif self.weekly_resets_at is not None:
            raise ValueError("weekly_resets_at")


def daytime_share(target: int) -> int:
    """深夜之前最多用几次。"""
    return int(target * DAYTIME_SHARE)


def _evening(day_end: datetime) -> datetime:
    return datetime.combine(day_end.date() - DAY, NIGHT_FROM)


def is_night(clock: datetime, day_end: datetime) -> bool:
    """`day_end` 是这个世界日结束的边界；它前一晚的 NIGHT_FROM 起算深夜。"""
    return clock >= _evening(day_end)


def daytime_released(daytime: int, clock: datetime, day_end: datetime) -> int:
    """深夜之前，到此刻为止一共放出几次（含已用的）。一天开头就有第一段。"""
    start = day_end - DAY
    segments = -((start - _evening(day_end)) // RELEASE_EVERY)
    opened = max(1, min(segments, (clock - start) // RELEASE_EVERY + 1))
    return -(-daytime * opened // segments)


def reply_limit(daytime: int, released: int) -> int:
    """深夜之前，回话此刻最多用到第几次：放出的加预支的，不超过白天的份。"""
    return max(released, min(daytime, released + REPLY_LOAN))


def next_release(daytime: int, used: int, clock: datetime, day_end: datetime) -> datetime:
    """白天已用 `used` 次，下一次有得用是什么时候（世界时间）；没有了就是深夜开始。"""
    start, evening = day_end - DAY, _evening(day_end)
    at = start + ((clock - start) // RELEASE_EVERY + 1) * RELEASE_EVERY
    while at < evening:
        if daytime_released(daytime, at, day_end) > used:
            return at
        at += RELEASE_EVERY
    return evening


def percent_per_call(weekly_percent: float, calls: int) -> float:
    if weekly_percent < CALIBRATE_MIN_PERCENT or calls < CALIBRATE_MIN_CALLS:
        return DEFAULT_PERCENT_PER_CALL
    return weekly_percent / calls


def day_target(
    *, weekly_percent: float, resets_in: timedelta, day_left: timedelta, used: int, calls: int
) -> int:
    """今天一共说几次（含已用的）。"""
    share = max(0.0, min(1.0, day_left / DAY))
    if share == 0.0:
        return used
    # 今天之内就重置的话，剩下的都可以在今天用。
    days = max(resets_in / DAY, share)
    spare = max(0.0, WEEKLY_TARGET_PERCENT - weekly_percent)
    return used + int(spare / days * share / percent_per_call(weekly_percent, calls))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UsagePacer:
    """一个进程一份，按世界分开记今天的安排。"""

    def __init__(
        self,
        state_path: Path,
        *,
        calls_since: Callable[[datetime], int],
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._path = Path(state_path)
        self._calls_since = calls_since
        self._clock = clock
        self._lock = threading.RLock()
        self._days: Dict[str, DayPace] = self._load()

    def plan(
        self,
        world_id: str,
        *,
        day_start: datetime,
        day_end: datetime,
        clock: datetime,
        used: int,
        reading: Optional[QuotaReading],
    ) -> DayPace:
        """今天的安排；需要时重算。`reading` 只能是可信的读数，否则给 None。"""
        with self._lock:
            weekly = reading.weekly if reading is not None else None
            # 窗口已经过了重置时刻，读数却还是旧窗口的：等新读数，别拿旧的百分比算今天。
            if weekly is not None and (
                weekly.resets_at is None or weekly.resets_at <= self._clock()
            ):
                weekly = None
            current = self._days.get(world_id)
            if current is not None and current.day_start != day_start.isoformat():
                current = None
            if current is not None and not self._outdated(current, weekly):
                return current
            if weekly is None:
                pace = DayPace(day_start.isoformat(), FALLBACK_PER_DAY, SOURCE_FALLBACK)
            else:
                target = day_target(
                    weekly_percent=weekly.used_percent,
                    resets_in=weekly.resets_at - self._clock(),
                    day_left=day_end - clock,
                    used=used,
                    calls=self._calls_since(weekly.resets_at - WEEK),
                )
                pace = DayPace(
                    day_start.isoformat(), target, SOURCE_QUOTA, weekly.resets_at.isoformat()
                )
            self._days[world_id] = pace
            self._save()
            return pace

    @staticmethod
    def _outdated(current: DayPace, weekly) -> bool:
        if weekly is None:
            return False
        if current.source == SOURCE_FALLBACK:
            return True
        moved = weekly.resets_at - datetime.fromisoformat(current.weekly_resets_at)
        return abs(moved) > WINDOW_MOVED

    def _load(self) -> Dict[str, DayPace]:
        """读不出来就当没有：今天会按剩下的时间重算一次。"""
        try:
            with open(self._path, "rb") as handle:
                raw = handle.read(MAX_PACE_BYTES + 1)
            if len(raw) > MAX_PACE_BYTES:
                return {}
            payload: Any = json.loads(raw.decode("utf-8"))
            if payload["schema"] != PACE_SCHEMA:
                return {}
            return {str(key): DayPace(**value) for key, value in payload["worlds"].items()}
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return {}

    def _save(self) -> None:
        """写不进去不抛：这个进程里照样生效，重启后按剩下的时间重算。"""
        payload = {
            "schema": PACE_SCHEMA,
            "worlds": {key: asdict(value) for key, value in self._days.items()},
        }
        tmp = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                dir=str(self._path.parent), prefix=f".{self._path.name}.", suffix=".tmp"
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self._path)
        except OSError:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


__all__ = [
    "DEFAULT_PERCENT_PER_CALL",
    "FALLBACK_PER_DAY",
    "PACE_FILE",
    "SOURCE_FALLBACK",
    "SOURCE_QUOTA",
    "DayPace",
    "UsagePacer",
    "day_target",
    "daytime_released",
    "daytime_share",
    "is_night",
    "next_release",
    "reply_limit",
]
