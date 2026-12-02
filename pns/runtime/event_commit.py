# pns/runtime/event_commit.py — 事件提交边界
#
# 这是运行时里唯一一处"接受一个事件并让它改变世界"的地方。所有想改
# WorldState 的路径都必须经过这里，不存在绕开事件直接改状态的第二条路。
#
# 提交分成两个阶段，顺序是刻意的：
#
#   阶段一  只校验，不改任何状态（引用完整性 + 能不能追加）
#   阶段二  只改状态（应用状态效果 → 追加事件），出任何岔子整体回滚
#
# 于是"世界改了但事件没记下"和"事件记下了但世界没改"都不可能发生。
#
# 另一条边界同样重要：只有被接受的结果才走到这里。生成失败、判分失败、
# 漂移记录写盘失败的候选输出留在审计/错误历史里，永远不进世界历史。
from dataclasses import replace
from functools import lru_cache
from itertools import permutations
from typing import Dict, Optional, Set, Tuple
import unicodedata

from pns.models.channel import ChannelKind
from pns.models.content_ledger import content_fingerprint
from pns.models.event import (
    AUTHORITY_EVENT_TYPES,
    MOVE_ORIGIN_KEY,
    PICSHARE_EVENT_TYPES,
    Event,
    EventScope,
    EventType,
    new_event_id,
)
from pns.models.event_store import EventStore
from pns.models.frozen import thaw_json_value
from pns.models.location import access_admits
from pns.models.observation import Observation
from pns.models.picshare import (
    DEFAULT_BROWSE_COOLDOWN,
    DEFAULT_POST_COOLDOWN,
    DEFAULT_REPLY_COOLDOWN,
    MAX_PICSHARE_POST_SEQ,
    PICSHARE_INTERACTION_WINDOW,
    PicshareError,
    PicsharePost,
    SocialAccount,
    format_picshare_post_id,
    strict_json_equal,
)
from pns.models.picshare_pack import (
    PicshareAccountCatalog,
    load_picshare_accounts,
    pseudonymous_follow_forbidden,
    pseudonymous_reply_forbidden,
)


@lru_cache(maxsize=1)
def _default_picshare_catalog() -> Optional[PicshareAccountCatalog]:
    try:
        return load_picshare_accounts()
    except Exception:
        return None
from pns.models.session import SessionState, Turn
from pns.models.world_state import ActivityKind, Availability, WorldState
from pns.runtime.exposure import evaluate_event_exposure, observations_for
from pns.runtime.formal_world import grants_fingerprint, rhythm_fingerprint, rhythm_subject
from pns.runtime.world2_baseline import BaselineError, check_baseline_at_commit
from pns.runtime.world2_seed import SeedError, activation_from_seed
from pns.world.extension import ExtensionError, extended_graph, graph_fingerprint
from pns.world.grants import (
    CharacterGrants,
    GrantError,
    decode_grants,
    grants_in_world,
    install_grants,
    validate_grants_against,
)
from pns.world.rhythm import DailyRhythm, RhythmError, decode_rhythm
from pns.world.routing import plan_route


class EventCommitError(ValueError):
    """事件无法在这个世界里被提交（引用不存在、缺少可应用的状态效果等）。"""


# ── 阶段一：校验 ────────────────────────────────────────────────────────
def validate_against_world(
    world: WorldState, event: Event, *, check_live_registry: bool = True
) -> None:
    """事件里的每个标识符都必须在这个世界里真实存在。

    Event 自己只能校验形状（scope 必填字段、类型必填字段）；它不认识具体
    世界，所以"这个角色/地点/频道到底存不存在"只能在这里判。
    """
    if not isinstance(world, WorldState):
        raise EventCommitError("提交事件前必须先绑定权威 WorldState")
    if not isinstance(event, Event):
        raise EventCommitError("只能提交 Event")

    known = set(world.known_characters())
    references = list(event.participants)
    if event.actor_id is not None:
        references.append(event.actor_id)
    for character_id in references:
        if character_id not in known:
            raise EventCommitError(
                f"事件 '{event.event_id}' 引用了世界里不存在的角色: {character_id}"
            )

    if event.location_id is not None and not world.locations.has(event.location_id):
        raise EventCommitError(
            f"事件 '{event.event_id}' 引用了未知的 location_id: {event.location_id}"
        )
    if event.channel_id is not None and not world.channels.has(event.channel_id):
        raise EventCommitError(
            f"事件 '{event.event_id}' 引用了未知的 channel_id: {event.channel_id}"
        )

    if event.occurred_at != world.clock:
        raise EventCommitError(
            f"事件 '{event.event_id}' 的时间 {event.occurred_at.isoformat()} "
            f"与当前世界时钟 {world.clock.isoformat()} 不一致"
        )

    # 授权在事实判断之前：一个无权进入/加入的角色，不管此刻在不在那里，都不能
    # 靠一条事件把自己放进去。授予来自世界的静态结构（见 WorldState.may_enter /
    # may_join），调用方是谁、为什么想去都不影响答案（Articles VIII–IX）。
    if event.type is EventType.PRESENCE_JOINED_CHANNEL and not world.may_join(
        event.actor_id, event.channel_id
    ):
        raise EventCommitError(
            f"角色 '{event.actor_id}' 不是频道 '{event.channel_id}' 的成员，不能加入"
        )
    if event.type is EventType.CHARACTER_LOCATION_CHANGED and not world.may_enter(
        event.actor_id, event.location_id
    ):
        raise EventCommitError(
            f"角色 '{event.actor_id}' 没有进入 '{event.location_id}' 的授予"
        )
    if event.type is EventType.PRESENCE_JOINED_CHANNEL and world.is_in_channel(
        event.actor_id, event.channel_id
    ):
        raise EventCommitError(
            f"角色 '{event.actor_id}' 已经在频道 '{event.channel_id}' 中"
        )
    if event.type is EventType.PRESENCE_LEFT_CHANNEL and not world.is_in_channel(
        event.actor_id, event.channel_id
    ):
        raise EventCommitError(
            f"角色 '{event.actor_id}' 不在频道 '{event.channel_id}' 中，不能离开"
        )
    if (
        event.type is EventType.CHARACTER_LOCATION_CHANGED
        and world.location_of(event.actor_id) == event.location_id
    ):
        raise EventCommitError(
            f"角色 '{event.actor_id}' 已经位于 '{event.location_id}'"
        )
    if (
        event.type is EventType.CHARACTER_LOCATION_CHANGED
        and MOVE_ORIGIN_KEY in event.payload
        and event.payload[MOVE_ORIGIN_KEY] != world.location_of(event.actor_id)
    ):
        # 出发地决定谁感知得到"ta 离开了"，写错就是把离开告诉一屋子不相干的人。
        raise EventCommitError(
            f"事件 '{event.event_id}' 声明的出发地 "
            f"{event.payload[MOVE_ORIGIN_KEY]!r} 不是角色 '{event.actor_id}' 现在所在的 "
            f"{world.location_of(event.actor_id)!r}"
        )
    if event.type in _SPEECH_TYPES:
        _require_complete_occupancy(world, event)
    if event.type is EventType.CHARACTER_ACTIVITY_CHANGED:
        try:
            activity = ActivityKind(event.payload["activity"])
        except (KeyError, ValueError):
            raise EventCommitError(
                f"事件 '{event.event_id}' 引用了未知的角色活动"
            ) from None
        if world.activity_of(event.actor_id).kind is activity:
            raise EventCommitError(
                f"角色 '{event.actor_id}' 已经处于活动 '{activity.value}'"
            )
    if event.type is EventType.WORLD_LOCATIONS_EXTENDED:
        _extension_of(world, event)
    if event.type is EventType.WORLD_RESIDENT_ADMITTED:
        _admission_of(world, event)
    if event.type is EventType.WORLD_GRANTS_EXTENDED:
        _grants_extension_of(world, event)
    if event.type is EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED:
        _social_accounts_extension_of(
            world, event, check_live_registry=check_live_registry
        )
    if event.type in PICSHARE_EVENT_TYPES:
        _validate_picshare_event(
            world, event, check_live_registry=check_live_registry
        )


