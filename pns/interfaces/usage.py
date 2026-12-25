# pns/interfaces/usage.py — 用量账本的 HTTP 边界（COST-1）
#
#     GET  /api/usage/summary?days=7
#     POST /api/usage/balance-anchor
#     POST /api/usage/failure-streak/ack
#
# 汇总是只读的（read 权限）；设余额锚点是写操作，按 authz 的默认规则要
# operate 权限，和开始 / 停止认知同一道门。
#
# CFG-1：余额按计费账户算（锚点在 usage/balance_anchors.json，账户目录是
# settings/accounts.json），每个账户只扣归属它的行。设锚点带 `account`，不带就是
# `env`（旧面板只会发这个）。汇总的顶层 `balance` 是 `env` 那一份、旧形状。
#
# 账本是运维数据：这里交出去的只有计数、token 数、估算花费、封闭枚举值和
# 我们自己的时间戳。provider 的报错原文从来没进过账本，所以这里也不可能有。
#
# 余额永远是"本地估算"：MiMo 没有余额接口，计费还有延迟（官方 FAQ），账本也
# 看不见 SDK 内部重试和超时后其实扣了钱的那些请求。正文里把这些不确定性
# 原样交出去，由界面写明，而不是在这里算成一个看起来很确定的数。
import math
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Optional, Tuple, Union

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, StrictFloat, StrictInt, StrictStr

from pns.runtime import content_registry, settings_files
from pns.runtime.account_anchors import AccountAnchorError, account_views, save_account_anchor
from pns.runtime.env_migration import AnchorsUnreadable
from pns.runtime.version_switch import read_switch
from pns.runtime.provider_settings import ENV_ACCOUNT, ProviderSettingsError, load_accounts
from pns.runtime.usage_ledger import (
    DEFAULT_BALANCE_WARN_YUAN,
    DEFAULT_FAILURE_ALERT,
    LEGACY_CARD,
    PATH_GENERATION,
    SERVING_PATHS,
    StreakAckError,
    load_streak_acks,
    save_streak_ack,
    select_top_failure_streak,
    summarize,
    validate_streak_ack,
)

from .composition import WorldControlPlane

router = APIRouter(prefix="/api/usage", tags=["usage"])

FAILURE_ALERT_ENV = "PNS_PROVIDER_FAILURE_ALERT"
BALANCE_WARN_ENV = "PNS_BALANCE_WARN_YUAN"
MAX_SUMMARY_DAYS = 90


class UsageSettingsError(ValueError):
    pass


@dataclass(frozen=True)
class UsageSettings:
    """两个告警阈值。启动时读一次；看不懂就让进程起不来，绝不悄悄回落。"""

    failure_alert: int = DEFAULT_FAILURE_ALERT
    balance_warn_yuan: float = DEFAULT_BALANCE_WARN_YUAN

    @classmethod
    def from_env(cls, env=None) -> "UsageSettings":
        env = os.environ if env is None else env
        alert_raw = (env.get(FAILURE_ALERT_ENV) or "").strip()
        warn_raw = (env.get(BALANCE_WARN_ENV) or "").strip()
        alert = DEFAULT_FAILURE_ALERT
        warn = DEFAULT_BALANCE_WARN_YUAN
        if alert_raw:
            try:
                alert = int(alert_raw)
            except ValueError as e:
                raise UsageSettingsError(f"{FAILURE_ALERT_ENV} 必须是正整数，实际是 {alert_raw!r}") from e
            if alert < 1:
                raise UsageSettingsError(f"{FAILURE_ALERT_ENV} 必须是正整数，实际是 {alert_raw!r}")
        if warn_raw:
            try:
                warn = float(warn_raw)
            except ValueError as e:
                raise UsageSettingsError(f"{BALANCE_WARN_ENV} 必须是数字，实际是 {warn_raw!r}") from e
            if not math.isfinite(warn):
                raise UsageSettingsError(f"{BALANCE_WARN_ENV} 必须是有限数，实际是 {warn_raw!r}")
        return cls(failure_alert=alert, balance_warn_yuan=warn)


def get_control_plane(request: Request) -> WorldControlPlane:
    plane = getattr(request.app.state, "world_control_plane", None)
    if plane is None:  # pragma: no cover - create_app 总会装上一个
        raise HTTPException(503, {"category": "control_plane_unavailable",
                                  "message": "本进程没有装配持久世界组装边界"})
    return plane


