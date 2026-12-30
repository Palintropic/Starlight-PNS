# pns/runtime/codex_quota.py — Codex 额度读数的数据结构、校验、读写与新鲜度判断
#
# 这个模块只处理外部探针写下来的小 JSON 文件，不起进程、不联网、不碰任何令牌。
# 所有来自外部（RPC 响应或磁盘文件）的值都必须经过严格类型与范围校验；异常文案
# 固定，绝不把邮箱原文、accountId 或服务端返回体带进文件、输出或异常里。
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

SCHEMA_VERSION = 1
FIVE_HOUR_MINUTES = 300
WEEKLY_MINUTES = 10080
MAX_QUOTA_FILE_BYTES = 64 * 1024
DEFAULT_MAX_AGE = timedelta(minutes=15)
MAX_FUTURE_SKEW = timedelta(minutes=2)
FILE_MODE = 0o600

_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{16}$")
_READING_KEYS = frozenset(
    {
        "schema",
        "read_at",
        "account_fingerprint",
        "plan_type",
        "usage_allowed",
        "five_hour",
        "weekly",
    }
)
_WINDOW_KEYS = frozenset({"used_percent", "window_minutes", "resets_at"})


class QuotaValidationError(ValueError):
    """额度读数或输入字段不符合约束。消息保持固定，不回显原始值。"""


class QuotaState(str, Enum):
    ALLOWED = "allowed"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


def _require_aware_datetime(value: Any, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise QuotaValidationError(f"{field_name} 必须是带时区的时间")
    return value.astimezone(timezone.utc)


def _parse_aware_iso(raw: Any, *, field_name: str) -> datetime:
    if not isinstance(raw, str):
        raise QuotaValidationError(f"{field_name} 必须是 ISO 时间字符串")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise QuotaValidationError(f"{field_name} 不是合法的 ISO 时间") from None
    return _require_aware_datetime(parsed, field_name=field_name)


def _validate_used_percent(value: Any) -> float:
    # bool 是 int 的子类，必须按精确类型排除。
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise QuotaValidationError("used_percent 必须是非负有限数")
    result = float(value)
    # 避免把 -0.0 写进文件。
    return 0.0 if result == 0.0 else result


def _validate_positive_int(value: Any, *, field_name: str) -> int:
    if type(value) is not int or value <= 0:
        raise QuotaValidationError(f"{field_name} 必须是正整数")
    return value


def _is_valid_fingerprint(value: Any) -> bool:
    return isinstance(value, str) and bool(_FINGERPRINT_RE.fullmatch(value))


def account_fingerprint(email: Any) -> str:
    """把邮箱规整（去首尾空白、转小写）后取 sha256 前 16 位小写十六进制。"""
    if not isinstance(email, str):
        raise QuotaValidationError("邮箱缺失或类型不对")
    normalized = email.strip().lower()
    if not normalized:
        raise QuotaValidationError("邮箱不能为空")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class QuotaWindow:
    used_percent: float
    window_minutes: int
    resets_at: Optional[datetime]

    def __post_init__(self) -> None:
        used_percent = _validate_used_percent(self.used_percent)
        window_minutes = _validate_positive_int(
            self.window_minutes, field_name="window_minutes"
        )
        resets_at = (
            None
            if self.resets_at is None
            else _require_aware_datetime(self.resets_at, field_name="resets_at")
        )
        object.__setattr__(self, "used_percent", used_percent)
        object.__setattr__(self, "window_minutes", window_minutes)
        object.__setattr__(self, "resets_at", resets_at)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "used_percent": self.used_percent,
            "window_minutes": self.window_minutes,
            "resets_at": (
                self.resets_at.astimezone(timezone.utc).isoformat()
                if self.resets_at is not None
                else None
            ),
        }


