# pns/runtime/usage_ledger.py — 模型调用的用量账本（运维数据，不是世界数据）
#
# 这一层回答的问题只有一个：**这台服务器向模型 provider 发了多少次请求、花了
# 大概多少钱、最近是不是一直在失败。**
#
# 它属于 Constitution Article XIII 的 Operational History：不进世界存档、不进
# 快照、不进事件、观察或记忆，也不是任何权威状态。账本丢了只影响统计，世界
# 照常运行。
#
# 四条硬约束：
#
#   1. **provider 那侧的东西只有几个整数能进来。** usage 里只读列出的键，只收
#      `type(v) is int` 且非负的值；异常只经过 `classify_failure` 变成一个封闭
#      枚举。消息原文、类型名、响应体、响应里的 model 字段一概不碰——它们都
#      可能装着一把 API key（理由同 composition.build_adapters 的注释）。
#   2. **拿不到就是 null，不是 0。** usage 形状不对、模型不在价目表里、请求失败
#      了不知道扣没扣钱，`cost_yuan` 一律是 None。汇总把这些单独计数，余额估算
#      旁边写明"有几次没算进去"，而不是假装它们免费。
#   3. **记账不改变调用结果。** 写账失败只计数、打一行固定文本，绝不抛给调用方。
#   4. **一切汇总都能只凭账本文件和锚点文件重新推出来。** 连续失败、余额估算都
#      不另存状态。
import json
import math
import os
import re
import sys
import tempfile
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Collection, Dict, Iterable, List, Mapping, Optional, Tuple, Union

# MiMo 的账单按北京时间；中国不用夏令时，所以一个固定偏移就够，不依赖 tzdata。
BEIJING = timezone(timedelta(hours=8), "Asia/Shanghai")

# ── 枚举 ─────────────────────────────────────────────────────────────────

PATH_GENERATION = "generation"
PATH_JUDGE = "judge"
# COST-2：只为维持提示词缓存而发的请求。它花钱、要记账，但它不是世界在说话，
# 所以不参与"断供了没有"的判断（见 failure_streak）。
PATH_WARM = "warm"
PATHS = (PATH_GENERATION, PATH_JUDGE, PATH_WARM)
# 世界真正靠它说话的那几路。连续失败只看它们。
SERVING_PATHS = (PATH_GENERATION, PATH_JUDGE)

TRANSPORT_RESPONSE = "response"
TRANSPORT_ERROR = "error"

OPERATION_OK = "ok"
OPERATION_TRUNCATED = "truncated"
OPERATION_UNUSABLE = "unusable"
OPERATION_FAILED = "failed"
OPERATIONS = (OPERATION_OK, OPERATION_TRUNCATED, OPERATION_UNUSABLE, OPERATION_FAILED)

FAILURE_AUTH = "auth"
FAILURE_PAYMENT = "payment"
FAILURE_RATE_LIMITED = "rate_limited"
# ChatGPT 套餐的用量到了上限。跟普通 429 分开：等几秒没有用，要停下来等（COG-2）。
FAILURE_USAGE_LIMITED = "usage_limited"
FAILURE_BAD_REQUEST = "bad_request"
FAILURE_SERVER = "server"
FAILURE_NETWORK = "network"
FAILURE_UNKNOWN = "unknown"
FAILURES = (
    FAILURE_AUTH,
    FAILURE_PAYMENT,
    FAILURE_RATE_LIMITED,
    FAILURE_USAGE_LIMITED,
    FAILURE_BAD_REQUEST,
    FAILURE_SERVER,
    FAILURE_NETWORK,
    FAILURE_UNKNOWN,
)

# 请求可能已经在 provider 那边跑完并扣了钱、只是我们没收到 usage 的两类失败。
BILLING_UNCERTAIN = frozenset({FAILURE_NETWORK, FAILURE_SERVER})

# HTTP 状态码 → 分类。MiMo 余额不足是 402（官方错误码页，2026-10-08 ena 核）；
# 429 是频率超限或 Token Plan 额度耗尽。
_STATUS_FAILURES = MappingProxyType(
    {
        400: FAILURE_BAD_REQUEST,
        401: FAILURE_AUTH,
        402: FAILURE_PAYMENT,
        403: FAILURE_AUTH,
        404: FAILURE_BAD_REQUEST,
        413: FAILURE_BAD_REQUEST,
        422: FAILURE_BAD_REQUEST,
        429: FAILURE_RATE_LIMITED,
    }
)

# 错误码白名单（SIWC 官方文档 errors-and-recovery）。只拿整串来比对；不在表里的一律
# 记成 `unlisted`，原文不留——对方给的字符串里可能有任何东西。
CODE_USAGE_LIMIT = "subscription_sharing_usage_limit_exceeded"
CODE_NOT_ELIGIBLE = "subscription_sharing_user_not_eligible"
CODE_UNLISTED = "unlisted"
_CODE_FAILURES = MappingProxyType(
    {
        CODE_USAGE_LIMIT: FAILURE_USAGE_LIMITED,
        CODE_NOT_ELIGIBLE: FAILURE_AUTH,
        "subscription_sharing_usage_unavailable": FAILURE_SERVER,
        "subscription_sharing_user_unavailable": FAILURE_SERVER,
        "rate_limit_exceeded": FAILURE_RATE_LIMITED,
        "server_error": FAILURE_SERVER,
    }
)
ERROR_CODES = frozenset(_CODE_FAILURES) | {CODE_UNLISTED}

DEFAULT_FAILURE_ALERT = 6
DEFAULT_BALANCE_WARN_YUAN = 10.0

ANCHOR_MIN_YUAN = -10_000.0
ANCHOR_MAX_YUAN = 1_000_000.0
ANCHOR_FUTURE_SKEW = timedelta(minutes=5)

ANCHOR_FILE = "balance_anchor.json"
STREAK_ACK_FILE = "failure_streak_ack.json"

_STREAK_ACK_LOCK = threading.Lock()

# 没有 account 字段的行（CFG-1 之前写的）都是 .env 那把 key 花的，归内建的 `env`
# 账户（= provider_settings.ENV_ACCOUNT；这里不反向依赖配置模块）。
LEGACY_ACCOUNT = "env"
# 没有 card 字段的行（旧账本行）归内建的 `env` 卡片（= provider_settings.ENV_CARD）。
LEGACY_CARD = "env"
# 调用来源：持久世界（world）还是研究/模拟会话（simulate）。
SOURCE_WORLD = "world"
SOURCE_SIMULATE = "simulate"
SOURCES = (SOURCE_WORLD, SOURCE_SIMULATE)
# 历史研究/模拟会话行没有 source 字段，其 world_id 是 SessionRuntime 拼出的
# `YYYYMMDD_HHMMSS_<scene_id>_<12位十六进制>`；新行直接带 source="simulate"。
_SIMULATE_SESSION_ID_RE = re.compile(r"^\d{8}_\d{6}_.+_[0-9a-f]{12}$")
# 只有这个币种的手填锚点会被减成"估算余额"：花费一律是人民币（CFG-1 §8.2）。
SPEND_CURRENCY = "CNY"


