# pns/models/world_state.py — 会话期间可变世界现实的权威表示
#
# P4 起 WorldState 取代 scene 成为运行时的世界真相：scene 只在初始化时
# 通过 pns/world/scene_compat.py 投影进来一次，之后不再参与。
#
# 这里刻意不再有 current_scene —— 世界里可以同时存在处于不同地点的角色，
# "当前场景" 不是世界的属性。角色一律用稳定 ID 作 key，不用显示名。
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Dict, List, Optional, Set

from pns.models.channel import ChannelRegistry
from pns.models.location import LocationGraph, access_admits
from pns.models.picshare import PicshareError, PicshareState, SocialAccount


class WorldStateError(ValueError):
    """对世界状态的非法操作（未知地点/频道、非法角色 ID、时间倒流等）。"""


class Availability(str, Enum):
    """角色当前对外界的感知能力。

    这是 AgentState（后续阶段）的一个最小前身，只放"是否还能感知到外界"
    这一件事 —— 目标、活动、计划都不在这里。

    三档的区别是刻意的，因为它们在曝光里的后果不同：

      AVAILABLE  正常感知。
      BUSY       在忙，但仍然感知得到。忙不等于世界没发生过；要不要理会
                 是 Attention/Agency 的事，不是感知资格的事。
      ASLEEP     感知不到外界。自己的动作仍然自观察（睡着的人不会发言，
                 真发言了那就是醒着）。
    """

    AVAILABLE = "available"
    BUSY = "busy"
    ASLEEP = "asleep"


class ActivityKind(str, Enum):
    """角色此刻正在进行的、可作为世界事实引用的活动。

    这是一个闭集而不是自由文本：活动会进入生成与 Router 提示，允许任意字符串
    等于给调用方开了一条提示注入通道。没有可靠事实时必须使用 UNSPECIFIED，
    不能从角色职业或地点猜一个“很可能”的活动。
    """

    UNSPECIFIED = "unspecified"
    IDLE = "idle"
    RESTING = "resting"
    EATING = "eating"
    STUDYING = "studying"
    WORKING_PART_TIME = "working_part_time"
    DRAWING = "drawing"
    COMPOSING = "composing"
    EDITING_VIDEO = "editing_video"
    # 作词：与 composing（作曲）分开，词和曲在 25 時是不同的人负责（CONTENT-2）。
    WRITING_LYRICS = "writing_lyrics"
    ONLINE_CHATTING = "online_chatting"
    # 在路上：作息行程从出发到到达之间的活动（WORLD-1）。
    COMMUTING = "commuting"
    # 偶像的备赛与工作（WORLD-2，MMJ 入住）。现有活动都套不上：studying 会被读成
    # 学校课业，composing 是作曲，working_part_time 是兼职，editing_video 是剪辑。
    IDOL_PRACTICE = "idol_practice"  # 唱跳练习、基础 lesson
    PHYSICAL_TRAINING = "physical_training"  # 体能、器械
    STAGE_PLANNING = "stage_planning"  # 演出构思、备赛讨论
    PERFORMANCE_REVIEW = "performance_review"  # 看演出录像做研究
    IDOL_WORK = "idol_work"  # 个人的外部偶像工作（未细分种类）


@dataclass(frozen=True)
class CharacterActivity:
    kind: ActivityKind
    since: datetime

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        try:
            set_(self, "kind", ActivityKind(self.kind))
        except ValueError:
            raise WorldStateError(f"未知的角色活动: {self.kind!r}") from None
        if not isinstance(self.since, datetime):
            raise WorldStateError("角色活动的 since 必须是 datetime")

    def to_dict(self) -> Dict:
        return {"kind": self.kind.value, "since": self.since.isoformat()}

    @classmethod
    def from_dict(cls, payload: Dict) -> "CharacterActivity":
        if not isinstance(payload, dict):
            raise WorldStateError("角色活动必须是字典")
        return cls(
            kind=payload["kind"],
            since=datetime.fromisoformat(payload["since"]),
        )