@dataclass(frozen=True)
class QuotaReading:
    read_at: datetime
    account_fingerprint: str
    plan_type: Optional[str]
    usage_allowed: Optional[bool]
    five_hour: Optional[QuotaWindow] = None
    weekly: Optional[QuotaWindow] = None
    schema: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if type(self.schema) is not int or self.schema != SCHEMA_VERSION:
            raise QuotaValidationError("不支持的 schema 版本")
        read_at = _require_aware_datetime(self.read_at, field_name="read_at")
        if not _is_valid_fingerprint(self.account_fingerprint):
            raise QuotaValidationError("account_fingerprint 格式不对")
        if self.plan_type is not None:
            if (
                not isinstance(self.plan_type, str)
                or not self.plan_type
                or self.plan_type != self.plan_type.strip()
            ):
                raise QuotaValidationError("plan_type 必须为非空字符串或 null")
        if self.usage_allowed is not None and type(self.usage_allowed) is not bool:
            raise QuotaValidationError("usage_allowed 必须为布尔值或 null")
        if self.five_hour is not None:
            if not isinstance(self.five_hour, QuotaWindow):
                raise QuotaValidationError("five_hour 类型不对")
            if self.five_hour.window_minutes != FIVE_HOUR_MINUTES:
                raise QuotaValidationError("five_hour 窗口时长必须是 300 分钟")
        if self.weekly is not None:
            if not isinstance(self.weekly, QuotaWindow):
                raise QuotaValidationError("weekly 类型不对")
            if self.weekly.window_minutes != WEEKLY_MINUTES:
                raise QuotaValidationError("weekly 窗口时长必须是 10080 分钟")
        object.__setattr__(self, "read_at", read_at)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": self.schema,
            "read_at": self.read_at.astimezone(timezone.utc).isoformat(),
            "account_fingerprint": self.account_fingerprint,
            "plan_type": self.plan_type,
            "usage_allowed": self.usage_allowed,
            "five_hour": self.five_hour.to_dict() if self.five_hour is not None else None,
            "weekly": self.weekly.to_dict() if self.weekly is not None else None,
        }


def _reject_json_constant(_value: str) -> Any:
    raise ValueError("JSON 不允许 NaN 或 Infinity")


def _window_from_dict(raw: Any, *, expected_minutes: int) -> QuotaWindow:
    if not isinstance(raw, dict):
        raise QuotaValidationError("窗口必须是对象")
    if set(raw.keys()) != _WINDOW_KEYS:
        raise QuotaValidationError("窗口键集合不匹配")
    used_percent = _validate_used_percent(raw["used_percent"])
    window_minutes = _validate_positive_int(
        raw["window_minutes"], field_name="window_minutes"
    )
    if window_minutes != expected_minutes:
        raise QuotaValidationError("窗口时长与槽位不匹配")
    resets_raw = raw["resets_at"]
    resets_at = (
        None
        if resets_raw is None
        else _parse_aware_iso(resets_raw, field_name="resets_at")
    )
    return QuotaWindow(
        used_percent=used_percent,
        window_minutes=window_minutes,
        resets_at=resets_at,
    )


def reading_from_dict(raw: Any) -> QuotaReading:
    """严格校验磁盘 JSON 字典并还原为 QuotaReading。"""
    if not isinstance(raw, dict):
        raise QuotaValidationError("顶层必须是 JSON 对象")
    if set(raw.keys()) != _READING_KEYS:
        raise QuotaValidationError("顶层键集合不匹配")
    schema = raw["schema"]
    if type(schema) is not int or schema != SCHEMA_VERSION:
        raise QuotaValidationError("不支持的 schema 版本")
    read_at = _parse_aware_iso(raw["read_at"], field_name="read_at")
    fingerprint = raw["account_fingerprint"]
    if not _is_valid_fingerprint(fingerprint):
        raise QuotaValidationError("account_fingerprint 格式不对")
    plan_type = raw["plan_type"]
    if plan_type is not None and (
        not isinstance(plan_type, str) or not plan_type or plan_type != plan_type.strip()
    ):
        raise QuotaValidationError("plan_type 必须为非空字符串或 null")
    usage_allowed = raw["usage_allowed"]
    if usage_allowed is not None and type(usage_allowed) is not bool:
        raise QuotaValidationError("usage_allowed 必须为布尔值或 null")
    five_hour_raw = raw["five_hour"]
    five_hour = (
        None
        if five_hour_raw is None
        else _window_from_dict(five_hour_raw, expected_minutes=FIVE_HOUR_MINUTES)
    )
    weekly_raw = raw["weekly"]
    weekly = (
        None
        if weekly_raw is None
        else _window_from_dict(weekly_raw, expected_minutes=WEEKLY_MINUTES)
    )
    return QuotaReading(
        read_at=read_at,
        account_fingerprint=fingerprint,
        plan_type=plan_type,
        usage_allowed=usage_allowed,
        five_hour=five_hour,
        weekly=weekly,
        schema=schema,
    )