# ── 失败分类 ─────────────────────────────────────────────────────────────


def _sdk_classes() -> Tuple[tuple, tuple]:
    """两个 SDK 的"带状态码"与"连不上"异常类。没装的那个就跳过。"""
    status, connection = [], []
    try:
        import anthropic

        status.append(anthropic.APIStatusError)
        connection.append(anthropic.APIConnectionError)
    except ImportError:  # pragma: no cover - 生产两个都装
        pass
    try:
        import openai

        status.append(openai.APIStatusError)
        connection.append(openai.APIConnectionError)
    except ImportError:  # pragma: no cover
        pass
    return tuple(status), tuple(connection)


def listed_code(raw: Any) -> Optional[str]:
    """把对方给的错误码收进封闭枚举：白名单里的原样，别的 `unlisted`，没有就是 None。"""
    if raw is None:
        return None
    return raw if isinstance(raw, str) and raw in _CODE_FAILURES else CODE_UNLISTED


class StreamFailure(RuntimeError):
    """流在 HTTP 200 之后宣告失败。`code` 只可能是白名单里的值。"""

    def __init__(self, code: Any = None) -> None:
        super().__init__("Responses stream ended with failed status or without terminal event")
        self.code = listed_code(code)


def failure_detail(exc: BaseException) -> Tuple[Optional[int], Optional[str]]:
    """（HTTP 状态码，白名单错误码）。只认 SDK 的异常类和 StreamFailure。"""
    if isinstance(exc, StreamFailure):
        return None, exc.code
    try:
        import openai
    except ImportError:  # pragma: no cover - 生产装了
        return None, None
    if not isinstance(exc, openai.APIError):
        return None, None
    status = getattr(exc, "status_code", None)
    return (status if type(status) is int else None), listed_code(getattr(exc, "code", None))


def classify_failure(exc: BaseException) -> str:
    """把一个 SDK 调用点当场抓到的异常变成一个封闭枚举值。

    只看三样东西：异常是不是 SDK 的某个类（`isinstance`）、它的 `status_code` 是不是
    一个真正的 int、错误码在不在白名单里。消息、类型名、其他属性一概不读；
    认不出来的一律 `unknown`。返回值永远在 `FAILURES` 里。
    """
    status_classes, connection_classes = _sdk_classes()
    status, error_code = failure_detail(exc)
    if error_code == CODE_USAGE_LIMIT:
        return FAILURE_USAGE_LIMITED
    if status is None and error_code in _CODE_FAILURES:
        # 流里报的错没有状态码，只剩错误码可看；有状态码时以状态码为准。
        return _CODE_FAILURES[error_code]
    if connection_classes and isinstance(exc, connection_classes):
        # APITimeoutError 是 APIConnectionError 的子类。
        return FAILURE_NETWORK
    if status_classes and isinstance(exc, status_classes):
        code = getattr(exc, "status_code", None)
        if type(code) is not int:
            return FAILURE_UNKNOWN
        if code >= 500:
            return FAILURE_SERVER
        return _STATUS_FAILURES.get(code, FAILURE_UNKNOWN)
    return FAILURE_UNKNOWN


# ── 价目表 ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Prices:
    """一个模型的四个单价，单位：元 / 百万 token。"""

    input: float
    cache_write: float
    cache_read: float
    output: float

    def to_dict(self) -> Dict[str, float]:
        return {
            "input": self.input,
            "cache_write": self.cache_write,
            "cache_read": self.cache_read,
            "output": self.output,
        }


PRICE_FIELDS = ("input", "cache_write", "cache_read", "output")


def parse_price_table(raw: Any) -> Mapping[str, Prices]:
    """解析 config.yaml 的 `pricing:` 段。没有这一段就是空表。

    形状不对抛 ValueError：价目表写错了应该让这份配置不通过，而不是让账本
    悄悄按错价记一个月。
    """
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, Mapping):
        raise ValueError(f"pricing 必须是 模型名 → 单价 的映射，实际是 {type(raw).__name__}")
    table: Dict[str, Prices] = {}
    for model, entry in raw.items():
        if not isinstance(model, str) or not model:
            raise ValueError(f"pricing 的模型名必须是非空字符串，实际是 {model!r}")
        if not isinstance(entry, Mapping):
            raise ValueError(f"pricing.{model} 必须是映射")
        unknown = set(entry) - set(PRICE_FIELDS)
        if unknown:
            raise ValueError(f"pricing.{model} 有不认识的键：{sorted(map(str, unknown))}")
        values = {}
        for field in PRICE_FIELDS:
            if field not in entry:
                raise ValueError(f"pricing.{model} 缺少 {field}")
            value = entry[field]
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"pricing.{model}.{field} 必须是非负有限数，实际是 {value!r}")
            values[field] = float(value)
        table[model] = Prices(**values)
    return MappingProxyType(table)


# ── usage 归一化 ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Usage:
    fresh_input: int
    cache_write: int
    cache_read: int
    output: int

    def to_dict(self) -> Dict[str, int]:
        return {
            "fresh_input": self.fresh_input,
            "cache_write": self.cache_write,
            "cache_read": self.cache_read,
            "output": self.output,
        }


class _Malformed(Exception):
    pass


_MISSING = object()


def _field(obj: Any, name: str) -> Any:
    if obj is None:
        return _MISSING
    if isinstance(obj, Mapping):
        return obj.get(name, _MISSING)
    return getattr(obj, name, _MISSING)


def _count(value: Any) -> int:
    # bool 是 int 的子类，所以必须比较类型本身。
    if type(value) is not int or value < 0:
        raise _Malformed()
    return value


def normalize_usage(protocol: str, usage: Any) -> Optional[Usage]:
    """把一个响应的 usage 归一成四个非负整数；形状不对返回 None（= 无法估算）。

    anthropic 协议（MiMo 当前就是）：`input_tokens` **不含**缓存命中，
    `cache_read_input_tokens` 另算，二者相加才是总输入。把命中当成包含在
    input_tokens 里，正是 MODEL-1 那次少算约 20 倍的错。

    openai 协议：`prompt_tokens` **已经包含** `cached_tokens`，所以要减掉；
    减之前必须确认 cached <= prompt，否则会算出负数。
    """
    if usage is None:
        return None
    try:
        if protocol == "openai_siwc":
            input_total = _count(_field(usage, "input_tokens"))
            output = _count(_field(usage, "output_tokens"))
            details = _field(usage, "input_tokens_details")
            if details is _MISSING or details is None:
                cached = 0
                write = 0
            else:
                raw_cached = _field(details, "cached_tokens")
                cached = 0 if raw_cached is _MISSING or raw_cached is None else _count(raw_cached)
                raw_write = _field(details, "cache_write_tokens")
                write = 0 if raw_write is _MISSING or raw_write is None else _count(raw_write)
            if cached > input_total:
                raise _Malformed()
            return Usage(input_total - cached, write, cached, output)
        if protocol == "openai":
            prompt = _count(_field(usage, "prompt_tokens"))
            output = _count(_field(usage, "completion_tokens"))
            details = _field(usage, "prompt_tokens_details")
            if details is _MISSING or details is None:
                cached = 0
            else:
                raw_cached = _field(details, "cached_tokens")
                cached = 0 if raw_cached is _MISSING or raw_cached is None else _count(raw_cached)
            if cached > prompt:
                raise _Malformed()
            return Usage(prompt - cached, 0, cached, output)
        fresh = _count(_field(usage, "input_tokens"))
        output = _count(_field(usage, "output_tokens"))
        # MiMo 不提供缓存写入字段；缺省或 null 都按 0（它不单独计费）。
        raw_write = _field(usage, "cache_creation_input_tokens")
        write = 0 if raw_write is _MISSING or raw_write is None else _count(raw_write)
        # 缓存命中：MiMo 没读到缓存时给 null，读到了给整数（2026-10-09 生产实测：
        # 同样形状的请求，命中的那次是 1024，其余都是 null）。所以 null 就是 0。
        # 键根本不存在仍算形状不对：那不是"没命中"，是这家 provider 不报这一项。
        raw_read = _field(usage, "cache_read_input_tokens")
        if raw_read is _MISSING:
            raise _Malformed()
        cache_read = 0 if raw_read is None else _count(raw_read)
        return Usage(fresh, write, cache_read, output)
    except _Malformed:
        return None