# ── WORLD-2 的三种权威操作 ──────────────────────────────────────────────
#
# 校验与应用都从 payload 重新推导同一份结果（新图 / 作息与授予），所以"校验过的"
# 和"生效的"不可能是两样东西。这里只判"这一笔对这个世界是否成立"；入住窗口、
# 室友是否都睡着、前身扫描、账本与排期由维护入口在闸门内另行判定。
def _extension_of(world: WorldState, event: Event):
    payload = event.payload
    if payload["graph_before"] != graph_fingerprint(world.locations):
        raise EventCommitError("地点扩展的 graph_before 与世界当前的地点图不符")
    try:
        graph = extended_graph(
            world.locations, payload["locations"], payload["append_connections"]
        )
    except ExtensionError as e:
        raise EventCommitError(f"地点扩展不成立：{e}") from None
    if payload["graph_after"] != graph_fingerprint(graph):
        raise EventCommitError("地点扩展的 graph_after 与扩展结果不符")
    new_ids = set(graph.ids()) - set(world.locations.ids())
    for character_id, grants in world.location_grants.items():
        if new_ids & set(grants):
            raise EventCommitError(
                f"已有角色 '{character_id}' 持有新地点的授予：扩展不能改变已有居民的可进入范围"
            )
    return graph


def _grants_extension_of(world: WorldState, event: Event) -> Dict[str, CharacterGrants]:
    """追加授予（SCHOOL-3）：给已有居民多几个能进的地点，只增不改。返回每人追加后的完整授予。

    逐条拒绝的都是"这一笔会改掉已有东西"的情形：换身份、删授予、给新人入住、
    改变去旧地方的路线。整笔成立才应用 —— 任何一条不成立，什么都不装。
    """
    payload = event.payload
    additions = payload["grants"]
    fingerprints = payload["fingerprints"]
    if not hasattr(additions, "keys") or not additions:
        raise EventCommitError("追加授予的 grants 必须是非空的 角色 → 地点列表")
    if not hasattr(fingerprints, "keys") or set(fingerprints) != set(additions):
        raise EventCommitError("追加授予的 fingerprints 必须正好覆盖 grants 里的角色")
    known = set(world.known_characters())
    results: Dict[str, CharacterGrants] = {}
    for character_id in sorted(additions):
        if character_id not in known or character_id not in world.location_grants:
            raise EventCommitError(
                f"'{character_id}' 不是已有居民：追加授予不能替首次入住"
            )
        before = grants_in_world(world, character_id)
        roles = dict(before.locations)
        entries = additions[character_id]
        if isinstance(entries, (str, bytes)) or not isinstance(entries, (list, tuple)) or not entries:
            raise EventCommitError(f"'{character_id}' 的追加授予必须是非空列表")
        for entry in entries:
            if (
                not isinstance(entry, (list, tuple))
                or len(entry) != 2
                or not all(isinstance(item, str) and item for item in entry)
            ):
                raise EventCommitError("追加授予的每一项必须是 [location_id, role]")
            location_id, role = entry
            if location_id in roles:
                # 世界里原有的，或者这一笔里写了两次：两种都不是"追加"。
                raise EventCommitError(
                    f"'{character_id}' 已经有（或这一笔里重复写了）'{location_id}' 的授予："
                    "追加授予不换身份、不重复"
                )
            if not world.locations.has(location_id):
                raise EventCommitError(f"追加授予引用了这个世界里没有的地点：{location_id!r}")
            access = world.locations.get(location_id).access
            if access.get("public") is True:
                raise EventCommitError(f"'{location_id}' 是公开地点，不需要授予")
            if not access_admits(access, role):
                raise EventCommitError(f"'{location_id}' 不接受身份 {role!r}")
            roles[location_id] = role
        after = CharacterGrants(
            character_id=character_id,
            locations=tuple(sorted(roles.items())),
            channels=before.channels,
        )
        expected = {"before": grants_fingerprint(before), "after": grants_fingerprint(after)}
        stated = fingerprints[character_id]
        if not hasattr(stated, "keys") or dict(stated) != expected:
            raise EventCommitError(f"'{character_id}' 的追加授予指纹与世界当前授予 / 追加结果不符")
        _require_routes_unchanged(world, character_id, before, after)
        results[character_id] = after
    return results


def _require_routes_unchanged(world: WorldState, character_id: str, before, after) -> None:
    """追加前能进的地点两两之间的路线，追加后逐对不变。

    这是本操作的产品限制，不是"只增权限"的必然推论：一条授予出去的走廊可以正当地
    让旧路线变短，那种追加要另审（SCHOOL-3 设计 §4.2 第 5 条）。
    """
    graph = world.locations
    old_roles, new_roles = before.location_roles(), after.location_roles()

    def old(location_id):
        return access_admits(graph.get(location_id).access, old_roles.get(location_id))

    def new(location_id):
        return access_admits(graph.get(location_id).access, new_roles.get(location_id))

    reachable = sorted(lid for lid in graph.ids() if old(lid))
    for a, b in permutations(reachable, 2):
        if plan_route(graph, new, a, b) != plan_route(graph, old, a, b):
            raise EventCommitError(
                f"给 '{character_id}' 的追加授予改变了 '{a}' → '{b}' 的路线"
            )