def get_usage_settings(request: Request) -> UsageSettings:
    settings = getattr(request.app.state, "usage_settings", None)
    return settings if isinstance(settings, UsageSettings) else UsageSettings()


def _active_cards(plane: WorldControlPlane) -> Tuple[str, str]:
    models = plane.registry().models
    return (
        models.generation.card or LEGACY_CARD,
        models.judge.card or LEGACY_CARD,
    )


def _known_world_ids(plane: WorldControlPlane) -> Optional[frozenset[str]]:
    """已知持久世界 ID（磁盘存档 + 本进程已打开）；拿不到时返回 None（保守当世界行）。"""
    try:
        known = set(plane.store.list_worlds())
        known.update(plane.service.open_world_ids())
        return frozenset(known)
    except Exception:
        return None


class BalanceAnchorRequest(BaseModel):
    # Strict：`"100"`、`true` 都不是余额。数额是账户原币种；`balance_yuan` 是旧
    # 面板的字段名，和 `balance` 只能给一个。
    account: str = ENV_ACCOUNT
    balance: Optional[Union[StrictInt, StrictFloat]] = None
    balance_yuan: Optional[Union[StrictInt, StrictFloat]] = None
    at: Optional[datetime] = None


class FailureStreakAckRequest(BaseModel):
    # Strict：`"6"`、`true` 都不是连续失败次数；path 必须是生效线路名。
    # since 和 consecutive 要么一起给（确认界面当时看到的那一段和次数），要么都不给
    # （确认此刻当前段）；path 省略时按顶层告警线确认（兼容旧前端）。
    path: Optional[StrictStr] = None
    # The card the panel showed for that line. If the active card has changed since,
    # the segment on screen is not the one that would be recorded: 409.
    card: Optional[StrictStr] = None
    since: Optional[datetime] = None
    consecutive: Optional[StrictInt] = None


@router.get("/summary")
def usage_summary(
    days: int = Query(7, ge=1, le=MAX_SUMMARY_DAYS),
    plane: WorldControlPlane = Depends(get_control_plane),
    settings: UsageSettings = Depends(get_usage_settings),
) -> Dict[str, Any]:
    """最近 `days` 个北京日的用量、连续失败段与余额估算。"""
    ledger = plane.usage_ledger
    try:
        views = account_views(ledger.root, load_accounts(content_registry.SETTINGS_DIR))
        unavailable = False
    except (AnchorsUnreadable, ProviderSettingsError):
        # 账户目录或锚点文件读不出来：用量照给，余额一个都不估（不退回"一个锚点
        # 扣全部行"），并且说出来。
        views, unavailable = {}, True
    gen_card, judge_card = _active_cards(plane)
    summary = summarize(
        ledger,
        days=days,
        accounts=views,
        switched_at=read_switch(ledger.root),
        streak_acks=load_streak_acks(ledger.root),
        generation_card=gen_card,
        judge_card=judge_card,
        known_world_ids=_known_world_ids(plane),
        alert_threshold=settings.failure_alert,
        warn_yuan=settings.balance_warn_yuan,
    )
    summary["balances_unavailable"] = unavailable
    return summary


@router.post("/balance-anchor")
def set_balance_anchor(
    payload: BalanceAnchorRequest,
    plane: WorldControlPlane = Depends(get_control_plane),
) -> Dict[str, Any]:
    """记下某个账户"控制台上看到的此刻余额"。之后的估算从这里往下扣。

    填的是余额本身，不是充了多少：欠着 0.58 再充 100，控制台显示 99.42。
    """
    ledger = plane.usage_ledger
    if (payload.balance is None) == (payload.balance_yuan is None):
        raise HTTPException(
            422, {"category": "invalid_anchor", "message": "balance 和 balance_yuan 要且只要给一个"}
        )
    amount = payload.balance if payload.balance is not None else payload.balance_yuan
    try:
        catalog = load_accounts(content_registry.SETTINGS_DIR)
    except ProviderSettingsError as e:
        raise HTTPException(
            500, {"category": "storage_error", "message": "计费账户目录读不出来"}
        ) from e
    try:
        entry = save_account_anchor(
            ledger.root, catalog.get(payload.account), amount, payload.at, ledger.now()
        )
    except AccountAnchorError as e:
        raise HTTPException(422, {"category": "invalid_anchor", "message": str(e)}) from e
    except AnchorsUnreadable as e:
        raise HTTPException(
            500, {"category": "storage_error", "message": "余额锚点文件读不出来，没有改动"}
        ) from e
    except settings_files.PublishedNotDurable as e:
        raise HTTPException(
            500, {"category": "not_durable", "message": "余额锚点已经生效，但没能确认落盘；掉电可能丢，可以再填一次"}
        ) from e
    except settings_files.SettingsWriteError as e:
        raise HTTPException(
            500, {"category": "storage_error", "message": "余额锚点写不进用量目录，没有改动"}
        ) from e
    # balance_yuan 给旧面板（它只认这个名字）。
    return {**entry, "balance_yuan": entry["balance"]}