def estimate_cost(usage: Optional[Usage], prices: Optional[Prices]) -> Optional[float]:
    """按记下来的单价估算一次调用的花费（元）；任一缺失返回 None。"""
    if usage is None or prices is None:
        return None
    return (
        usage.fresh_input * prices.input
        + usage.cache_write * prices.cache_write
        + usage.cache_read * prices.cache_read
        + usage.output * prices.output
    ) / 1_000_000


# ── 账本记录 ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LedgerRecord:
    at: datetime
    world_id: str
    character_id: str
    path: str
    model: str
    protocol: str
    transport: str
    failure: Optional[str]
    operation: str
    usage: Optional[Usage]
    prices: Optional[Prices]
    cost_yuan: Optional[float]
    # CFG-1 §8.3：这次调用走的线路、计费账户、上游主机名。全部可选：旧行没有，
    # 没有就不写；旧读取器只认它知道的键，读新行不会多出坏行。
    line: Optional[str] = None
    account: Optional[str] = None
    host: Optional[str] = None
    # 调用那一刻账户的价格倍率（字符串，原样抄账户目录）。有它时 cost_yuan 已经
    # 乘过倍率：账户之后改倍率，历史行的花费不跟着变。
    multiplier: Optional[str] = None
    # 出自哪张模型卡片（`env` = .env 派生）。同一账户挂了好几张卡片时靠它分开；
    # 跟随时判分行的 line 是 judge、card 是实际用的那张生成卡片。
    card: Optional[str] = None
    # 调用来源（"world" = 持久世界，"simulate" = 研究/模拟会话）；旧行没有。
    source: Optional[str] = None
    # 套餐线路失败时的 HTTP 状态码与白名单错误码（COG-2）；别的线路和旧行没有。
    status_code: Optional[int] = None
    error_code: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        usage = self.usage.to_dict() if self.usage is not None else {}
        provenance = {
            key: value
            for key, value in (
                ("line", self.line), ("account", self.account), ("host", self.host),
                ("multiplier", self.multiplier), ("card", self.card), ("source", self.source),
                ("status_code", self.status_code), ("error_code", self.error_code),
            )
            if value is not None
        }
        return {
            "at": self.at.astimezone(timezone.utc).isoformat(),
            "world_id": self.world_id,
            "character_id": self.character_id,
            "path": self.path,
            "model": self.model,
            "protocol": self.protocol,
            "transport": self.transport,
            "failure": self.failure,
            "operation": self.operation,
            "fresh_input": usage.get("fresh_input"),
            "cache_write": usage.get("cache_write"),
            "cache_read": usage.get("cache_read"),
            "output": usage.get("output"),
            "prices": self.prices.to_dict() if self.prices is not None else None,
            "cost_yuan": self.cost_yuan,
            **provenance,
        }


def _parse_at(raw: Any) -> datetime:
    if not isinstance(raw, str):
        raise ValueError("at")
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        raise ValueError("at")
    return parsed


def _record_from_dict(raw: Any) -> LedgerRecord:
    """读回一行。任何字段不合规都抛 ValueError，由调用方计入损坏行。"""
    if not isinstance(raw, dict):
        raise ValueError("row")
    counts = [raw.get(k) for k in ("fresh_input", "cache_write", "cache_read", "output")]
    if all(c is None for c in counts):
        usage = None
    else:
        try:
            usage = Usage(*(_count(c) for c in counts))
        except _Malformed as e:
            raise ValueError("usage") from e
    prices_raw = raw.get("prices")
    prices = None
    if prices_raw is not None:
        prices = parse_price_table({"_": prices_raw})["_"]
    cost = raw.get("cost_yuan")
    if cost is not None and (type(cost) not in (int, float) or not math.isfinite(cost)):
        raise ValueError("cost_yuan")
    operation = raw.get("operation")
    transport = raw.get("transport")
    failure = raw.get("failure")
    path = raw.get("path")
    if operation not in OPERATIONS or transport not in (TRANSPORT_RESPONSE, TRANSPORT_ERROR):
        raise ValueError("enum")
    if failure is not None and failure not in FAILURES:
        raise ValueError("failure")
    # 写入路径上这几个字段是一起定的：拿到响应就没有失败分类；SDK 抛了异常
    # 就一定有分类，而且这次操作一定是 failed。对不上的行不是我们写的。
    if transport == TRANSPORT_RESPONSE and failure is not None:
        raise ValueError("consistency")
    if transport == TRANSPORT_ERROR and (failure is None or operation != OPERATION_FAILED):
        raise ValueError("consistency")
    if path not in PATHS:
        raise ValueError("path")
    strings = [raw.get(k) for k in ("world_id", "character_id", "model", "protocol")]
    if not all(isinstance(s, str) for s in strings):
        raise ValueError("strings")
    if cost is not None and (usage is None or prices is None):
        raise ValueError("consistency")
    provenance = {key: raw.get(key) for key in ("line", "account", "host", "multiplier", "card", "source")}
    if not all(value is None or isinstance(value, str) for value in provenance.values()):
        raise ValueError("provenance")
    if provenance["source"] is not None and provenance["source"] not in SOURCES:
        raise ValueError("source")
    status_code, error_code = raw.get("status_code"), raw.get("error_code")
    if status_code is not None and type(status_code) is not int:
        raise ValueError("status_code")
    if error_code is not None and error_code not in ERROR_CODES:
        raise ValueError("error_code")
    return LedgerRecord(
        at=_parse_at(raw.get("at")),
        world_id=strings[0],
        character_id=strings[1],
        path=path,
        model=strings[2],
        protocol=strings[3],
        transport=transport,
        failure=failure,
        operation=operation,
        usage=usage,
        prices=prices,
        cost_yuan=float(cost) if cost is not None else None,
        status_code=status_code,
        error_code=error_code,
        **provenance,
    )


# ── 账本文件 ─────────────────────────────────────────────────────────────