def _admission_of(world: WorldState, event: Event) -> Tuple[DailyRhythm, CharacterGrants]:
    payload = event.payload
    character_id = payload["character_id"]
    if not isinstance(character_id, str) or not character_id:
        raise EventCommitError("入住的 character_id 必须是非空字符串")
    if (
        character_id in world.known_characters()
        or character_id in world.location_grants
        or character_id in world.channel_grants
    ):
        raise EventCommitError(f"世界里已经有 '{character_id}' 的记录，不能首次入住")
    try:
        rhythm = decode_rhythm(payload["rhythm"], character_id=character_id)
        grants = decode_grants(payload["grants"], character_id=character_id)
        validate_grants_against(grants, world.locations, world.channels)
    except (RhythmError, GrantError) as e:
        raise EventCommitError(f"入住的作息或授予不成立：{e}") from None
    fingerprints = payload["fingerprints"]
    expected = {"rhythm": rhythm_fingerprint(rhythm), "grants": grants_fingerprint(grants)}
    if not hasattr(fingerprints, "keys") or dict(fingerprints) != expected:
        raise EventCommitError("入住 payload 的指纹与其中的作息 / 授予不符")

    location_id = payload["location_id"]
    if not isinstance(location_id, str) or not world.locations.has(location_id):
        raise EventCommitError(f"入住地点不存在：{location_id!r}")
    if not access_admits(
        world.locations.get(location_id).access, grants.location_roles().get(location_id)
    ):
        raise EventCommitError(f"'{character_id}' 的授予不允许她出现在 '{location_id}'")
    try:
        activity = ActivityKind(payload["activity"])
    except ValueError:
        raise EventCommitError(f"入住活动未知：{payload['activity']!r}") from None
    channel_id = payload["channel_id"]
    if channel_id is not None and (
        not isinstance(channel_id, str)
        or not world.channels.has(channel_id)
        or channel_id not in grants.channels
    ):
        raise EventCommitError(f"入住频道不成立：{channel_id!r}")

    # 初始状态必须就是作息表此刻那一段：入住不是一次"临时安排"。
    segment = rhythm.segment_at(event.occurred_at)
    if (segment.location_id, segment.activity, segment.channel_id) != (
        location_id,
        activity,
        channel_id,
    ):
        raise EventCommitError("入住的地点 / 活动 / 频道与她此刻的作息段不一致")

    roommates = payload["roommates"]
    if (
        not isinstance(roommates, (list, tuple))
        or not all(isinstance(item, str) and item for item in roommates)
        or len(set(roommates)) != len(roommates)
        or character_id in roommates
    ):
        raise EventCommitError("入住的 roommates 必须是不含本人、不重复的角色 id 列表")
    try:
        activation_from_seed(
            payload["seed"], character_id=character_id, admitted_at=event.occurred_at
        )
    except SeedError as e:
        raise EventCommitError(f"入住的排期种子不成立：{e}") from None
    return rhythm, grants



_PICSHARE_BROWSE_ALLOWED_ACTIVITIES = frozenset(
    {
        ActivityKind.IDLE,
        ActivityKind.EATING,
        ActivityKind.COMMUTING,
        ActivityKind.ONLINE_CHATTING,
    }
)


def social_state_fingerprint(
    accounts: Dict[str, SocialAccount],
    grants: Dict[str, Set[str]],
    follows: Dict[str, Set[str]],
) -> str:
    """社交账号、授予与关注集合的稳定指纹（供 world.social_accounts_extended 核验）。"""
    return content_fingerprint(
        {
            "accounts": {aid: accounts[aid].to_dict() for aid in sorted(accounts)},
            "grants": {cid: sorted(aids) for cid, aids in sorted(grants.items()) if aids},
            "follows": {cid: sorted(aids) for cid, aids in sorted(follows.items()) if aids},
        }
    )


def _forbidden_pseudonymous_tokens(
    known_characters: Set[str], *, check_live_registry: bool = True
) -> Set[str]:
    """收集所有住民的 ID、中日文名与别名（排除原作公开网名 'k'），用于匿名号防泄漏检查。

    提交期（check_live_registry=True）读取活动内容注册表且 fail-closed：注册表不可用时
    直接拒绝提交匿名账号，绝不静默降级。
    历史重放期（check_live_registry=False）只用世界内不可变的 character_id，避免未来
    内容包新增别名破坏既有合法存档的确定性重放。
    """
    tokens: Set[str] = {
        unicodedata.normalize("NFKC", cid).strip().lower()
        for cid in known_characters
        if cid
    }
    if check_live_registry:
        try:
            from pns.runtime.reload import BOUNDARY

            registry = BOUNDARY.active()
        except Exception as e:
            raise EventCommitError(
                f"无法加载活动内容注册表以核验匿名账号防泄漏规则：{e}"
            ) from None
        if registry is None:
            raise EventCommitError("活动内容注册表为空，拒绝提交匿名账号")
        for cid in sorted(known_characters):
            if not registry.has_character(cid):
                raise EventCommitError(
                    f"活动内容注册表缺少现有住民 '{cid}' 的资料，拒绝提交匿名账号"
                )
            meta = registry.character_metadata(cid) or {}
            for key in ("name", "name_jp"):
                val = meta.get(key)
                if isinstance(val, str) and val.strip():
                    tokens.add(unicodedata.normalize("NFKC", val).strip().lower())
            aliases = meta.get("aliases") or ()
            if isinstance(aliases, (list, tuple, set)):
                for alias in aliases:
                    if isinstance(alias, str) and alias.strip():
                        tokens.add(unicodedata.normalize("NFKC", alias).strip().lower())
    tokens.discard("k")
    return tokens


