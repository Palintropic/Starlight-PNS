# pns/runtime/usage_pace.py — 今天说几次、白天说几次（COG-2 B、C）
#
# 操作员 Start 时填的 N 是每个世界日的天花板，写在存档里。这里在天花板**下面**再
# 定一个数：按套餐周额度还剩多少、离重置还有几天，算出今天的次数；其中一部分只
# 留给深夜。只会比 N 少，不会比 N 多。
#
#   今天的次数 = 已用 + （周额度还能用的 ÷ 离重置的天数 × 今天剩下的比例）÷ 每次花多少
#
# 每次花多少按实际数字算。同一个号别的程序也在用，"整周的读数 ÷ 账本里的生成次数"会
# 把别人花的也算进来：读数里已经少了那一份，单价再高一次，等于扣两遍。所以沿路记下
# 读数和次数，任取两次之间来看：涨的点数是这里花的加上别处花的，于是每一段都给出单价
# 的一个上界，取最低的那个，也就是别处最安静的那一段。读数是整数，涨 d 个点实际不到
# d+1，按 d+1 算。还没记够时用整周的数字，再不够就用起始值。
#
# 一次生成不都一样贵：选择不说的那次没有判分。所以沿路数的是请求（生成和判分都算），
# 算出每个请求的价，再乘上这一周平均每次生成带几个请求；不然安静的白天会把单价拉低，
# 到了话多的深夜就不够。读数可能晚几分钟才跟上，再留 OWN_MARGIN 的余地。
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
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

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
# 每多这么多个请求记一笔读数；只用最近这么久的，说话的提示词变长、换了模型时跟得上。
SAMPLE_EVERY_REQUESTS = 10
# 两笔之间至少隔这么多个请求才拿来算：每次长短不一，要平均得开。
OWN_MIN_REQUESTS = 50
OWN_MARGIN = 1.15
# 一次生成最多带一次判分；这一周还没说过话时按最贵的算。
MAX_REQUESTS_PER_CALL = 2.0
SAMPLES_KEPT = timedelta(days=3)
MAX_SAMPLES = 300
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


@dataclass(frozen=True)
class PriceSample:
    """某次读数那一刻：周额度用到百分之几，从这个窗的第一笔起发了几个请求。"""

    at: str
    account: str
    weekly_resets_at: str
    percent: float
    requests: int

    def __post_init__(self) -> None:
        for moment in (self.at, self.weekly_resets_at):
            if datetime.fromisoformat(moment).tzinfo is None:
                raise ValueError("sample time")
        if type(self.percent) not in (int, float) or not 0 <= self.percent < float("inf"):
            raise ValueError("percent")
        if type(self.requests) is not int or self.requests < 0:
            raise ValueError("requests")

    def same_window(self, other: "PriceSample") -> bool:
        moved = datetime.fromisoformat(self.weekly_resets_at) - datetime.fromisoformat(
            other.weekly_resets_at
        )
        return self.account == other.account and abs(moved) <= WINDOW_MOVED


def own_price(samples: Sequence[PriceSample]) -> Optional[float]:
    """这里自己一个请求最多占几个百分点；记得还不够时是 None。"""
    bounds = [
        (later.percent - earlier.percent + 1) / (later.requests - earlier.requests)
        for index, earlier in enumerate(samples)
        for later in samples[index + 1 :]
        if later.requests - earlier.requests >= OWN_MIN_REQUESTS
        and earlier.same_window(later)
    ]
    return min(bounds, default=None)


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


def percent_per_call(weekly_percent: float, calls: int, own: Optional[float] = None) -> float:
    """每次花多少。量得出自己的价（`own`）就只用它：整周的平均会混进别处花的，刚换过
    账号时还会混进旧账号的次数。"""
    if own is not None:
        return own
    if weekly_percent < CALIBRATE_MIN_PERCENT or calls < CALIBRATE_MIN_CALLS:
        return DEFAULT_PERCENT_PER_CALL
    return weekly_percent / calls