LEDGER_WRITE_FAILED = "[usage-ledger] 用量账本写入失败；这次调用照常进行，统计会少一行"


def _order(record: "LedgerRecord") -> Tuple[datetime, int]:
    """读账的顺序：按 `at`；同一时刻时，不成功的排在成功的后面。

    这样同一份账本不论行序如何，汇总都一样；而且平局时偏保守——一次跟失败
    同时结束的成功不会把告警清掉。"""
    return (record.at, 0 if record.operation == OPERATION_OK else 1)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class _DayStreakSegment:
    """某一天某条 (path, card) 线上的连续失败摘要：有没有 ok，以及最后一次 ok 之后的非 ok 段。"""

    has_ok: bool = False
    tail_count: int = 0
    first_at: Optional[datetime] = None
    last_failure: Optional[str] = None


_EMPTY_SEGMENT = _DayStreakSegment()


@dataclass(frozen=True)
class _DayStreakCache:
    sig: Optional[Tuple[int, int, int]]
    corrupt: int
    in_day_bounds: bool
    max_at: Optional[datetime]
    ambiguous_ids: frozenset[str]
    resolved_worlds: Optional[frozenset[str]]
    segments: Mapping[Tuple[str, Optional[str]], _DayStreakSegment]

    def segment(self, path: str, card: Optional[str]) -> _DayStreakSegment:
        return self.segments.get((path, card), _EMPTY_SEGMENT)

    def matches_worlds(self, known_world_ids: Optional[frozenset[str]]) -> bool:
        if not self.ambiguous_ids:
            return True
        wanted = None if known_world_ids is None else (self.ambiguous_ids & known_world_ids)
        return self.resolved_worlds == wanted


def _build_day_segments(
    records: Iterable[LedgerRecord],
    *,
    known_world_ids: Optional[Collection[str]] = None,
) -> Dict[Tuple[str, Optional[str]], _DayStreakSegment]:
    state: Dict[Tuple[str, Optional[str]], List[Any]] = {}
    for record in records:
        if record.path not in SERVING_PATHS:
            continue
        if is_simulate_record(record, known_world_ids=known_world_ids):
            continue
        failure_label = record.failure if record.failure is not None else record.operation
        for key in ((record.path, card_of(record)), (record.path, None)):
            entry = state.get(key)
            if entry is None:
                entry = [False, 0, None, None]
                state[key] = entry
            if record.operation == OPERATION_OK:
                entry[0] = True
                entry[1] = 0
                entry[2] = None
                entry[3] = None
            else:
                if entry[1] == 0:
                    entry[2] = record.at
                entry[1] += 1
                entry[3] = failure_label
    return {
        key: _DayStreakSegment(
            has_ok=entry[0],
            tail_count=entry[1],
            first_at=entry[2],
            last_failure=entry[3],
        )
        for key, entry in state.items()
    }


def _prepend_segment(
    older: _DayStreakSegment, newer: _DayStreakSegment
) -> _DayStreakSegment:
    if newer.has_ok:
        return newer
    if older.tail_count == 0:
        return _DayStreakSegment(
            has_ok=older.has_ok,
            tail_count=newer.tail_count,
            first_at=newer.first_at,
            last_failure=newer.last_failure,
        )
    return _DayStreakSegment(
        has_ok=older.has_ok,
        tail_count=older.tail_count + newer.tail_count,
        first_at=older.first_at,
        last_failure=newer.last_failure if newer.tail_count > 0 else older.last_failure,
    )


def _segment_to_streak(seg: _DayStreakSegment) -> Dict[str, Any]:
    if seg.tail_count <= 0 or seg.first_at is None:
        return {"consecutive": 0, "since": None, "last_failure": None}
    return {
        "consecutive": seg.tail_count,
        "since": seg.first_at.astimezone(timezone.utc).isoformat(),
        "last_failure": seg.last_failure,
    }


class UsageLedger:
    """按北京日期分文件的追加式 JSONL 账本。

    追加持一把进程内的锁，每次写完整一行。写失败不抛：计数、往 stderr 打一行
    固定文本。这个可见性只到"当前进程 + 容器日志"，进程重启后计数归零。
    """

    def __init__(self, root: Path, *, clock: Callable[[], datetime] = _utcnow):
        self._root = Path(root)
        self._clock = clock
        self._lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._day_cache: Dict[date, _DayStreakCache] = {}
        self._write_failures = 0

    @property
    def root(self) -> Path:
        return self._root

    @property
    def write_failures(self) -> int:
        with self._lock:
            return self._write_failures

    def now(self) -> datetime:
        return self._clock()

    def _file_for(self, day: date) -> Path:
        return self._root / f"{day.isoformat()}.jsonl"

    def append(self, record: LedgerRecord) -> bool:
        line = json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True) + "\n"
        day = record.at.astimezone(BEIJING).date()
        with self._lock:
            try:
                self._root.mkdir(parents=True, exist_ok=True)
                with open(self._file_for(day), "a", encoding="utf-8") as fh:
                    fh.write(line)
            except Exception:
                self._write_failures += 1
                print(LEDGER_WRITE_FAILED, file=sys.stderr)
                return False
        with self._cache_lock:
            self._day_cache.pop(day, None)
        return True

    def _parse_file(
        self, path: Path, *, since: Optional[datetime] = None
    ) -> Tuple[List[LedgerRecord], int]:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return [], 0
        except (OSError, UnicodeDecodeError):
            return [], 1
        records: List[LedgerRecord] = []
        corrupt = 0
        for line in lines:
            if not line.strip():
                continue
            try:
                record = _record_from_dict(json.loads(line))
            except (ValueError, TypeError, KeyError):
                corrupt += 1
                continue
            if since is not None and record.at < since:
                continue
            records.append(record)
        return records, corrupt

    def _day_streak_summary(
        self, day: date, *, known_world_ids: Optional[frozenset[str]] = None
    ) -> _DayStreakCache:
        """读并缓存某个旧日文件的连续失败摘要，按文件 (size, mtime_ns, ino) 与世界集合判失效。"""
        path = self._file_for(day)
        try:
            st = path.stat()
        except FileNotFoundError:
            with self._cache_lock:
                self._day_cache.pop(day, None)
            return _DayStreakCache(
                sig=None,
                corrupt=0,
                in_day_bounds=True,
                max_at=None,
                ambiguous_ids=frozenset(),
                resolved_worlds=None,
                segments={},
            )
        except OSError:
            return _DayStreakCache(
                sig=None,
                corrupt=1,
                in_day_bounds=True,
                max_at=None,
                ambiguous_ids=frozenset(),
                resolved_worlds=None,
                segments={},
            )
        sig = (st.st_size, st.st_mtime_ns, st.st_ino)
        with self._cache_lock:
            cached = self._day_cache.get(day)
            if cached is not None and cached.sig == sig and cached.matches_worlds(known_world_ids):
                return cached
        records, corrupt = self._parse_file(path)
        records.sort(key=_order)
        in_day_bounds = all(r.at.astimezone(BEIJING).date() == day for r in records)
        max_at = records[-1].at if records else None
        ambiguous_ids = frozenset(
            r.world_id
            for r in records
            if r.path in SERVING_PATHS
            and r.source is None
            and _SIMULATE_SESSION_ID_RE.match(r.world_id)
        )
        resolved_worlds = (
            None if known_world_ids is None else (ambiguous_ids & known_world_ids)
        )
        summary = _DayStreakCache(
            sig=sig,
            corrupt=corrupt,
            in_day_bounds=in_day_bounds,
            max_at=max_at,
            ambiguous_ids=ambiguous_ids,
            resolved_worlds=resolved_worlds,
            segments=_build_day_segments(records, known_world_ids=known_world_ids),
        )
        with self._cache_lock:
            self._day_cache[day] = summary
        return summary

    def read(
        self, since: Optional[datetime] = None, *, until_day: Optional[date] = None
    ) -> Tuple[List[LedgerRecord], int]:
        """读出 `since`（含）之后的所有记录，按 `at` 排序；返回 (记录, 损坏行数)。

        只打开日期不早于 `since` 那天（北京日期）、且不晚于 `until_day` 的文件；
        单日读取直接打开对应日期文件，不枚举整个目录。
        """
        if not self._root.is_dir():
            return [], 0
        first_day = since.astimezone(BEIJING).date() if since is not None else None
        if first_day is not None and until_day is not None:
            if first_day > until_day:
                return [], 0
            if first_day == until_day:
                records, corrupt = self._parse_file(self._file_for(first_day), since=since)
                records.sort(key=_order)
                return records, corrupt
        records: List[LedgerRecord] = []
        corrupt = 0
        for path in sorted(self._root.glob("*.jsonl")):
            try:
                day = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if first_day is not None and day < first_day:
                continue
            if until_day is not None and day > until_day:
                continue
            day_records, day_corrupt = self._parse_file(path, since=since)
            records.extend(day_records)
            corrupt += day_corrupt
        records.sort(key=_order)
        return records, corrupt

    def _days(self) -> List[date]:
        if not self._root.is_dir():
            return []
        days = []
        for path in self._root.glob("*.jsonl"):
            try:
                days.append(date.fromisoformat(path.stem))
            except ValueError:
                continue
        return sorted(days)

    def latest(self) -> Optional[LedgerRecord]:
        """时间上最后一行有效记录（从最近一天往前找，跳过坏行）。"""
        for day in reversed(self._days()):
            records, _ = self.read(
                datetime.combine(day, datetime.min.time(), BEIJING), until_day=day
            )
            if records:
                return records[-1]
        return None

    def earliest(self) -> Optional[datetime]:
        """账本里最早一行的时刻。只读最早那个有内容的文件。"""
        for day in self._days():
            start = datetime.combine(day, datetime.min.time(), BEIJING)
            records, _ = self.read(since=start, until_day=day)
            if records:
                return records[0].at
        return None