def _social_accounts_extension_of(
    world: WorldState, event: Event, *, check_live_registry: bool = True
) -> Tuple[Dict[str, SocialAccount], Dict[str, Set[str]], Dict[str, Set[str]]]:
    """校验 world.social_accounts_extended：只增不改地扩展社交账号、授予与初始关注。"""
    payload = event.payload
    raw_accounts = payload["accounts"]
    raw_grants = payload["grants"]
    raw_follows = payload["follows"]
    fingerprints = payload["fingerprints"]

    if isinstance(raw_accounts, (str, bytes)) or not isinstance(raw_accounts, (list, tuple)):
        raise EventCommitError("social_accounts_extended 的 accounts 必须是列表")
    if not hasattr(raw_grants, "keys") or not hasattr(raw_follows, "keys"):
        raise EventCommitError("social_accounts_extended 的 grants 与 follows 必须是字典")

    known = set(world.known_characters())
    forbidden_tokens: Optional[Set[str]] = None
    new_accounts: Dict[str, SocialAccount] = {}
    for item in raw_accounts:
        try:
            account = SocialAccount.from_dict(item)
        except PicshareError as e:
            raise EventCommitError(f"社交账号定义不合法：{e}") from None
        if account.account_id in world.social_accounts or account.account_id in new_accounts:
            raise EventCommitError(
                f"社交账号 '{account.account_id}' 已存在（或本笔重复）：扩展只增不改"
            )
        if account.identity_link == "pseudonymous":
            if forbidden_tokens is None:
                forbidden_tokens = _forbidden_pseudonymous_tokens(
                    known, check_live_registry=check_live_registry
                )
            aid_lower = unicodedata.normalize("NFKC", account.account_id).strip().lower()
            handle_lower = unicodedata.normalize("NFKC", account.display_handle).strip().lower()
            for token in sorted(forbidden_tokens):
                if token in aid_lower or (
                    handle_lower != "k" and token in handle_lower
                ):
                    raise EventCommitError(
                        f"匿名账号 '{account.account_id}' / '{account.display_handle}' "
                        f"不得包含住民标识或姓名 '{token}'"
                    )
        new_accounts[account.account_id] = account

    all_accounts = {**world.social_accounts, **new_accounts}
    new_grants: Dict[str, Set[str]] = {}
    for character_id in sorted(raw_grants):
        if character_id not in known:
            raise EventCommitError(f"社交账号授予引用了未知角色: {character_id!r}")
        entries = raw_grants[character_id]
        if isinstance(entries, (str, bytes)) or not isinstance(entries, (list, tuple)):
            raise EventCommitError(f"'{character_id}' 的社交账号授予必须是列表")
        existing = world.social_account_grants.get(character_id, set())
        added: Set[str] = set()
        for account_id in entries:
            if not isinstance(account_id, str) or account_id not in all_accounts:
                raise EventCommitError(
                    f"'{character_id}' 的社交账号授予引用了未知账号: {account_id!r}"
                )
            if account_id in existing or account_id in added:
                raise EventCommitError(
                    f"'{character_id}' 已有（或重复写了）账号 '{account_id}' 的授予：只增不改"
                )
            added.add(account_id)
        if added:
            new_grants[character_id] = added

    after_grants = {cid: set(aids) for cid, aids in world.social_account_grants.items()}
    for cid, aids in new_grants.items():
        after_grants.setdefault(cid, set()).update(aids)

    new_follows: Dict[str, Set[str]] = {}
    for character_id in sorted(raw_follows):
        if character_id not in known:
            raise EventCommitError(f"初始关注引用了未知角色: {character_id!r}")
        entries = raw_follows[character_id]
        if isinstance(entries, (str, bytes)) or not isinstance(entries, (list, tuple)):
            raise EventCommitError(f"'{character_id}' 的初始关注必须是列表")
        existing = world.picshare.follows.get(character_id, set())
        added_f: Set[str] = set()
        for account_id in entries:
            if not isinstance(account_id, str) or account_id not in all_accounts:
                raise EventCommitError(
                    f"'{character_id}' 的初始关注引用了未知账号: {account_id!r}"
                )
            if account_id in existing or account_id in added_f:
                raise EventCommitError(
                    f"'{character_id}' 已关注（或重复写了）账号 '{account_id}'：只增不改"
                )
            reason = pseudonymous_follow_forbidden(
                all_accounts, after_grants, character_id, account_id
            )
            if reason is not None:
                raise EventCommitError(reason)
            added_f.add(account_id)
        if added_f:
            new_follows[character_id] = added_f

    if not new_accounts and not new_grants and not new_follows:
        raise EventCommitError("social_accounts_extended 必须至少新增一条账号、授予或关注")

    before_fp = social_state_fingerprint(
        world.social_accounts, world.social_account_grants, world.picshare.follows
    )
    after_follows = {cid: set(aids) for cid, aids in world.picshare.follows.items()}
    for cid, aids in new_follows.items():
        after_follows.setdefault(cid, set()).update(aids)
    # 双向闭环校验：无论先授予后关注还是先关注后授予，合并后都不得存在违规匿名关注。
    for follower_id, followed_ids in after_follows.items():
        for account_id in followed_ids:
            reason = pseudonymous_follow_forbidden(
                all_accounts, after_grants, follower_id, account_id
            )
            if reason is not None:
                raise EventCommitError(reason)
    after_fp = social_state_fingerprint(all_accounts, after_grants, after_follows)

    expected = {"before": before_fp, "after": after_fp}
    if not hasattr(fingerprints, "keys") or dict(fingerprints) != expected:
        raise EventCommitError("social_accounts_extended 的 fingerprints 与实际前后状态不符")
    return new_accounts, new_grants, new_follows


def _validate_picshare_event(
    world: WorldState, event: Event, *, check_live_registry: bool = True
) -> None:
    """校验四类 picshare.* 事件对当前世界状态的合法性与确定性。"""
    actor = event.actor_id
    if world.availability_of(actor) is Availability.ASLEEP:
        raise EventCommitError(f"角色 '{actor}' 正在睡觉，不能执行 {event.type.value}")

    if event.type is EventType.PICSHARE_BROWSED:
        activity = world.activity_of(actor).kind
        if activity not in _PICSHARE_BROWSE_ALLOWED_ACTIVITIES:
            raise EventCommitError(
                f"角色 '{actor}' 当前活动为 '{activity.value}'，不允许刷 Picshare"
            )
        last_browsed = world.picshare.last_browsed_at.get(actor)
        if last_browsed is not None and (event.occurred_at - last_browsed) < DEFAULT_BROWSE_COOLDOWN:
            raise EventCommitError(f"角色 '{actor}' 刷 Picshare 仍在冷却期内")
        expected_seen, expected_own = world.picshare.compute_browse_payload(
            actor, event.occurred_at, world.social_accounts
        )
        if not expected_seen and not expected_own:
            raise EventCommitError(f"角色 '{actor}' 当前没有可刷到的 Picshare 动态或未读互动")
        actual = thaw_json_value(event.payload)
        expected = {"seen_posts": expected_seen, "own_updates": expected_own}
        if not strict_json_equal(actual, expected):
            raise EventCommitError(
                f"picshare.browsed 事件 '{event.event_id}' 的 payload 与事件前世界确定性重算结果不一致"
            )
        return

    if world.picshare.next_seq >= MAX_PICSHARE_POST_SEQ:
        raise EventCommitError(
            f"Picshare 序号已达上限 {MAX_PICSHARE_POST_SEQ}，拒绝继续分配"
        )

    if event.type is EventType.PICSHARE_POSTED:
        expected_post_id = format_picshare_post_id(world.picshare.next_seq + 1)
        if event.payload["post_id"] != expected_post_id:
            raise EventCommitError(
                f"picshare.posted 的 post_id 必须是 {expected_post_id!r}，"
                f"收到 {event.payload['post_id']!r}"
            )
        account_id = event.payload["account_id"]
        if not world.may_post_to_account(actor, account_id):
            raise EventCommitError(
                f"角色 '{actor}' 没有使用账号 '{account_id}' 发帖的授予"
            )
        last_post = world.picshare.last_post_at.get(actor)
        if last_post is not None and (event.occurred_at - last_post) < DEFAULT_POST_COOLDOWN:
            raise EventCommitError(f"角色 '{actor}' 发 Picshare 主帖仍在冷却期内")
        if check_live_registry:
            try:
                catalog = load_picshare_accounts()
            except Exception as e:
                raise EventCommitError(
                    f"无法加载 Picshare 账号内容包以核验发帖频率上限：{e}"
                ) from None
            if catalog.post_cap_exceeded(
                world.picshare, actor, account_id, event.occurred_at
            ):
                raise EventCommitError(
                    f"角色 '{actor}' 在账号 '{account_id}' 的发帖频率已达滑动窗口上限"
                )
        return

    if event.type is EventType.PICSHARE_REPLIED:
        expected_post_id = format_picshare_post_id(world.picshare.next_seq + 1)
        if event.payload["post_id"] != expected_post_id:
            raise EventCommitError(
                f"picshare.replied 的 post_id 必须是 {expected_post_id!r}，"
                f"收到 {event.payload['post_id']!r}"
            )
        account_id = event.payload["account_id"]
        if not world.may_post_to_account(actor, account_id):
            raise EventCommitError(
                f"角色 '{actor}' 没有使用账号 '{account_id}' 回复的授予"
            )
        reply_to = event.payload["reply_to_post_id"]
        if reply_to not in world.picshare.posts:
            raise EventCommitError(f"picshare.replied 引用了不存在的父帖: {reply_to!r}")
        parent_post = world.picshare.posts[reply_to]
        isolation_reason = pseudonymous_reply_forbidden(
            world.social_accounts,
            world.social_account_grants,
            actor,
            account_id,
            parent_post.account_id,
        )
        if isolation_reason is not None:
            raise EventCommitError(isolation_reason)
        if reply_to not in world.picshare.interactable_post_ids(actor, event.occurred_at):
            raise EventCommitError(
                f"角色 '{actor}' 尚未看过帖子 '{reply_to}'（或已过期），不能回复"
            )
        last_reply = world.picshare.last_reply_at.get(actor)
        if last_reply is not None and (event.occurred_at - last_reply) < DEFAULT_REPLY_COOLDOWN:
            raise EventCommitError(f"角色 '{actor}' 回复 Picshare 仍在冷却期内")
        return

    if event.type is EventType.PICSHARE_LIKED:
        target_post_id = event.payload["target_post_id"]
        if target_post_id not in world.picshare.posts:
            raise EventCommitError(f"picshare.liked 引用了不存在的帖子: {target_post_id!r}")
        if target_post_id not in world.picshare.interactable_post_ids(actor, event.occurred_at):
            raise EventCommitError(
                f"角色 '{actor}' 尚未看过帖子 '{target_post_id}'（或已过期），不能点赞"
            )
        if world.picshare.has_liked(actor, target_post_id):
            raise EventCommitError(f"角色 '{actor}' 已经赞过帖子 '{target_post_id}'")