def _normalize_optional_plan_type(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise QuotaValidationError("planType 类型不对")
    stripped = value.strip()
    return stripped or None


def _parse_rpc_window(raw: Any) -> QuotaWindow:
    if not isinstance(raw, Mapping):
        raise QuotaValidationError("RPC 窗口必须是对象")
    if "usedPercent" not in raw or "windowDurationMins" not in raw:
        raise QuotaValidationError("RPC 窗口缺少必要字段")
    used_percent = _validate_used_percent(raw["usedPercent"])
    window_minutes = _validate_positive_int(
        raw["windowDurationMins"], field_name="windowDurationMins"
    )
    resets_raw = raw.get("resetsAt")
    if resets_raw is None:
        resets_at = None
    else:
        resets_epoch = _validate_positive_int(resets_raw, field_name="resetsAt")
        try:
            resets_at = datetime.fromtimestamp(resets_epoch, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            raise QuotaValidationError("resetsAt 超出有效时间范围") from None
    return QuotaWindow(
        used_percent=used_percent,
        window_minutes=window_minutes,
        resets_at=resets_at,
    )


def parse_rpc_reading(
    account_result: Any,
    rate_limits_result: Any,
    *,
    read_at: datetime,
) -> QuotaReading:
    """把 account/read 与 account/rateLimits/read 的结果校验并转为 QuotaReading。

    任何窗口形状不对都会让整次读数失败；只按 windowDurationMins（300 / 10080）
    识别 5 小时与一周窗口，不依赖 primary / secondary 槽位顺序。
    """
    read_at_utc = _require_aware_datetime(read_at, field_name="read_at")
    if not isinstance(account_result, Mapping):
        raise QuotaValidationError("account/read 结果必须是对象")
    account = account_result.get("account")
    if not isinstance(account, Mapping):
        raise QuotaValidationError("account 缺失或不是对象")
    account_type = account.get("type")
    if account_type is not None and not isinstance(account_type, str):
        raise QuotaValidationError("account.type 类型不对")
    fingerprint = account_fingerprint(account.get("email"))
    account_plan = _normalize_optional_plan_type(account.get("planType"))

    if not isinstance(rate_limits_result, Mapping):
        raise QuotaValidationError("account/rateLimits/read 结果必须是对象")
    usage_allowed = rate_limits_result.get("ordinaryUsageAllowed")
    if usage_allowed is not None and type(usage_allowed) is not bool:
        raise QuotaValidationError("ordinaryUsageAllowed 必须是布尔值或 null")

    # 优先取 rateLimitsByLimitId["codex"]，没有或为 null 再退回 rateLimits。
    bucket: Any = None
    by_limit_id = rate_limits_result.get("rateLimitsByLimitId")
    if by_limit_id is not None:
        if not isinstance(by_limit_id, Mapping):
            raise QuotaValidationError("rateLimitsByLimitId 必须是对象")
        if "codex" in by_limit_id and by_limit_id["codex"] is not None:
            bucket = by_limit_id["codex"]
    if bucket is None:
        bucket = rate_limits_result.get("rateLimits")
    if not isinstance(bucket, Mapping):
        raise QuotaValidationError("缺少有效的 rateLimits 对象")

    bucket_plan = _normalize_optional_plan_type(bucket.get("planType"))
    plan_type = bucket_plan if bucket_plan is not None else account_plan

    five_hour: Optional[QuotaWindow] = None
    weekly: Optional[QuotaWindow] = None
    for slot_name in ("primary", "secondary"):
        raw_window = bucket.get(slot_name)
        if raw_window is None:
            continue
        window = _parse_rpc_window(raw_window)
        if window.window_minutes == FIVE_HOUR_MINUTES:
            if five_hour is not None:
                raise QuotaValidationError("重复的 5 小时窗口")
            five_hour = window
        elif window.window_minutes == WEEKLY_MINUTES:
            if weekly is not None:
                raise QuotaValidationError("重复的周窗口")
            weekly = window
        # 其他合法时长的窗口按规则忽略。

    return QuotaReading(
        read_at=read_at_utc,
        account_fingerprint=fingerprint,
        plan_type=plan_type,
        usage_allowed=usage_allowed,
        five_hour=five_hour,
        weekly=weekly,
    )


def save_quota(path: Union[str, Path], reading: QuotaReading) -> None:
    """原子写入 0600 权限的额度读数文件（同目录临时文件 → flush → fsync → replace）。"""
    if not isinstance(reading, QuotaReading):
        raise QuotaValidationError("reading 必须是 QuotaReading")
    payload = (
        json.dumps(reading.to_dict(), sort_keys=True, allow_nan=False) + "\n"
    ).encode("utf-8")
    if len(payload) > MAX_QUOTA_FILE_BYTES:
        raise QuotaValidationError("序列化结果超过 64 KB 上限")

    target = Path(path)
    directory = target.parent
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(directory), prefix=f".{target.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), FILE_MODE)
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


def load_quota(path: Union[str, Path]) -> Optional[QuotaReading]:
    """读取并严格校验额度文件；不存在、损坏、超 64 KB 或字段不合规一律返回 None。"""
    target = Path(path)
    try:
        with open(target, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_QUOTA_FILE_BYTES:
                return None
            # 多读 1 字节防文件在 fstat 之后被放大。
            raw_bytes = handle.read(MAX_QUOTA_FILE_BYTES + 1)
    except OSError:
        return None
    if len(raw_bytes) > MAX_QUOTA_FILE_BYTES:
        return None
    try:
        text = raw_bytes.decode("utf-8")
        data = json.loads(text, parse_constant=_reject_json_constant)
        return reading_from_dict(data)
    except (UnicodeDecodeError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        # 64 KB 足够塞下几万层嵌套，较旧的 Python 解析时会抛 RecursionError。
        return None


def quota_state(
    reading: Optional[QuotaReading],
    *,
    now: datetime,
    expected_fingerprint: Optional[str],
    max_age: timedelta = DEFAULT_MAX_AGE,
) -> QuotaState:
    """根据新鲜度、账号指纹和 usage_allowed 判断额度状态。

    只认 usage_allowed，不因为百分比低或 resets_at 已过就推断成 ALLOWED。
    """
    now_utc = _require_aware_datetime(now, field_name="now")
    if not isinstance(max_age, timedelta) or max_age < timedelta(0):
        raise ValueError("max_age 必须是非负 timedelta")
    if reading is None:
        return QuotaState.UNKNOWN
    if not isinstance(reading, QuotaReading):
        return QuotaState.UNKNOWN
    if not _is_valid_fingerprint(expected_fingerprint):
        return QuotaState.UNKNOWN
    if not hmac.compare_digest(reading.account_fingerprint, expected_fingerprint):
        return QuotaState.UNKNOWN
    if reading.read_at - now_utc > MAX_FUTURE_SKEW:
        return QuotaState.UNKNOWN
    if now_utc - reading.read_at > max_age:
        return QuotaState.UNKNOWN
    if reading.usage_allowed is True:
        return QuotaState.ALLOWED
    if reading.usage_allowed is False:
        return QuotaState.BLOCKED
    return QuotaState.UNKNOWN


__all__ = [
    "DEFAULT_MAX_AGE",
    "FILE_MODE",
    "FIVE_HOUR_MINUTES",
    "MAX_FUTURE_SKEW",
    "MAX_QUOTA_FILE_BYTES",
    "SCHEMA_VERSION",
    "WEEKLY_MINUTES",
    "QuotaReading",
    "QuotaState",
    "QuotaValidationError",
    "QuotaWindow",
    "account_fingerprint",
    "load_quota",
    "parse_rpc_reading",
    "quota_state",
    "reading_from_dict",
    "save_quota",
]