# ── 余额锚点 ─────────────────────────────────────────────────────────────


class AnchorError(ValueError):
    """锚点不合规。消息是给操作者看的固定措辞。"""


@dataclass(frozen=True)
class BalanceAnchor:
    balance_yuan: float
    at: datetime

    def to_dict(self) -> Dict[str, Any]:
        return {
            "balance_yuan": self.balance_yuan,
            "at": self.at.astimezone(timezone.utc).isoformat(),
        }


@dataclass(frozen=True)
class AccountView:
    """汇总要知道的一个账户：币种、退没退役，以及校验过的锚点。

    `anchor` 的数额是账户原币种（字段名沿用 balance_yuan）；锚点无效时 anchor
    为 None、`anchor_problem` 说为什么。
    """

    currency: str
    anchor: Optional[BalanceAnchor] = None
    anchor_problem: Optional[str] = None
    retired: bool = False


def account_of(record: "LedgerRecord") -> str:
    return record.account if record.account is not None else LEGACY_ACCOUNT


def card_of(record: "LedgerRecord") -> str:
    """这条记录归属哪张模型卡片；没有 card 字段的旧行归内建 env 卡片。"""
    return record.card if record.card else LEGACY_CARD


def is_simulate_record(
    record: "LedgerRecord",
    *,
    known_world_ids: Optional[Collection[str]] = None,
) -> bool:
    """是否来自研究/模拟会话（不混进持久世界的断供告警）。

    新行看显式的 source 字段；历史没有 source 字段的行必须同时满足：
    1) 调用方拿到了已知持久世界 ID 集合（拿不到时保守当世界行，宁可多报不漏报）；
    2) world_id 不是一个存在的持久世界；
    3) world_id 符合 SessionRuntime 的 session_id 形态（YYYYMMDD_HHMMSS_<scene>_<12hex>）。
    """
    if record.source == SOURCE_SIMULATE:
        return True
    if record.source == SOURCE_WORLD:
        return False
    if known_world_ids is None:
        return False
    if record.world_id in known_world_ids:
        return False
    return bool(_SIMULATE_SESSION_ID_RE.match(record.world_id))


def validate_anchor(balance_yuan: Any, at: Optional[datetime], now: datetime) -> BalanceAnchor:
    if type(balance_yuan) not in (int, float) or not math.isfinite(balance_yuan):
        raise AnchorError("余额必须是有限的数字")
    if not ANCHOR_MIN_YUAN <= balance_yuan <= ANCHOR_MAX_YUAN:
        raise AnchorError(
            f"余额必须在 {ANCHOR_MIN_YUAN:g} 到 {ANCHOR_MAX_YUAN:g} 元之间"
        )
    if at is None:
        at = now
    if at.tzinfo is None:
        raise AnchorError("时间必须带时区")
    if at > now + ANCHOR_FUTURE_SKEW:
        raise AnchorError("时间不能在未来")
    return BalanceAnchor(float(balance_yuan), at)


def load_anchor(root: Path) -> Optional[BalanceAnchor]:
    path = Path(root) / ANCHOR_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        balance = raw["balance_yuan"]
        if type(balance) not in (int, float) or not math.isfinite(balance):
            return None
        return BalanceAnchor(float(balance), _parse_at(raw["at"]))
    except (OSError, ValueError, TypeError, KeyError):
        return None


def save_anchor(root: Path, anchor: BalanceAnchor) -> None:
    """原子写：临时文件写完再 rename，读的人只会看到旧的或新的。"""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    target = root / ANCHOR_FILE
    tmp = root / f".{ANCHOR_FILE}.tmp"
    tmp.write_text(json.dumps(anchor.to_dict(), sort_keys=True), encoding="utf-8")
    tmp.replace(target)


# ── 连续失败确认 ─────────────────────────────────────────────────────────


class StreakAckError(ValueError):
    """连续失败确认请求不合规。消息是给操作者看的固定措辞。"""


@dataclass(frozen=True)
class FailureStreakAck:
    """操作者确认过的某条线路的一段连续失败（线路 + 卡片 + 起点 + 当时的次数）。"""

    path: str
    card: str
    since: datetime
    consecutive: int
    acknowledged_at: Optional[datetime] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "path": self.path,
            "card": self.card,
            "since": self.since.astimezone(timezone.utc).isoformat(),
            "consecutive": self.consecutive,
        }
        if self.acknowledged_at is not None:
            out["acknowledged_at"] = self.acknowledged_at.astimezone(timezone.utc).isoformat()
        return out