_SPEECH_TYPES = (EventType.DIALOGUE_SPOKEN, EventType.MESSAGE_SENT)

# 世界元数据里的键：这个世界从第几条事件（含）起，台词的在场名单受下面这条核对。
# 在它之前提交的台词没经过核对，名单只能当"记录里写的人"，证明不了完整。
SPEECH_OCCUPANCY_CHECKED_FROM = "speech_occupancy_checked_from"


def _require_complete_occupancy(world: WorldState, event: Event) -> None:
    """地点档、频道档的台词，participants 必须恰好是提交这一刻在那里的人。

    这两档的 participants 被读作"说这句话时谁在场 / 谁在线"（世界页的独自 /
    当面 / 线上就靠它）。只要说话人在名单里并不能证明名单是全的：漏掉一个
    同处者，"当面"就成了"独自"。所以在提交边界按权威状态逐人核对，多一个、
    少一个都拒绝；说话人自己也必须真的在那个地点 / 频道里。其他档（private、
    participant）的 participants 是被点名者，不是在场快照，这里不管。
    """
    if event.scope is EventScope.LOCATION:
        if event.channel_id is not None:
            raise EventCommitError(
                f"地点档的台词 '{event.event_id}' 不能同时挂在频道上"
            )
        present = set(world.characters_at(event.location_id))
        where = f"地点 '{event.location_id}'"
    elif event.scope is EventScope.CHANNEL:
        present = set(world.channel_participants(event.channel_id))
        where = f"频道 '{event.channel_id}'"
    else:
        return
    if event.actor_id not in present:
        raise EventCommitError(
            f"台词 '{event.event_id}' 的说话人 '{event.actor_id}' 此刻不在{where}"
        )
    if set(event.participants) != present:
        raise EventCommitError(
            f"台词 '{event.event_id}' 的 participants 必须恰好是此刻在{where}的人"
            f"（{sorted(present)}），收到 {sorted(event.participants)}"
        )

# ── 阶段二：状态效果 ────────────────────────────────────────────────────
#
# 发言类事件刻意没有状态效果：说话是一次"发生"，不是一次世界状态变更。
# 事件不必改状态才算事件 —— 它记录的是发生本身。
def _apply_nothing(world: WorldState, event: Event) -> None:
    return


def _apply_joined_channel(world: WorldState, event: Event) -> None:
    world.join_channel(event.actor_id, event.channel_id)


def _apply_left_channel(world: WorldState, event: Event) -> None:
    world.leave_channel(event.actor_id, event.channel_id)


def _apply_time_advanced(world: WorldState, event: Event) -> None:
    world.advance_time(int(event.payload["minutes"]))


def _apply_location_changed(world: WorldState, event: Event) -> None:
    world.place_character(event.actor_id, event.location_id)


def _apply_activity_changed(world: WorldState, event: Event) -> None:
    world.set_activity(event.actor_id, event.payload["activity"])


def _apply_locations_extended(world: WorldState, event: Event) -> None:
    world._replace_locations(_extension_of(world, event))


def _apply_grants_extended(world: WorldState, event: Event) -> None:
    for character_id, grants in _grants_extension_of(world, event).items():
        install_grants(world, grants)


def _apply_resident_admitted(world: WorldState, event: Event) -> None:
    # 顺序固定：先装授予（放置要靠它），再放置、设活动、入频道。
    _, grants = _admission_of(world, event)
    character_id = event.payload["character_id"]
    install_grants(world, grants)
    world.place_character(character_id, event.payload["location_id"])
    world.set_activity(character_id, event.payload["activity"])
    if event.payload["channel_id"] is not None:
        world.join_channel(character_id, event.payload["channel_id"])


def _apply_social_accounts_extended(
    world: WorldState, event: Event, *, check_live_registry: bool = True
) -> None:
    accounts, grants, follows = _social_accounts_extension_of(
        world, event, check_live_registry=check_live_registry
    )
    world._install_social_accounts(accounts, grants, follows)


def _apply_picshare_posted(world: WorldState, event: Event) -> None:
    world._check_writable()
    post_seq = world.picshare.next_seq + 1
    world.picshare.next_seq = post_seq
    post = PicsharePost(
        post_id=event.payload["post_id"],
        post_seq=post_seq,
        account_id=event.payload["account_id"],
        author_character_id=event.actor_id,
        source_event_id=event.event_id,
        text=event.payload["text"],
        created_at=event.occurred_at,
        title=event.payload.get("title"),
    )
    world.picshare.posts[post.post_id] = post
    world.picshare.last_post_at[event.actor_id] = event.occurred_at