@router.post("/failure-streak/ack")
def acknowledge_failure_streak(
    payload: Optional[FailureStreakAckRequest] = None,
    plane: WorldControlPlane = Depends(get_control_plane),
    settings: UsageSettings = Depends(get_usage_settings),
) -> Dict[str, Any]:
    """记下操作者已经看过某条线路当前这段连续失败（线路 + 卡片 + 起点 + 次数）。"""
    ledger = plane.usage_ledger
    now = ledger.now()
    requested_path: Optional[str] = None
    if payload is not None and payload.path is not None:
        if payload.path not in SERVING_PATHS:
            raise HTTPException(
                422, {"category": "invalid_streak_ack", "message": "线路必须是 generation 或 judge"}
            )
        requested_path = payload.path
        # A per-line ack names the card the panel showed. Without it the server would
        # fall back to whatever card is active now, which may not be the one on screen.
        if not payload.card:
            raise HTTPException(
                422, {"category": "invalid_streak_ack", "message": "按线确认必须带上界面显示的模型卡片"}
            )

    reported_since: Optional[datetime] = None
    reported_consecutive: Optional[int] = None
    if payload is not None and (payload.since is not None or payload.consecutive is not None):
        if payload.since is None or payload.consecutive is None:
            raise HTTPException(
                422, {"category": "invalid_streak_ack", "message": "since 和 consecutive 要么一起给，要么都不给"}
            )
        try:
            probe = validate_streak_ack(
                requested_path or PATH_GENERATION,
                LEGACY_CARD,
                payload.since,
                payload.consecutive,
                now,
            )
        except StreakAckError as e:
            raise HTTPException(422, {"category": "invalid_streak_ack", "message": str(e)}) from e
        reported_since = probe.since
        reported_consecutive = probe.consecutive

    gen_card, judge_card = _active_cards(plane)
    summary = summarize(
        ledger,
        days=1,
        streak_acks=load_streak_acks(ledger.root),
        generation_card=gen_card,
        judge_card=judge_card,
        known_world_ids=_known_world_ids(plane),
        alert_threshold=settings.failure_alert,
        warn_yuan=settings.balance_warn_yuan,
        now=now,
    )
    failure_streaks = summary["failure_streaks"]
    if requested_path is not None:
        target_path = requested_path
        current = failure_streaks[target_path]
    else:
        target_path, current = select_top_failure_streak(failure_streaks)
    target_card = gen_card if target_path == PATH_GENERATION else judge_card
    if payload is not None and payload.card is not None and payload.card != target_card:
        raise HTTPException(
            409, {"category": "stale_streak_ack", "message": "界面看到的连续失败段属于另一张模型卡片，请刷新后再确认"}
        )

    if not current["since"] or current["consecutive"] <= 0:
        if reported_since is not None:
            raise HTTPException(
                409, {"category": "stale_streak_ack", "message": "界面看到的连续失败段已过时或已恢复，请刷新后再确认"}
            )
        raise HTTPException(
            409, {"category": "no_active_streak", "message": "当前没有连续失败段，不需要确认"}
        )

    current_since = datetime.fromisoformat(current["since"])
    current_consecutive = current["consecutive"]
    if reported_since is not None and reported_consecutive is not None:
        if reported_since != current_since:
            raise HTTPException(
                409, {"category": "stale_streak_ack", "message": "界面看到的连续失败段已过时，请刷新后再确认"}
            )
        consecutive = min(reported_consecutive, current_consecutive)
    else:
        consecutive = current_consecutive

    try:
        ack = validate_streak_ack(target_path, target_card, current_since, consecutive, now)
    except StreakAckError as e:
        raise HTTPException(422, {"category": "invalid_streak_ack", "message": str(e)}) from e

    try:
        save_streak_ack(ledger.root, ack)
    except OSError as e:
        raise HTTPException(
            500, {"category": "storage_error", "message": "失败确认写不进用量目录，没有改动"}
        ) from e
    return ack.to_dict()