def validate_streak_ack(
    path: Any,
    card: Any,
    since: Any,
    consecutive: Any,
    acknowledged_at: Optional[datetime] = None,
) -> FailureStreakAck:
    if path not in SERVING_PATHS:
        raise StreakAckError("线路必须是 generation 或 judge")
    if not isinstance(card, str) or not card.strip():
        raise StreakAckError("模型卡片不能为空")
    if not isinstance(since, datetime) or since.tzinfo is None:
        raise StreakAckError("失败起点时间必须带时区")
    if type(consecutive) is not int or consecutive < 1:
        raise StreakAckError("连续失败次数必须是正整数")
    if acknowledged_at is not None and (
        not isinstance(acknowledged_at, datetime) or acknowledged_at.tzinfo is None
    ):
        raise StreakAckError("确认时间必须带时区")
    return FailureStreakAck(
        path=path,
        card=card,
        since=since,
        consecutive=consecutive,
        acknowledged_at=acknowledged_at,
    )


def _ack_from_dict(raw: Any) -> Optional[FailureStreakAck]:
    if not isinstance(raw, dict):
        return None
    try:
        path = raw["path"]
        card = raw["card"]
        since = _parse_at(raw["since"])
        consecutive = raw["consecutive"]
        ack_at_raw = raw.get("acknowledged_at")
        ack_at = _parse_at(ack_at_raw) if ack_at_raw is not None else None
        return validate_streak_ack(path, card, since, consecutive, ack_at)
    except (ValueError, TypeError, KeyError):
        return None


def load_streak_acks(root: Path) -> Dict[str, FailureStreakAck]:
    """按线路读确认文件；不存在、损坏或缺少 path/card 的旧格式一律当未确认。"""
    path = Path(root) / STREAK_ACK_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    if "acks" in raw:
        entries = raw["acks"]
        if not isinstance(entries, dict):
            return {}
        acks: Dict[str, FailureStreakAck] = {}
        for key, entry in entries.items():
            ack = _ack_from_dict(entry)
            if ack is not None and ack.path == key:
                acks[key] = ack
        return acks
    single = _ack_from_dict(raw)
    return {single.path: single} if single is not None else {}


def load_streak_ack(root: Path, path: Optional[str] = None) -> Optional[FailureStreakAck]:
    """读单条线路的确认记录；不传 path 且恰好只有一条确认记录时返回那一条。"""
    acks = load_streak_acks(root)
    if path is not None:
        return acks.get(path)
    if len(acks) == 1:
        return next(iter(acks.values()))
    return None