def day_target(
    *,
    weekly_percent: float,
    resets_in: timedelta,
    day_left: timedelta,
    used: int,
    calls: int,
    own: Optional[float] = None,
) -> int:
    """今天一共说几次（含已用的）。"""
    share = max(0.0, min(1.0, day_left / DAY))
    if share == 0.0:
        return used
    # 今天之内就重置的话，剩下的都可以在今天用。
    days = max(resets_in / DAY, share)
    spare = max(0.0, WEEKLY_TARGET_PERCENT - weekly_percent)
    return used + int(spare / days * share / percent_per_call(weekly_percent, calls, own))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UsagePacer:
    """一个进程一份，按世界分开记今天的安排。"""

    def __init__(
        self,
        state_path: Path,
        *,
        calls_since: Callable[[datetime], int],
        requests_since: Callable[[datetime], int],
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._path = Path(state_path)
        self._calls_since = calls_since
        self._requests_since = requests_since
        self._clock = clock
        self._lock = threading.RLock()
        self._days: Dict[str, DayPace] = {}
        self._samples: List[PriceSample] = []
        self._sampled_at: Optional[datetime] = None
        self._load()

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
            if weekly is not None:
                self._sample(reading)
            current = self._days.get(world_id)
            if current is not None and current.day_start != day_start.isoformat():
                current = None
            if current is not None and not self._outdated(current, weekly):
                if (
                    weekly is not None
                    and weekly.used_percent >= WEEKLY_TARGET_PERCENT
                    and current.target > used
                ):
                    # 单价估低了，或者别处花得多：余量不动，今天到此为止。
                    current = replace(current, target=used)
                    self._days[world_id] = current
                    self._save()
                return current
            if weekly is None:
                pace = DayPace(day_start.isoformat(), FALLBACK_PER_DAY, SOURCE_FALLBACK)
            else:
                calls = self._calls_since(weekly.resets_at - WEEK)
                target = day_target(
                    weekly_percent=weekly.used_percent,
                    resets_in=weekly.resets_at - self._clock(),
                    day_left=day_end - clock,
                    used=used,
                    calls=calls,
                    own=self._own_price_per_call(weekly.resets_at - WEEK, calls),
                )
                pace = DayPace(
                    day_start.isoformat(), target, SOURCE_QUOTA, weekly.resets_at.isoformat()
                )
            self._days[world_id] = pace
            self._save()
            return pace

    def _own_price_per_call(self, since: datetime, calls: int) -> Optional[float]:
        oldest = self._clock() - SAMPLES_KEPT
        per_request = own_price(
            [kept for kept in self._samples if datetime.fromisoformat(kept.at) >= oldest]
        )
        if per_request is None:
            return None
        ratio = MAX_REQUESTS_PER_CALL
        if calls >= CALIBRATE_MIN_CALLS:
            ratio = max(1.0, self._requests_since(since) / calls)
        return per_request * ratio * OWN_MARGIN

    def _sample(self, reading: QuotaReading) -> None:
        """同一份读数只看一次；请求数到读数那一刻为止，之后的还没算进读数里。"""
        if reading.read_at == self._sampled_at:
            return
        self._sampled_at = reading.read_at
        sample = PriceSample(
            at=reading.read_at.isoformat(),
            account=reading.account_fingerprint,
            weekly_resets_at=reading.weekly.resets_at.isoformat(),
            percent=reading.weekly.used_percent,
            requests=0,
        )
        last = self._samples[-1] if self._samples else None
        if last is not None and reading.read_at < datetime.fromisoformat(last.at):
            # 时钟往回拨过，前后对不上了：从头记。
            self._samples, last = [], None
        if last is not None and last.same_window(sample):
            if sample.percent < last.percent:
                # 同一个窗里读数变小：额度调过，跨着这一下量出来的价是假的。
                self._samples = [
                    kept for kept in self._samples if not kept.same_window(sample)
                ]
            else:
                since = datetime.fromisoformat(last.at)
                sent = self._requests_since(since) - self._requests_since(reading.read_at)
                if sent < SAMPLE_EVERY_REQUESTS:
                    return
                sample = replace(sample, requests=last.requests + sent)
        oldest = reading.read_at - SAMPLES_KEPT
        self._samples = [
            kept
            for kept in self._samples
            if kept.account == sample.account and datetime.fromisoformat(kept.at) >= oldest
        ][1 - MAX_SAMPLES :] + [sample]
        self._save()

    @staticmethod
    def _outdated(current: DayPace, weekly) -> bool:
        if weekly is None:
            return False
        if current.source == SOURCE_FALLBACK:
            return True
        moved = weekly.resets_at - datetime.fromisoformat(current.weekly_resets_at)
        return abs(moved) > WINDOW_MOVED

    def _load(self) -> None:
        """读不出来就当没有：今天会按剩下的时间重算一次，单价从头记。"""
        try:
            with open(self._path, "rb") as handle:
                raw = handle.read(MAX_PACE_BYTES + 1)
            if len(raw) > MAX_PACE_BYTES:
                return
            payload: Any = json.loads(raw.decode("utf-8"))
            if payload["schema"] != PACE_SCHEMA:
                return
            days = {str(key): DayPace(**value) for key, value in payload["worlds"].items()}
            # 旧版本写的文件没有这一项，旧版本也不看它。
            samples = [PriceSample(**value) for value in payload.get("samples", ())]
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return
        self._days, self._samples = days, samples

    def _save(self) -> None:
        """写不进去不抛：这个进程里照样生效，重启后按剩下的时间重算。"""
        payload = {
            "schema": PACE_SCHEMA,
            "worlds": {key: asdict(value) for key, value in self._days.items()},
            "samples": [asdict(value) for value in self._samples],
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
    "PriceSample",
    "UsagePacer",
    "day_target",
    "daytime_released",
    "daytime_share",
    "is_night",
    "next_release",
    "own_price",
    "reply_limit",
]