def _apply_picshare_replied(world: WorldState, event: Event) -> None:
    world._check_writable()
    post_seq = world.picshare.next_seq + 1
    world.picshare.next_seq = post_seq
    reply_to = event.payload["reply_to_post_id"]
    parent = world.picshare.posts[reply_to]
    reply = PicsharePost(
        post_id=event.payload["post_id"],
        post_seq=post_seq,
        account_id=event.payload["account_id"],
        author_character_id=event.actor_id,
        source_event_id=event.event_id,
        text=event.payload["text"],
        created_at=event.occurred_at,
        reply_to_post_id=reply_to,
    )
    world.picshare.posts[reply.post_id] = reply
    world.picshare.posts[reply_to] = replace(parent, reply_count=parent.reply_count + 1)
    if (
        event.actor_id != parent.author_character_id
        and (event.occurred_at - parent.created_at) <= PICSHARE_INTERACTION_WINDOW
    ):
        pending = world.picshare.pending_own_replies.setdefault(
            parent.author_character_id, []
        )
        if reply.post_id not in pending:
            pending.append(reply.post_id)
    world.picshare.last_reply_at[event.actor_id] = event.occurred_at


def _apply_picshare_liked(world: WorldState, event: Event) -> None:
    world._check_writable()
    world.picshare.next_seq += 1
    target_id = event.payload["target_post_id"]
    post = world.picshare.posts[target_id]
    world.picshare.likes.setdefault(target_id, set()).add(event.actor_id)
    in_window = (
        event.actor_id != post.author_character_id
        and (event.occurred_at - post.created_at) <= PICSHARE_INTERACTION_WINDOW
    )
    world.picshare.posts[target_id] = replace(
        post,
        like_count=post.like_count + 1,
        notifiable_like_count=post.notifiable_like_count + (1 if in_window else 0),
    )


def _apply_picshare_browsed(world: WorldState, event: Event) -> None:
    world._check_writable()
    reader = event.actor_id
    now = event.occurred_at
    world.picshare.prune_expired_seen(reader, now)
    seen_posts = event.payload["seen_posts"]
    if seen_posts:
        seen_map = world.picshare.seen_post_ids.setdefault(reader, {})
        for item in seen_posts:
            seen_map[item["post_id"]] = now
    own_updates = event.payload["own_updates"]
    if own_updates:
        pending = world.picshare.pending_own_replies.get(reader)
        seen_replies = world.picshare.seen_own_reply_ids.setdefault(reader, {})
        last_likes = world.picshare.last_seen_notifiable_like_count.setdefault(reader, {})
        for item in own_updates:
            pid = item["post_id"]
            if item["new_likes"] > 0:
                last_likes[pid] = world.picshare.posts[pid].notifiable_like_count
            for reply in item["new_replies"]:
                rid = reply["post_id"]
                seen_replies[rid] = now
                if pending and rid in pending:
                    pending.remove(rid)
        if pending is not None and not pending:
            world.picshare.pending_own_replies.pop(reader, None)
        if not seen_replies:
            world.picshare.seen_own_reply_ids.pop(reader, None)
        if not last_likes:
            world.picshare.last_seen_notifiable_like_count.pop(reader, None)
    world.picshare.last_browsed_at[reader] = now


_APPLY = {
    EventType.DIALOGUE_SPOKEN: _apply_nothing,
    EventType.MESSAGE_SENT: _apply_nothing,
    EventType.PRESENCE_JOINED_CHANNEL: _apply_joined_channel,
    EventType.PRESENCE_LEFT_CHANNEL: _apply_left_channel,
    EventType.WORLD_TIME_ADVANCED: _apply_time_advanced,
    EventType.CHARACTER_LOCATION_CHANGED: _apply_location_changed,
    EventType.CHARACTER_ACTIVITY_CHANGED: _apply_activity_changed,
    EventType.WORLD_LOCATIONS_EXTENDED: _apply_locations_extended,
    EventType.WORLD_RESIDENT_ADMITTED: _apply_resident_admitted,
    EventType.WORLD_GRANTS_EXTENDED: _apply_grants_extended,
    EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED: _apply_social_accounts_extended,
    EventType.PICSHARE_POSTED: _apply_picshare_posted,
    EventType.PICSHARE_REPLIED: _apply_picshare_replied,
    EventType.PICSHARE_LIKED: _apply_picshare_liked,
    EventType.PICSHARE_BROWSED: _apply_picshare_browsed,
}


def apply_event(
    world: WorldState, event: Event, *, check_live_registry: bool = True
) -> None:
    """把事件声明的状态效果作用到世界上。

    payload 永远不会被当成"要写进世界状态的字典"—— 每种类型走各自写死的
    状态效果，任意 payload 键改不动 WorldState。
    """
    handler = _APPLY.get(event.type)
    if handler is None:
        raise EventCommitError(
            f"事件类型 {event.type.value} 还没有已实现的状态效果，不能提交"
        )
    if event.type is EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED:
        _apply_social_accounts_extended(
            world, event, check_live_registry=check_live_registry
        )
        return
    handler(world, event)


# ── 作息的身份 ──────────────────────────────────────────────────────────
#
# 作息凭 provenance 认领"本段自己做的决定"（见 pns/runtime/rhythm.py）。这份
# 身份只能由作息自己的提交入口签发：别的事件带上它，一个外部决定就会被当成
# 作息自己的，行程接着往下走，外部决定压过作息的契约随之失效。
RHYTHM_PROVENANCE_KIND = "daily_rhythm"
RHYTHM_RESERVED_PROVENANCE = frozenset({"segment_key", "trip_leg"})


def claims_rhythm(provenance) -> bool:
    """这份 provenance 是否带着作息的身份（种类或保留字段）。"""
    provenance = provenance or {}
    return provenance.get("kind") == RHYTHM_PROVENANCE_KIND or any(
        key in provenance for key in RHYTHM_RESERVED_PROVENANCE
    )


def _refuse_rhythm_identity(event: Event) -> None:
    if isinstance(event, Event) and claims_rhythm(event.provenance):
        raise EventCommitError(
            "只有作息自己能提交带作息 provenance（kind/segment_key/trip_leg）的事件"
        )
    if isinstance(event, Event) and event.type in AUTHORITY_EVENT_TYPES:
        # 公共提交入口（Agency、模型输出、HTTP 改活动）提不出权威操作。
        raise EventCommitError(
            f"{event.type.value} 只能经世界的维护入口提交（commit_authority_event）"
        )
    if isinstance(event, Event) and event.type is EventType.PICSHARE_BROWSED:
        # 浏览事件只能经专用提交入口 _commit_picshare_browse() 生成，禁止从两处公开入口伪造。
        raise EventCommitError(
            "picshare.browsed 只能经专用提交入口提交（_commit_picshare_browse）"
        )