@dataclass
class WorldState:
    """一个会话里唯一一份可变世界状态。"""

    clock: datetime
    locations: LocationGraph = field(default_factory=LocationGraph)
    channels: ChannelRegistry = field(default_factory=ChannelRegistry)
    character_locations: Dict[str, str] = field(default_factory=dict)
    channel_members: Dict[str, Set[str]] = field(default_factory=dict)
    # 只存偏离默认值的角色：没有条目就是 AVAILABLE。
    character_availability: Dict[str, Availability] = field(default_factory=dict)
    character_activities: Dict[str, CharacterActivity] = field(default_factory=dict)
    location_state: Dict[str, Dict] = field(default_factory=dict)
    metadata: Dict = field(default_factory=dict)
    # 进入非公开地点、加入频道的静态授予。只在建世界时由内容注册表（以及遗留
    # 场景声明的访客身份）装入，没有任何事件能改它们。关系、意愿、模型文本都
    # 没有通往这里的路（Articles VIII–IX）。没有授予就是拒绝。
    #
    # 不变量：任何时刻，一个角色所在的地点它都 may_enter，所在的频道它都
    # may_join。place_character / join_channel 执行它，validate()（含存档加载）
    # 校验它。
    #   location_grants: 角色 → {location_id: role}
    #   channel_grants:  角色 → {channel_id}
    location_grants: Dict[str, Dict[str, str]] = field(default_factory=dict)
    channel_grants: Dict[str, Set[str]] = field(default_factory=dict)
    # Picshare 静态账号与发帖授予（WORLD-3）：只能通过 world.social_accounts_extended
    # 权威操作装入（只增不改），初始全空。
    social_accounts: Dict[str, SocialAccount] = field(default_factory=dict)
    social_account_grants: Dict[str, Set[str]] = field(default_factory=dict)
    picshare: PicshareState = field(default_factory=PicshareState)

    def __post_init__(self) -> None:
        """Own and validate all mutable state supplied at construction time."""
        if not isinstance(self.clock, datetime):
            raise WorldStateError("clock 必须是 datetime")
        if not isinstance(self.locations, LocationGraph):
            raise WorldStateError("locations 必须是 LocationGraph")
        if not isinstance(self.channels, ChannelRegistry):
            raise WorldStateError("channels 必须是 ChannelRegistry")

        self.character_locations = dict(self.character_locations)
        self.channel_members = {
            channel_id: set(members)
            for channel_id, members in self.channel_members.items()
        }
        self.character_availability = {
            character_id: Availability(value)
            for character_id, value in self.character_availability.items()
        }
        self.character_activities = {
            character_id: (
                activity
                if isinstance(activity, CharacterActivity)
                else CharacterActivity.from_dict(activity)
            )
            for character_id, activity in self.character_activities.items()
        }
        self.location_state = deepcopy(self.location_state)
        self.metadata = deepcopy(self.metadata)
        self.location_grants = {
            character_id: dict(grants)
            for character_id, grants in self.location_grants.items()
        }
        self.channel_grants = {
            character_id: set(grants)
            for character_id, grants in self.channel_grants.items()
        }
        try:
            self.social_accounts = {
                account_id: (
                    account
                    if isinstance(account, SocialAccount)
                    else SocialAccount.from_dict(account)
                )
                for account_id, account in self.social_accounts.items()
            }
            self.social_account_grants = {
                character_id: set(grants)
                for character_id, grants in self.social_account_grants.items()
                if grants
            }
            self.picshare = (
                self.picshare
                if isinstance(self.picshare, PicshareState)
                else PicshareState.from_dict(self.picshare)
            )
        except PicshareError as e:
            raise WorldStateError(str(e)) from None
        # 挂在 SessionState 上之后，由它装一个写守卫：会话关上（fence）之后、
        # 或处在只读快照块里时，这里的每个写方法都会失败。它不是世界状态的一部分，
        # 不进存档、不参与相等性比较；没挂到会话上的 WorldState（建世界、测试）
        # 没有守卫。
        self._write_guard = None
        # 时钟守卫：挂在会话上、且会话声明了"时钟有主"之后，只有调度器的推进
        # 事务能改时钟（见 SessionState.claim_clock）。同样不进存档。
        self._clock_guard = None
        self.validate()

    def _check_writable(self) -> None:
        guard = self._write_guard
        if guard is not None:
            guard()

    def validate(self) -> None:
        """Reject state that bypassed the public mutation methods."""
        self.locations.validate()
        for character_id, location_id in self.character_locations.items():
            self._require_character_id(character_id)
            if not self.locations.has(location_id):
                raise WorldStateError(
                    f"角色 '{character_id}' 引用了未知的 location_id: {location_id}"
                )
        for channel_id, members in self.channel_members.items():
            if not self.channels.has(channel_id):
                raise WorldStateError(f"频道成员引用了未知的 channel_id: {channel_id}")
            for character_id in members:
                self._require_character_id(character_id)
        for character_id, availability in self.character_availability.items():
            self._require_character_id(character_id)
            if not isinstance(availability, Availability):
                # 脏值会让"睡着了感知不到"静默失效 —— 这类失败必须是响亮的。
                raise WorldStateError(
                    f"角色 '{character_id}' 的可用性必须是 Availability，"
                    f"收到 {availability!r}"
                )
        known = set(self.character_locations)
        for members in self.channel_members.values():
            known.update(members)
        for character_id, activity in self.character_activities.items():
            self._require_character_id(character_id)
            if character_id not in known:
                raise WorldStateError(
                    f"角色活动引用了世界里不存在的角色: {character_id}"
                )
            if not isinstance(activity, CharacterActivity):
                raise WorldStateError(
                    f"角色 '{character_id}' 的活动必须是 CharacterActivity"
                )
            if (activity.since.tzinfo is None) != (self.clock.tzinfo is None):
                raise WorldStateError(
                    f"角色 '{character_id}' 的活动起始时间与世界时钟时区语义不一致"
                )
            if activity.since > self.clock:
                raise WorldStateError(
                    f"角色 '{character_id}' 的活动起始时间晚于世界时钟"
                )
        for location_id, facts in self.location_state.items():
            if not self.locations.has(location_id):
                raise WorldStateError(
                    f"地点状态引用了未知的 location_id: {location_id}"
                )
            if not isinstance(facts, dict):
                raise WorldStateError(f"地点 '{location_id}' 的状态必须是字典")
        for character_id, grants in self.location_grants.items():
            self._require_character_id(character_id)
            for location_id, role in grants.items():
                if not self.locations.has(location_id):
                    raise WorldStateError(
                        f"角色 '{character_id}' 的进入授予引用了未知的 location_id: "
                        f"{location_id}"
                    )
                if not isinstance(role, str) or not role:
                    raise WorldStateError(
                        f"角色 '{character_id}' 对 '{location_id}' 的授予必须写明角色身份"
                    )
        for character_id, grants in self.channel_grants.items():
            self._require_character_id(character_id)
            for channel_id in grants:
                if not self.channels.has(channel_id):
                    raise WorldStateError(
                        f"角色 '{character_id}' 的频道授予引用了未知的 channel_id: "
                        f"{channel_id}"
                    )
        for character_id, location_id in self.character_locations.items():
            if not self.may_enter(character_id, location_id):
                raise WorldStateError(
                    f"角色 '{character_id}' 位于 '{location_id}'，但没有进入它的授予"
                )
        for channel_id, members in self.channel_members.items():
            for character_id in members:
                if not self.may_join(character_id, channel_id):
                    raise WorldStateError(
                        f"角色 '{character_id}' 在频道 '{channel_id}' 里，但不是它的成员"
                    )
        for account_id, account in self.social_accounts.items():
            if not isinstance(account, SocialAccount):
                raise WorldStateError(f"social_accounts['{account_id}'] 必须是 SocialAccount")
            if account_id != account.account_id:
                raise WorldStateError(
                    f"social_accounts 键 {account_id!r} 与 account.account_id "
                    f"{account.account_id!r} 不一致"
                )
        for character_id, grants in self.social_account_grants.items():
            self._require_character_id(character_id)
            for account_id in grants:
                if account_id not in self.social_accounts:
                    raise WorldStateError(
                        f"角色 '{character_id}' 的社交账号授予引用了未知账号: {account_id!r}"
                    )
        try:
            self.picshare.validate(self.social_accounts, known, self.clock)
        except PicshareError as e:
            raise WorldStateError(str(e)) from None

    # ── 时间 ────────────────────────────────────────────────────────────
    @property
    def date(self) -> str:
        return self.clock.strftime("%Y-%m-%d")

    @property
    def time(self) -> str:
        """HH:MM 投影，仅供显示/兼容；日期不会因此丢失。"""
        return self.clock.strftime("%H:%M")

    def advance_time(self, minutes: int = 10) -> datetime:
        """推进模拟时间，跨零点时日期一并进位。"""
        self._check_writable()
        if self._clock_guard is not None:
            self._clock_guard()
        if minutes < 0:
            raise WorldStateError("模拟时间不能倒退")
        self.clock = self.clock + timedelta(minutes=minutes)
        return self.clock

    # ── 物理位置 ────────────────────────────────────────────────────────
    def place_character(self, character_id: str, location_id: str) -> None:
        self._check_writable()
        self._require_character_id(character_id)
        if not self.locations.has(location_id):
            raise WorldStateError(f"未知的 location_id: {location_id}")
        if not self.may_enter(character_id, location_id):
            raise WorldStateError(
                f"角色 '{character_id}' 没有进入 '{location_id}' 的授予"
            )
        self.character_locations[character_id] = location_id

    def remove_character(self, character_id: str) -> None:
        self._check_writable()
        self.character_locations.pop(character_id, None)
        self.character_availability.pop(character_id, None)
        self.character_activities.pop(character_id, None)
        for members in self.channel_members.values():
            members.discard(character_id)

    def location_of(self, character_id: str) -> Optional[str]:
        return self.character_locations.get(character_id)

    def characters_at(
        self, location_id: str, include_contained: bool = False
    ) -> List[str]:
        """在某地点的角色；include_contained=True 时把子地点里的人也算进来。"""
        if not self.locations.has(location_id):
            raise WorldStateError(f"未知的 location_id: {location_id}")
        found = [
            character_id
            for character_id, current in self.character_locations.items()
            if current == location_id
            or (
                include_contained
                and self.locations.contains_location(location_id, current)
            )
        ]
        return sorted(found)

    # ── 进入与加入的授权 ────────────────────────────────────────────────
    def may_enter(self, character_id: str, location_id: str) -> bool:
        """这个角色有没有资格出现在这个地点。

        只有 `access.public is True` 的地点对所有人开放；其余一律要一条针对
        这个地点的授予，地点声明了 `access.role` 时授予的身份还必须一致。
        没写 access 的地点不算公开 —— 缺省只能往拒绝那边偏。
        """
        if not self.locations.has(location_id):
            return False
        return access_admits(
            self.locations.get(location_id).access,
            self.location_grants.get(character_id, {}).get(location_id),
        )

    def may_join(self, character_id: str, channel_id: str) -> bool:
        """这个角色是不是这个频道的成员（有没有资格加入，不是此刻在不在）。"""
        return channel_id in self.channel_grants.get(character_id, set())

    def may_post_to_account(self, character_id: str, account_id: str) -> bool:
        """这个角色是否有权使用指定 Picshare 账号发帖或回复。"""
        return (
            account_id in self.social_accounts
            and account_id in self.social_account_grants.get(character_id, set())
        )

    def social_accounts_for(self, character_id: str) -> List[str]:
        return sorted(self.social_account_grants.get(character_id, set()))

    def has_empty_social_state(self) -> bool:
        """账号、授予与 Picshare 状态是否三者全空（首份 v2 基准与无基准快照不变量）。"""
        return (
            not self.social_accounts
            and not self.social_account_grants
            and self.picshare.is_empty()
        )

    def _install_social_accounts(
        self,
        accounts: Dict[str, SocialAccount],
        grants: Dict[str, Set[str]],
        follows: Dict[str, Set[str]],
    ) -> None:
        """只增不改地装入社交账号、发帖授予与初始关注。只给 world.social_accounts_extended 用。"""
        self._check_writable()
        for account_id, account in accounts.items():
            self.social_accounts[account_id] = account
        for character_id, account_ids in grants.items():
            if account_ids:
                self.social_account_grants.setdefault(character_id, set()).update(account_ids)
        for character_id, account_ids in follows.items():
            if account_ids:
                self.picshare.follows.setdefault(character_id, set()).update(account_ids)

    def _replace_locations(self, graph: LocationGraph) -> None:
        """整体换上一张新的地点图。**只给 WORLD-2 的地点扩展用**（事件提交边界）。

        旧图不解冻、不就地修改；新图换上就冻结。是否只增不改由
        pns/world/extension.py 在提交前判定，这里只负责过写守卫、换引用。
        """
        self._check_writable()
        if not isinstance(graph, LocationGraph):
            raise WorldStateError("只能换上 LocationGraph")
        graph._freeze()
        self.locations = graph

    def _grant_location(self, character_id: str, location_id: str, role: str) -> None:
        """装入一条进入授予。**只给建世界与 WORLD-2 入住用**（入住事件的状态效果）。"""
        self._check_writable()
        self._require_character_id(character_id)
        if not self.locations.has(location_id):
            raise WorldStateError(f"未知的 location_id: {location_id}")
        if not isinstance(role, str) or not role:
            raise WorldStateError("进入授予必须写明角色身份")
        self.location_grants.setdefault(character_id, {})[location_id] = role

    def _grant_channel(self, character_id: str, channel_id: str) -> None:
        """装入一条频道成员资格。**只给建世界与 WORLD-2 入住用**。"""
        self._check_writable()
        self._require_character_id(character_id)
        if not self.channels.has(channel_id):
            raise WorldStateError(f"未知的 channel_id: {channel_id}")
        self.channel_grants.setdefault(character_id, set()).add(channel_id)

    # ── 线上频道 ────────────────────────────────────────────────────────
    def join_channel(self, character_id: str, channel_id: str) -> None:
        self._check_writable()
        self._require_character_id(character_id)
        if not self.channels.has(channel_id):
            raise WorldStateError(f"未知的 channel_id: {channel_id}")
        if not self.may_join(character_id, channel_id):
            raise WorldStateError(
                f"角色 '{character_id}' 不是频道 '{channel_id}' 的成员"
            )
        self.channel_members.setdefault(channel_id, set()).add(character_id)

    def leave_channel(self, character_id: str, channel_id: str) -> None:
        self._check_writable()
        if channel_id in self.channel_members:
            self.channel_members[channel_id].discard(character_id)

    def is_in_channel(self, character_id: str, channel_id: str) -> bool:
        return character_id in self.channel_members.get(channel_id, set())

    def channels_for(self, character_id: str) -> List[str]:
        return sorted(
            channel_id
            for channel_id, members in self.channel_members.items()
            if character_id in members
        )

    def channel_participants(self, channel_id: str) -> List[str]:
        if not self.channels.has(channel_id):
            raise WorldStateError(f"未知的 channel_id: {channel_id}")
        return sorted(self.channel_members.get(channel_id, set()))

    # ── 可用性 ──────────────────────────────────────────────────────────
    def set_availability(self, character_id: str, availability) -> None:
        """写存下的那一档可用性。读到的值见 availability_of()。

        当前活动是 resting 时，读到的一律是 ASLEEP：睡眠期间写入 BUSY /
        AVAILABLE 只在离开 resting 之后才看得见。写入 ASLEEP 是一把显式睡眠锁，
        作息离开 resting 不会解开它，只有再调一次这个 setter 才行（PLAN-1 §10）。
        """
        self._check_writable()
        self._require_character_id(character_id)
        availability = Availability(availability)
        if availability is Availability.AVAILABLE:
            self.character_availability.pop(character_id, None)
        else:
            self.character_availability[character_id] = availability

    def availability_of(self, character_id: str) -> Availability:
        """这个角色此刻的可用性。P6 曝光、Agency 前置条件、状态面都读这里。

        两个来源，取或：

          存下的值是 ASLEEP      → ASLEEP（显式睡眠锁，只由 set_availability 解除）
          当前活动是 resting     → ASLEEP（作息睡眠，跟着活动走）
          否则                   → 存下的值（AVAILABLE / BUSY）

        resting 推导出的 ASLEEP 不落盘：活动的状态效果改活动的那一刻，可用性
        就跟着变了，开局、恢复存档、HTTP 改活动全都经过这一处。作息只改活动，
        从不写也不清存下的值。
        """
        stored = self.character_availability.get(character_id, Availability.AVAILABLE)
        if stored is Availability.ASLEEP:
            return stored
        activity = self.character_activities.get(character_id)
        if activity is not None and activity.kind is ActivityKind.RESTING:
            return Availability.ASLEEP
        return stored

    # ── 当前活动 ────────────────────────────────────────────────────────
    def set_activity(self, character_id: str, activity) -> CharacterActivity:
        self._check_writable()
        self._require_character_id(character_id)
        if character_id not in self.known_characters():
            raise WorldStateError(f"世界里不存在角色 '{character_id}'")
        try:
            kind = ActivityKind(activity)
        except ValueError:
            raise WorldStateError(f"未知的角色活动: {activity!r}") from None
        record = CharacterActivity(kind=kind, since=self.clock)
        if record.kind is ActivityKind.UNSPECIFIED:
            self.character_activities.pop(character_id, None)
        else:
            self.character_activities[character_id] = record
        return record

    def activity_of(self, character_id: str) -> CharacterActivity:
        self._require_character_id(character_id)
        return self.character_activities.get(
            character_id,
            CharacterActivity(kind=ActivityKind.UNSPECIFIED, since=self.clock),
        )

    # ── 角色 ────────────────────────────────────────────────────────────
    def known_characters(self) -> List[str]:
        """世界当前认识的角色：有物理位置的，或挂在任一频道上的。

        事件提交用它判断"这个角色到底存不存在"，因此这里是唯一的判定口径，
        不去读会话的角色列表 —— 世界不该反过来依赖某个会话选了谁。
        """
        known = set(self.character_locations)
        for members in self.channel_members.values():
            known |= members
        return sorted(known)

    # ── 地点环境状态 ────────────────────────────────────────────────────
    def set_environment(self, location_id: str, facts: Dict) -> None:
        self._check_writable()
        if not self.locations.has(location_id):
            raise WorldStateError(f"未知的 location_id: {location_id}")
        self.location_state.setdefault(location_id, {}).update(deepcopy(facts))

    def environment_of(self, location_id: str) -> Dict:
        return deepcopy(self.location_state.get(location_id, {}))

    # ── 提交事务支持 ────────────────────────────────────────────────────
    #
    # locations/channels 是会话期间的静态结构（WorldState 没有任何方法改它们），
    # 所以快照只覆盖真正可变的那几项，回滚不需要重建整张位置图。
    # 这是一条约束而不只是一个观察：以后如果真要在会话中途改位置图/频道表，
    # 必须先把它们纳入下面这两个方法，否则提交失败时那部分回滚不掉。
    def snapshot_mutable_state(self) -> Dict:
        """取一份可变状态快照，供提交失败时整体回滚。"""
        return {
            "clock": self.clock,
            "character_locations": dict(self.character_locations),
            "channel_members": {
                channel_id: set(members)
                for channel_id, members in self.channel_members.items()
            },
            "character_availability": dict(self.character_availability),
            "character_activities": dict(self.character_activities),
            "location_state": deepcopy(self.location_state),
            "metadata": deepcopy(self.metadata),
            # 授予没有运行期写入口，但回滚快照照样覆盖它：一次在事务里误装的
            # 授予必须跟着事务一起撤销，而不是因为"本来就不该变"而漏掉。
            "location_grants": {
                character_id: dict(grants)
                for character_id, grants in self.location_grants.items()
            },
            "channel_grants": {
                character_id: set(grants)
                for character_id, grants in self.channel_grants.items()
            },
            # 地点图与频道表是冻结的值，只记引用（WORLD-2）：扩展在事务外离线建好新图、
            # 事务内整体换引用；失败时换回旧引用，不解冻、不就地改旧图。
            "locations": self.locations,
            "channels": self.channels,
            "social_accounts": dict(self.social_accounts),
            "social_account_grants": {
                character_id: set(grants)
                for character_id, grants in self.social_account_grants.items()
            },
            "picshare": self.picshare.snapshot(),
        }

    def _restore_mutable_state(self, snapshot: Dict) -> None:
        """就地恢复到 snapshot_mutable_state() 的那一刻。只给提交失败时的回滚用。

        它整体替换全部权威可变状态，所以跟其它写方法一样先过写守卫：会话 fence
        之后、或处在只读快照块里时，它同样失败。回滚总发生在一次仍可写的提交
        里面，守卫不会挡住正常的回滚。
        """
        self._check_writable()
        self.clock = snapshot["clock"]
        self.character_locations = dict(snapshot["character_locations"])
        self.channel_members = {
            channel_id: set(members)
            for channel_id, members in snapshot["channel_members"].items()
        }
        self.character_availability = dict(snapshot["character_availability"])
        self.character_activities = dict(snapshot["character_activities"])
        self.location_state = deepcopy(snapshot["location_state"])
        self.metadata = deepcopy(snapshot["metadata"])
        self.location_grants = {
            character_id: dict(grants)
            for character_id, grants in snapshot["location_grants"].items()
        }
        self.channel_grants = {
            character_id: set(grants)
            for character_id, grants in snapshot["channel_grants"].items()
        }
        self.locations = snapshot["locations"]
        self.channels = snapshot["channels"]
        self.social_accounts = dict(snapshot["social_accounts"])
        self.social_account_grants = {
            character_id: set(grants)
            for character_id, grants in snapshot["social_account_grants"].items()
        }
        self.picshare.restore(snapshot["picshare"])

    # ── 序列化 ──────────────────────────────────────────────────────────
    def to_dict(self) -> Dict:
        """完整公开形状；返回值全是深拷贝，外部改不动内部状态。"""
        return {
            "clock": self.clock.isoformat(),
            "date": self.date,
            "time": self.time,
            "locations": self.locations.to_dict(),
            "channels": self.channels.to_dict(),
            "character_locations": dict(self.character_locations),
            "channel_members": {
                channel_id: sorted(members)
                for channel_id, members in self.channel_members.items()
            },
            "character_availability": {
                character_id: availability.value
                for character_id, availability in self.character_availability.items()
            },
            "character_activities": {
                character_id: activity.to_dict()
                for character_id, activity in self.character_activities.items()
            },
            "location_state": deepcopy(self.location_state),
            "metadata": deepcopy(self.metadata),
            "location_grants": {
                character_id: dict(grants)
                for character_id, grants in self.location_grants.items()
            },
            "channel_grants": {
                character_id: sorted(grants)
                for character_id, grants in self.channel_grants.items()
            },
            "social_accounts": {
                account_id: self.social_accounts[account_id].to_dict()
                for account_id in sorted(self.social_accounts)
            },
            "social_account_grants": {
                character_id: sorted(grants)
                for character_id, grants in sorted(self.social_account_grants.items())
                if grants
            },
            "picshare": self.picshare.to_dict(),
        }

    @classmethod
    def from_dict(cls, payload: Dict) -> "WorldState":
        return cls(
            clock=datetime.fromisoformat(payload["clock"]),
            locations=LocationGraph.from_dict(payload.get("locations", {})),
            channels=ChannelRegistry.from_dict(payload.get("channels", {})),
            character_locations=dict(payload.get("character_locations", {})),
            channel_members={
                channel_id: set(members)
                for channel_id, members in payload.get("channel_members", {}).items()
            },
            character_availability=dict(payload.get("character_availability", {})),
            character_activities=dict(payload.get("character_activities", {})),
            location_state=deepcopy(payload.get("location_state", {})),
            metadata=deepcopy(payload.get("metadata", {})),
            location_grants={
                character_id: dict(grants)
                for character_id, grants in payload.get("location_grants", {}).items()
            },
            channel_grants={
                character_id: set(grants)
                for character_id, grants in payload.get("channel_grants", {}).items()
            },
            social_accounts=dict(payload.get("social_accounts", {})),
            social_account_grants={
                character_id: set(grants)
                for character_id, grants in payload.get("social_account_grants", {}).items()
            },
            picshare=PicshareState.from_dict(payload.get("picshare")),
        )

    @staticmethod
    def _require_character_id(character_id: str) -> None:
        if not isinstance(character_id, str) or not character_id:
            raise WorldStateError("角色必须用非空的稳定 ID 标识")