def save_streak_ack(root: Path, ack: FailureStreakAck) -> None:
    """原子写：按线路合并后用唯一临时文件写完 fsync 再 replace，读的人只会看到旧的或新的。"""
    validated = validate_streak_ack(
        ack.path, ack.card, ack.since, ack.consecutive, ack.acknowledged_at
    )
    root = Path(root)
    with _STREAK_ACK_LOCK:
        acks = load_streak_acks(root)
        acks[validated.path] = validated
        payload = (
            json.dumps(
                {"acks": {p: a.to_dict() for p, a in sorted(acks.items())}},
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        root.mkdir(parents=True, exist_ok=True)
        target = root / STREAK_ACK_FILE
        fd, tmp_name = tempfile.mkstemp(
            dir=str(root), prefix=f".{STREAK_ACK_FILE}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def is_streak_acknowledged(
    streak: Mapping[str, Any],
    ack: Optional[FailureStreakAck],
    *,
    path: Optional[str] = None,
    card: Optional[str] = None,
) -> bool:
    """当前连续失败段是否已被确认：必须是同一 (path, card, since) 且没有新增失败。"""
    if ack is None:
        return False
    target_path = path if path is not None else streak.get("path")
    target_card = card if card is not None else streak.get("card")
    if target_path not in SERVING_PATHS or not isinstance(target_card, str) or not target_card:
        return False
    if ack.path != target_path or ack.card != target_card:
        return False
    since_raw = streak.get("since")
    consecutive = streak.get("consecutive", 0)
    if not since_raw or type(consecutive) is not int or consecutive <= 0:
        return False
    try:
        streak_since = _parse_at(since_raw)
    except ValueError:
        return False
    return streak_since == ack.since and consecutive <= ack.consecutive


# ── 汇总 ─────────────────────────────────────────────────────────────────


def failure_streak(
    records: Iterable[LedgerRecord],
    *,
    card: Optional[str] = None,
    path: Optional[str] = None,
    exclude_simulate: bool = True,
    known_world_ids: Optional[Collection[str]] = None,
) -> Dict[str, Any]:
    """最近一次 operation=ok 之后的连续不成功段。

    只有 ok 能归零：拿到 HTTP 200 但没文本、被过滤、判分解析失败，世界一样
    是哑的。`records` 必须已按 `at` 排好。

    续命（`warm`）不算：它成功不代表世界能说话，它失败也不代表世界哑了。
    给了 `card` / `path` 时只看归属该卡片（card=None 当 env）与该路径的记录；
    研究/模拟会话的记录默认不计入世界的断供告警。
    """
    tail: List[LedgerRecord] = []
    for record in records:
        if path is not None:
            if record.path != path:
                continue
        elif record.path not in SERVING_PATHS:
            continue
        if exclude_simulate and is_simulate_record(record, known_world_ids=known_world_ids):
            continue
        if card is not None and card_of(record) != card:
            continue
        if record.operation == OPERATION_OK:
            tail = []
        else:
            tail.append(record)
    if not tail:
        return {"consecutive": 0, "since": None, "last_failure": None}
    last = tail[-1]
    last_failure = last.failure if last.failure is not None else last.operation
    return {
        "consecutive": len(tail),
        "since": tail[0].at.astimezone(timezone.utc).isoformat(),
        "last_failure": last_failure,
    }


def _is_more_severe(candidate: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    """比较两段连续失败谁更严重：次数多的更严重；次数相同时起点更早的更严重。"""
    cand_n = candidate["consecutive"]
    curr_n = current["consecutive"]
    if cand_n != curr_n:
        return cand_n > curr_n
    if cand_n <= 0:
        return False
    return _parse_at(candidate["since"]) < _parse_at(current["since"])


def select_top_failure_streak(
    failure_streaks: Mapping[str, Mapping[str, Any]],
) -> Tuple[str, Mapping[str, Any]]:
    """顶层 failure_streak 选线规则：优先未确认且告警里最严重的，否则按原严重度选。"""
    ordered = [(path, failure_streaks[path]) for path in SERVING_PATHS]
    unacked_alerting = [
        (path, streak)
        for path, streak in ordered
        if streak.get("alert") and not streak.get("acknowledged")
    ]
    pool = unacked_alerting or ordered
    chosen_path, chosen = pool[0]
    for path, candidate in pool[1:]:
        if _is_more_severe(candidate, chosen):
            chosen_path, chosen = path, candidate
    return chosen_path, chosen


def _has_serving_ok(
    records: Iterable[LedgerRecord],
    *,
    path: str,
    card: Optional[str],
    now: datetime,
    known_world_ids: Optional[Collection[str]] = None,
) -> bool:
    for record in records:
        if record.at > now:
            continue
        if record.path != path:
            continue
        if is_simulate_record(record, known_world_ids=known_world_ids):
            continue
        if card is not None and card_of(record) != card:
            continue
        if record.operation == OPERATION_OK:
            return True
    return False


def _blank_bucket() -> Dict[str, Any]:
    return {
        "calls": 0,
        "fresh_input": 0,
        "cache_write": 0,
        "cache_read": 0,
        "output": 0,
        "cost_yuan": 0.0,
        "unpriced": 0,
        "no_usage": 0,
        "billing_uncertain": 0,
        "failed": 0,
    }


def _add(bucket: Dict[str, Any], record: LedgerRecord) -> None:
    bucket["calls"] += 1
    if record.usage is not None:
        for key, value in record.usage.to_dict().items():
            bucket[key] += value
    elif record.transport == TRANSPORT_RESPONSE:
        bucket["no_usage"] += 1
    if record.cost_yuan is not None:
        bucket["cost_yuan"] += record.cost_yuan
    elif record.usage is not None:
        bucket["unpriced"] += 1
    if record.transport == TRANSPORT_ERROR:
        bucket["failed"] += 1
        if record.failure in BILLING_UNCERTAIN:
            bucket["billing_uncertain"] += 1


def _finish(bucket: Dict[str, Any]) -> Dict[str, Any]:
    total_input = bucket["fresh_input"] + bucket["cache_read"]
    bucket["cache_hit_rate"] = bucket["cache_read"] / total_input if total_input else None
    bucket["cost_yuan"] = round(bucket["cost_yuan"], 8)
    return bucket


def balance_estimate(
    records: Iterable[LedgerRecord],
    anchor: Optional[BalanceAnchor],
    *,
    earliest: Optional[datetime],
    warn_yuan: float,
) -> Optional[Dict[str, Any]]:
    if anchor is None:
        return None
    # 锚点是"此刻的余额"：同一时刻已经结束的那次调用算在锚点之前。
    after = [r for r in records if r.at > anchor.at]
    spent = sum(r.cost_yuan for r in after if r.cost_yuan is not None)
    estimated = anchor.balance_yuan - spent
    return {
        "anchor": anchor.to_dict(),
        "spent_since_anchor_yuan": round(spent, 8),
        "estimated_yuan": round(estimated, 8),
        "uncounted_calls": sum(1 for r in after if r.cost_yuan is None),
        "billing_uncertain_calls": sum(
            1 for r in after if r.transport == TRANSPORT_ERROR and r.failure in BILLING_UNCERTAIN
        ),
        "anchor_before_ledger": earliest is None or anchor.at < earliest,
        "low": estimated < warn_yuan,
        "warn_yuan": warn_yuan,
    }


def account_balance(
    records: Iterable[LedgerRecord],
    view: AccountView,
    *,
    earliest: Optional[datetime],
    warn_yuan: float,
    switched_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    """一个账户的余额：只扣归属它的行（`records` 由调用方按 account_of 筛好）。

    币种不是人民币时不相减，只给锚点和"锚点之后本账户花了 ¥x"（§8.2）。
    `switched_at` 是最近一次旧版本 → 新版本的切换（§9）：锚点早于它就提醒重填。
    """
    subtracts = view.currency == SPEND_CURRENCY
    out: Dict[str, Any] = {
        "currency": view.currency,
        "retired": view.retired,
        "anchor": None,
        "anchor_problem": view.anchor_problem,
        "spent_since_anchor_yuan": None,
        "estimated": None,
        "uncounted_calls": 0,
        "billing_uncertain_calls": 0,
        "anchor_before_ledger": None,
        "anchor_before_switch": None,
        "low": False,
        "warn_yuan": warn_yuan if subtracts else None,
    }
    anchor = view.anchor
    if anchor is None:
        return out
    # 锚点是"此刻的余额"：同一时刻已经结束的那次调用算在锚点之前。
    after = [r for r in records if r.at > anchor.at]
    spent = sum(r.cost_yuan for r in after if r.cost_yuan is not None)
    out.update(
        anchor={
            "balance": anchor.balance_yuan,
            "currency": view.currency,
            "at": anchor.to_dict()["at"],
        },
        spent_since_anchor_yuan=round(spent, 8),
        uncounted_calls=sum(1 for r in after if r.cost_yuan is None),
        billing_uncertain_calls=sum(
            1 for r in after if r.transport == TRANSPORT_ERROR and r.failure in BILLING_UNCERTAIN
        ),
        anchor_before_ledger=earliest is None or anchor.at < earliest,
        anchor_before_switch=switched_at is not None and anchor.at < switched_at,
    )
    if subtracts:
        estimated = anchor.balance_yuan - spent
        out.update(estimated=round(estimated, 8), low=estimated < warn_yuan)
    return out


def summarize(
    ledger: UsageLedger,
    *,
    days: int,
    anchor: Optional[BalanceAnchor] = None,
    accounts: Optional[Mapping[str, AccountView]] = None,
    switched_at: Optional[datetime] = None,
    streak_ack: Optional[Union[FailureStreakAck, Mapping[str, FailureStreakAck]]] = None,
    streak_acks: Optional[Mapping[str, FailureStreakAck]] = None,
    generation_card: Optional[str] = None,
    judge_card: Optional[str] = None,
    known_world_ids: Optional[Collection[str]] = None,
    alert_threshold: int = DEFAULT_FAILURE_ALERT,
    warn_yuan: float = DEFAULT_BALANCE_WARN_YUAN,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """`days` 个北京日（含今天）的汇总、连续失败段、余额估算。

    给了 `accounts`（CFG-1）：余额按账户算，每个账户只扣归属它的行；顶层的
    `balance` 是 `env` 账户那一份、沿用旧形状，给还没改的界面用。`anchor` 被忽略。
    没给 `accounts`：旧行为，一个锚点扣全部行。

    连续失败按生成 / 判分两条线各自过滤（各自按当前生效卡片 + 各自 path，排除
    研究/模拟会话）；顶层 `failure_streak` 报更严重的那一段（形状不变），
    `failure_streaks` 分别列出两条线的结果。
    """
    now = now or ledger.now()
    today = now.astimezone(BEIJING).date()
    first_day = today - timedelta(days=max(days, 1) - 1)
    window_start = datetime.combine(first_day, datetime.min.time(), BEIJING)

    # 只读需要的那几天：窗口起点和锚点里更早的那个。若任一条生效线的连续失败段
    # 在读取范围内还没遇到 ok，说明更早的文件里可能还有，按天往前补读直到两条线
    # 都见到 ok 或读完账本。
    if accounts is not None:
        env_view = accounts.get(LEGACY_ACCOUNT)
        anchor = env_view.anchor if env_view is not None else None
    anchors = [anchor] if anchor is not None else []
    if accounts is not None:
        anchors += [view.anchor for view in accounts.values() if view.anchor is not None]
    read_from = min([window_start] + [a.at for a in anchors])
    read_from = datetime.combine(read_from.astimezone(BEIJING).date(), datetime.min.time(), BEIJING)
    known_worlds_set: Optional[frozenset[str]] = (
        frozenset(known_world_ids) if known_world_ids is not None else None
    )
    all_records, corrupt = ledger.read(since=read_from)
    # 时钟跳回、或者有人手写了未来的行：还没发生的调用不算。
    all_records = [r for r in all_records if r.at <= now]
    window_segments = _build_day_segments(all_records, known_world_ids=known_worlds_set)
    line_segments: Dict[str, _DayStreakSegment] = {
        PATH_GENERATION: window_segments.get((PATH_GENERATION, generation_card), _EMPTY_SEGMENT),
        PATH_JUDGE: window_segments.get((PATH_JUDGE, judge_card), _EMPTY_SEGMENT),
    }
    line_cards: Dict[str, Optional[str]] = {
        PATH_GENERATION: generation_card,
        PATH_JUDGE: judge_card,
    }
    need_paths = [p for p in SERVING_PATHS if not line_segments[p].has_ok]
    fallback_full_streak = False
    if need_paths:
        older_days = [d for d in ledger._days() if d < read_from.date()]
        for day in reversed(older_days):
            day_cache = ledger._day_streak_summary(day, known_world_ids=known_worlds_set)
            if not day_cache.in_day_bounds or (
                day_cache.max_at is not None and day_cache.max_at > now
            ):
                fallback_full_streak = True
                break
            corrupt += day_cache.corrupt
            for path in need_paths:
                line_segments[path] = _prepend_segment(
                    day_cache.segment(path, line_cards[path]), line_segments[path]
                )
            need_paths = [p for p in need_paths if not line_segments[p].has_ok]
            if not need_paths:
                break
        if fallback_full_streak:
            # Only reached when an older day file holds rows stamped outside its own day
            # (hand-written rows, clock rollback). Per-day reads filter by the file's date
            # and would drop those rows, so read the whole ledger once and sort.
            full_records, corrupt = ledger.read()
            streak_records = [r for r in full_records if r.at <= now]
            streak_records.sort(key=_order)
    window = [r for r in all_records if r.at >= window_start]

    by_day: Dict[str, Dict[str, Any]] = {}
    by_world: Dict[str, Dict[str, Any]] = {}
    by_path: Dict[str, Dict[str, Any]] = {}
    by_character: Dict[str, Dict[str, Any]] = {}
    by_account: Dict[str, Dict[str, Any]] = {}
    total = _blank_bucket()
    for record in window:
        day_key = record.at.astimezone(BEIJING).date().isoformat()
        for table, key in (
            (by_day, day_key),
            (by_world, record.world_id),
            (by_path, record.path),
            (by_character, record.character_id),
            (by_account, account_of(record)),
        ):
            _add(table.setdefault(key, _blank_bucket()), record)
        _add(total, record)

    def finish_all(table: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        return {key: _finish(table[key]) for key in sorted(table)}

    acks_by_path: Dict[str, FailureStreakAck] = {}
    if isinstance(streak_ack, FailureStreakAck):
        acks_by_path[streak_ack.path] = streak_ack
    elif isinstance(streak_ack, Mapping):
        acks_by_path.update(streak_ack)
    if streak_acks is not None:
        acks_by_path.update(streak_acks)

    def _decorate(raw: Dict[str, Any], *, path: str, card: Optional[str]) -> Dict[str, Any]:
        decorated = {
            **raw,
            "alert": raw["consecutive"] >= alert_threshold,
            "alert_threshold": alert_threshold,
        }
        decorated["acknowledged"] = is_streak_acknowledged(
            decorated,
            acks_by_path.get(path),
            path=path,
            card=card or LEGACY_CARD,
        )
        return decorated

    if fallback_full_streak:
        gen_raw = failure_streak(
            streak_records,
            card=generation_card,
            path=PATH_GENERATION,
            known_world_ids=known_worlds_set,
        )
        judge_raw = failure_streak(
            streak_records,
            card=judge_card,
            path=PATH_JUDGE,
            known_world_ids=known_worlds_set,
        )
    else:
        gen_raw = _segment_to_streak(line_segments[PATH_GENERATION])
        judge_raw = _segment_to_streak(line_segments[PATH_JUDGE])
    gen_decorated = _decorate(gen_raw, path=PATH_GENERATION, card=generation_card)
    judge_decorated = _decorate(judge_raw, path=PATH_JUDGE, card=judge_card)
    failure_streaks = {
        PATH_GENERATION: {"card": generation_card, **gen_decorated},
        PATH_JUDGE: {"card": judge_card, **judge_decorated},
    }
    _, top_streak = select_top_failure_streak(
        {PATH_GENERATION: gen_decorated, PATH_JUDGE: judge_decorated}
    )
    streak = dict(top_streak)
    earliest = ledger.earliest() if anchors else None
    balance_rows = all_records
    balances = None
    if accounts is not None:
        balance_rows = [r for r in all_records if account_of(r) == LEGACY_ACCOUNT]
        balances = {
            account_id: account_balance(
                [r for r in all_records if account_of(r) == account_id],
                accounts[account_id],
                earliest=earliest,
                warn_yuan=warn_yuan,
                switched_at=switched_at,
            )
            for account_id in sorted(accounts)
        }
    return {
        "now": now.astimezone(timezone.utc).isoformat(),
        "timezone": "Asia/Shanghai",
        "days": [first_day.isoformat(), today.isoformat()],
        "total": _finish(total),
        "by_day": finish_all(by_day),
        "by_world": finish_all(by_world),
        "by_path": finish_all(by_path),
        "by_character": finish_all(by_character),
        "by_account": finish_all(by_account),
        "failure_streak": streak,
        "failure_streaks": failure_streaks,
        "failure_streak_ack_by_line": True,
        "balance": balance_estimate(
            balance_rows,
            anchor,
            earliest=earliest,
            warn_yuan=warn_yuan,
        ),
        "balances": balances,
        "ledger_write_failures": ledger.write_failures,
        "corrupt_lines": corrupt,
    }


__all__ = [
    "BEIJING",
    "BILLING_UNCERTAIN",
    "LEGACY_ACCOUNT",
    "LEGACY_CARD",
    "SOURCES",
    "SOURCE_SIMULATE",
    "SOURCE_WORLD",
    "STREAK_ACK_FILE",
    "AccountView",
    "AnchorError",
    "BalanceAnchor",
    "FailureStreakAck",
    "LedgerRecord",
    "Prices",
    "StreakAckError",
    "Usage",
    "UsageLedger",
    "account_balance",
    "account_of",
    "balance_estimate",
    "card_of",
    "StreamFailure",
    "classify_failure",
    "failure_detail",
    "estimate_cost",
    "failure_streak",
    "is_simulate_record",
    "is_streak_acknowledged",
    "load_anchor",
    "load_streak_ack",
    "load_streak_acks",
    "normalize_usage",
    "parse_price_table",
    "save_anchor",
    "save_streak_ack",
    "select_top_failure_streak",
    "summarize",
    "validate_anchor",
    "validate_streak_ack",
]