# ── 提交 ────────────────────────────────────────────────────────────────
def commit_event(world: WorldState, store: EventStore, event: Event) -> Dict:
    """接受一个事件：应用状态效果并追加到世界历史，两者同生共死。

    返回一份稳定投影（事件的完整公开形状 + 它在世界历史里的序号），供下游
    使用；下游拿到的是新的可变结构，改它影响不到已提交的事件。
    """
    _refuse_rhythm_identity(event)
    if isinstance(event, Event) and event.type in PICSHARE_EVENT_TYPES:
        raise EventCommitError(
            f"{event.type.value} 需要基准与曝光守卫，必须经会话或专用入口提交"
            "（commit_session_event / _commit_picshare_browse）"
        )
    return _commit_event(world, store, event)


def _commit_event(
    world: WorldState,
    store: EventStore,
    event: Event,
    *,
    check_live_registry: bool = True,
) -> Dict:
    if not isinstance(store, EventStore):
        raise EventCommitError("世界历史必须是 EventStore")

    validate_against_world(world, event, check_live_registry=check_live_registry)
    store._check_can_append(event)

    snapshot = world.snapshot_mutable_state()
    length = len(store)
    try:
        apply_event(world, event, check_live_registry=check_live_registry)
        sequence = store._append(event)
    except BaseException:
        world._restore_mutable_state(snapshot)
        store._rollback_to(length)
        raise

    return {"sequence": sequence, **event.to_dict()}


# ── 阶段三：曝光 ────────────────────────────────────────────────────────
#
# 事件被接受之后，逐个候选角色判定"能不能感知到"，通过的才生成观察。这一步
# 在提交边界里做，而不是留给调用方，因为它必须满足两条：
#
#   1. 进了会话的已提交事件没有一条能跳过曝光判定 —— 跳过就等于回到全知。
#      （commit_event() 本身只认 world + store 这一对，没有会话可以承载观察，
#      所以它不做曝光；会话路径只有下面两个入口，都走判定。）
#   2. 判定结果和事件同生共死 —— 提交失败时观察不能留下。
#
# 判定跑在**状态效果应用之后**：事件被接受之后的世界才是它发生的那个世界。
# 于是"某人进了房间"这件事由房间里现在的人感知到。"某人离开了"靠同一条
# 事件 payload 里的出发地：一条移动只挪 actor 一个人，提交后出发地剩下的
# 就是当时的同处者，判定照样只看提交后的世界（FIX-46，见 exposure/rules.py）。
# 没有出发地的旧事件，原地的人仍然感知不到离开。
def _record_exposure(state: SessionState, event: Event) -> Tuple[Observation, ...]:
    decisions = evaluate_event_exposure(state.world_state, event)
    observations = observations_for(event, decisions)
    state.record_observations(decisions, observations)
    return observations


def commit_session_event(state: SessionState, event: Event) -> Dict:
    """在一个会话里提交事件，失败时连会话状态一起回滚。"""
    _refuse_rhythm_identity(event)
    return _commit_session_event(state, event)


def _commit_rhythm_event(state: SessionState, event: Event) -> Dict:
    """作息自己的提交入口：只收带作息身份的事件。只给作息的时钟步用。"""
    if not isinstance(event, Event) or event.provenance.get("kind") != RHYTHM_PROVENANCE_KIND:
        raise EventCommitError("作息的提交入口只收作息事件")
    return _commit_session_event(state, event)


def _require_picshare_baseline(state: SessionState, event: Event) -> None:
    """正式世界在建立首份可重放 WORLD-2 基准前，禁止提交任何 picshare.* 事件。"""
    if event.type not in PICSHARE_EVENT_TYPES:
        return
    if state.content is not None and not any(
        e.type in AUTHORITY_EVENT_TYPES for e in state.events
    ):
        raise EventCommitError(
            "正式世界在建立首份可重放 WORLD-2 基准之前，禁止提交 picshare.* 事件"
        )


def _commit_session_event(state: SessionState, event: Event) -> Dict:
    with state.atomic_commit():
        _require_picshare_baseline(state, event)
        projection = _commit_event(state.world_state, state.events, event)
        _record_exposure(state, event)
    return projection


def _commit_picshare_browse(state: SessionState, character_id: str) -> Dict:
    """Picshare 浏览的唯一专用提交入口：锁内按当前世界确定性计算并提交。

    不经过 Agency 引擎、不写 ACTED 记录、不消耗每日额度 N。
    """
    if not isinstance(state, SessionState) or state.world_state is None:
        raise EventCommitError("提交 Picshare 浏览前必须绑定权威 WorldState")
    if not isinstance(character_id, str) or not character_id:
        raise EventCommitError("character_id 必须是非空字符串")
    with state.atomic_commit():
        world = state.world_state
        if state.content is not None and not any(
            e.type in AUTHORITY_EVENT_TYPES for e in state.events
        ):
            raise EventCommitError(
                "正式世界在建立首份可重放 WORLD-2 基准之前，禁止提交 picshare.browsed 事件"
            )
        if character_id not in world.known_characters():
            raise EventCommitError(f"世界里不存在角色: {character_id!r}")
        if world.availability_of(character_id) is Availability.ASLEEP:
            raise EventCommitError(f"角色 '{character_id}' 正在睡觉，不能刷 Picshare")
        activity = world.activity_of(character_id).kind
        if activity not in _PICSHARE_BROWSE_ALLOWED_ACTIVITIES:
            raise EventCommitError(
                f"角色 '{character_id}' 当前活动为 '{activity.value}'，不允许刷 Picshare"
            )
        last_browsed = world.picshare.last_browsed_at.get(character_id)
        if last_browsed is not None and (world.clock - last_browsed) < DEFAULT_BROWSE_COOLDOWN:
            raise EventCommitError(f"角色 '{character_id}' 刷 Picshare 仍在冷却期内")
        seen_posts, own_updates = world.picshare.compute_browse_payload(
            character_id, world.clock, world.social_accounts
        )
        if not seen_posts and not own_updates:
            raise EventCommitError(f"角色 '{character_id}' 当前没有可刷到的 Picshare 动态或未读互动")
        latest = state.events.latest()
        event = Event(
            event_id=new_event_id("ps_browse"),
            type=EventType.PICSHARE_BROWSED,
            occurred_at=world.clock,
            scope=EventScope.PRIVATE,
            actor_id=character_id,
            payload={"seen_posts": seen_posts, "own_updates": own_updates},
            provenance={"kind": "picshare_browse", "session_id": state.session_id},
            causation_id=latest.event_id if latest is not None else None,
            correlation_id=state.session_id,
        )
        projection = _commit_event(world, state.events, event)
        _record_exposure(state, event)
    return projection


def commit_authority_event(state: SessionState, event: Event) -> Dict:
    """WORLD-2 的权威操作提交入口。**只给世界的维护入口用**（C8 的入住服务）。

    跟会话事件同一个原子边界：世界状态效果 + 追加历史 + 会话侧效果（入住时把她加进
    名单、开空的历史槽位）同生共死。**不做曝光**：这两种操作没有任何人感知得到，连一条
    "没感知到"的判定都不写。调用方可以把它放进自己更大的事务里（账本、排期、导演发布），
    嵌套事务一起回滚。
    """
    if not isinstance(event, Event) or event.type not in AUTHORITY_EVENT_TYPES:
        raise EventCommitError("权威提交入口只收 WORLD-2 的权威操作")
    if claims_rhythm(event.provenance):
        raise EventCommitError("权威操作不能带作息 provenance")
    if state.content is None:
        raise EventCommitError("WORLD-2 的权威操作只用于带内容账本的正式世界")
    with state.atomic_commit():
        _check_baseline_order(state, event)
        projection = _commit_event(state.world_state, state.events, event)
        if event.type is EventType.WORLD_RESIDENT_ADMITTED:
            payload = event.payload
            state._admit_character(payload["character_id"])
            _schedule_seed(state, event)
            # 入住采用：她的作息作为一项新内容进账本，与已有记录、决定共用一条序号。
            state.set_content(
                state.content.admitted(
                    rhythm_subject(payload["character_id"]),
                    payload["fingerprints"]["rhythm"],
                    operation_id=payload["operation_id"],
                )
            )
    return projection


def _schedule_seed(state: SessionState, event: Event) -> None:
    """排入新居民的周期激活。旧居民的排期一条不动；同名排期已在队列里就拒绝。"""
    activation = activation_from_seed(
        event.payload["seed"],
        character_id=event.payload["character_id"],
        admitted_at=event.occurred_at,
    )
    queue = state.activations
    try:
        queue._check_can_append(activation)
    except ValueError as e:
        raise EventCommitError(f"新居民的排期排不进去：{e}") from None
    queue._append(activation)


_BASELINE_CARRIER_TYPES = frozenset(
    {
        EventType.WORLD_LOCATIONS_EXTENDED,
        EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED,
    }
)


def _check_baseline_order(state: SessionState, event: Event) -> None:
    """世界上第一笔 WORLD-2 操作必须是带基准的地点扩展或社交账号扩展；之后谁都不再带基准。

    operation_id 在全部 WORLD-2 事件里唯一：同一个 id 只能对应一个提交结果，
    查询与重试才认得出是哪一笔（扩展不进账本，账本互验管不到它）。
    """
    operation_id = event.payload["operation_id"]
    if any(
        e.type in AUTHORITY_EVENT_TYPES and e.payload["operation_id"] == operation_id
        for e in state.events
    ):
        raise EventCommitError(f"operation_id '{operation_id}' 已经被另一笔 WORLD-2 操作用过")
    first = not any(e.type in AUTHORITY_EVENT_TYPES for e in state.events)
    if event.type not in _BASELINE_CARRIER_TYPES:
        # 入住、追加授予都不带基准，也都不能是第一笔。
        if first:
            raise EventCommitError("世界上第一笔 WORLD-2 操作必须是带重放基准的扩展操作")
        return
    baseline = event.payload["baseline"]
    if not first:
        if baseline is not None:
            raise EventCommitError("重放基准只在世界上第一笔 WORLD-2 操作里记一次")
        return
    if baseline is None:
        raise EventCommitError("世界上第一笔 WORLD-2 操作必须带重放基准")
    try:
        check_baseline_at_commit(state, baseline)
    except BaselineError as e:
        raise EventCommitError(f"重放基准不成立：{e}") from None


def commit_dialogue(state: SessionState, turn: Turn, event: Event) -> Dict:
    """提交一次被接受的发言：世界历史里的事件 + 生成审计里的 Turn。

    三者要么都落地，要么都不落地 —— 不允许出现一条没有对应事件的 turn，
    不允许出现一条没有对应生成记录的发言事件，也不允许出现一条没被任何人
    感知过、却已经抄进所有人历史的台词。
    """
    with state.atomic_commit():
        projection = commit_event(state.world_state, state.events, event)
        observations = _record_exposure(state, event)
        state.record_turn(turn, observations)
    return projection


# ── 从生成记录构造发言事件 ──────────────────────────────────────────────
def _primary_channel(world: WorldState, character_id: str) -> Optional[str]:
    """角色说话时优先落在哪个频道上；不挂频道就返回 None。"""
    channels = world.channels_for(character_id)
    return channels[0] if channels else None


def dialogue_event_for_turn(
    world: WorldState,
    store: EventStore,
    session_id: str,
    turn: Turn,
) -> Event:
    """把一次被接受的角色发言表示成事件。

    落点由权威世界状态推导，不看遗留 scene 的散文地名：角色挂着线上频道
    就是频道事件，否则就是所在物理地点的事件。scope 是传播边界，谁真的
    听见由后续的 Exposure 阶段决定，这里不做。
    """
    actor = turn.character
    location_id = world.location_of(actor)
    channel_id = _primary_channel(world, actor)

    if channel_id is not None:
        channel = world.channels.get(channel_id)
        event_type = (
            EventType.MESSAGE_SENT
            if channel.kind is ChannelKind.TEXT
            else EventType.DIALOGUE_SPOKEN
        )
        scope = EventScope.CHANNEL
        participants = world.channel_participants(channel_id)
    elif location_id is not None:
        event_type = EventType.DIALOGUE_SPOKEN
        scope = EventScope.LOCATION
        participants = world.characters_at(location_id)
    else:
        raise EventCommitError(
            f"角色 '{actor}' 既不在任何地点也不在任何频道，无法提交发言事件"
        )

    latest = store.latest()
    return Event(
        event_id=f"{session_id}:t{turn.turn_number}:dialogue",
        type=event_type,
        occurred_at=world.clock,
        scope=scope,
        actor_id=actor,
        participants=participants,
        location_id=location_id,
        channel_id=channel_id,
        payload={"text": turn.response, "char_name": turn.char_name},
        # 回指对应的生成记录：事件说"世界里发生了这句话"，provenance 说
        # "这句话是哪次模型生成、被哪个 Router 判过分之后被接受的"。
        provenance={
            "kind": "generation",
            "session_id": session_id,
            "turn_number": turn.turn_number,
            "recorded_at": turn.timestamp,
            "generator_provider": turn.generator_provider,
            "generator_model": turn.generator_model,
            "evaluator_provider": turn.evaluator_provider,
            "evaluator_model": turn.evaluator_model,
            "drift_score": turn.score,
            "is_ooc": turn.is_ooc,
            "router_reference_status": turn.router_reference_status,
        },
        causation_id=latest.event_id if latest is not None else None,
        correlation_id=session_id,
    )


def project_turn_message(committed: Dict, turn: Turn) -> Dict:
    """遗留 turn 消息 = 已提交事件 + 生成记录的投影。

    形状保持不变（客户端读的字段一个没动），只额外带上 event_id，让这条
    消息能被追回到它所投影的那条世界历史事件。消息本身不是权威存储。
    """
    return {
        "type": "turn",
        **turn.to_wire_dict(),
        "event_id": committed["event_id"],
    }
