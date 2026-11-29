# pns/models/event.py — 客观发生事实的领域模型
#
# Event 回答的是一个问题：世界里发生了什么、什么时候、在哪里、传播边界到哪为止。
#
# 它刻意不回答另外两个问题：谁能感知到（那是 Exposure，P6）、角色记住了什么
# （那是 Memory，更后面）。LLM 的一次输出、一次尝试动作、一条观察都不自动
# 是事件 —— 只有被接受的发生才进入权威世界历史。
#
# 事件一旦构造出来就不可变：payload/provenance 在构造时深冻结，属性拿到的是
# 只读视图，to_dict() 才返回可以随便改的普通字典。这样事件历史不可能被下游
# 调用方从引用上改掉。
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Dict, Iterable, List, Mapping, Optional, Tuple
from uuid import uuid4

from pns.models.frozen import freeze_json_value, thaw_json_value
from pns.models.picshare import (
    PicshareError,
    validate_browse_payload_shape,
    validate_picshare_post_id,
    validate_social_account_id,
)


class EventError(ValueError):
    """事件自身不合法（缺 ID、未知类型、scope 必填字段缺失、payload 非法等）。"""


class EventScope(str, Enum):
    """事件的传播边界。

    scope 不是传输方式：事件不是 WebSocket 消息，也不是频道推送。它只声明
    "这件事最远能传到哪"，具体谁真的感知到由后续的 Exposure 阶段决定。
    """

    PRIVATE = "private"
    PARTICIPANT = "participant"
    CHANNEL = "channel"
    LOCATION = "location"
    PUBLIC = "public"

    @classmethod
    def _missing_(cls, value):
        # 架构文档里 public 那一档写作 "public / ambient"，两者是同一档。
        if isinstance(value, str) and value.strip().lower() == "ambient":
            return cls.PUBLIC
        return None


class EventType(str, Enum):
    """本阶段能够完整校验并应用的事件类型。

    这里刻意保持很小：没有语义、没有状态效果的占位类型不进这个枚举。
    """

    DIALOGUE_SPOKEN = "dialogue.spoken"
    MESSAGE_SENT = "message.sent"
    PRESENCE_JOINED_CHANNEL = "presence.joined_channel"
    PRESENCE_LEFT_CHANNEL = "presence.left_channel"
    WORLD_TIME_ADVANCED = "world.time_advanced"
    CHARACTER_LOCATION_CHANGED = "character.location_changed"
    CHARACTER_ACTIVITY_CHANGED = "character.activity_changed"
    # WORLD-2：只能由世界的维护入口提交的三种权威操作。见 AUTHORITY_EVENT_TYPES。
    WORLD_LOCATIONS_EXTENDED = "world.locations_extended"
    WORLD_RESIDENT_ADMITTED = "world.resident_admitted"
    # SCHOOL-3：给已有居民追加地点授予（只增不改）。
    WORLD_GRANTS_EXTENDED = "world.grants_extended"
    # WORLD-3：Picshare 异步动态事件与社交账号权威扩展。
    PICSHARE_POSTED = "picshare.posted"
    PICSHARE_REPLIED = "picshare.replied"
    PICSHARE_LIKED = "picshare.liked"
    PICSHARE_BROWSED = "picshare.browsed"
    WORLD_SOCIAL_ACCOUNTS_EXTENDED = "world.social_accounts_extended"


# 权威操作（WORLD-2 / SCHOOL-3 / WORLD-3）：世界开始以更高分辨率跟踪地点、居民或社交账号。
# 它们不是世界里发生的事，没有任何人感知得到——曝光、记忆编码、回话触发一律**按类型**跳过，
# 不靠 scope、actor 为空或 payload 不渲染（设计 D6）。只有维护入口能提交它们，Agency 与模型
# 输出走的公共提交入口一律拒绝。
AUTHORITY_EVENT_TYPES = frozenset(
    {
        EventType.WORLD_LOCATIONS_EXTENDED,
        EventType.WORLD_RESIDENT_ADMITTED,
        EventType.WORLD_GRANTS_EXTENDED,
        EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED,
    }
)

PICSHARE_EVENT_TYPES = frozenset(
    {
        EventType.PICSHARE_POSTED,
        EventType.PICSHARE_REPLIED,
        EventType.PICSHARE_LIKED,
        EventType.PICSHARE_BROWSED,
    }
)

# character.location_changed 的 payload 里唯一允许的键：这一跳出发时 actor 所在
# 的地点。由世界派生（作息的逐跳位置、Agency 提交前的位置），从不来自模型提案。
MOVE_ORIGIN_KEY = "from_location_id"

_EXTENSION_PAYLOAD_KEYS = frozenset(
    {
        "operation_id",
        "envelope",
        "locations",
        "append_connections",
        "graph_before",
        "graph_after",
        # 世界上第一条扩展带重放基准，之后的一律 None（pns/runtime/world2_baseline.py）。
        "baseline",
    }
)
_ADMISSION_PAYLOAD_KEYS = frozenset(
    {
        "operation_id",
        "envelope",
        "character_id",
        "location_id",
        "activity",
        "channel_id",
        "roommates",
        "rhythm",
        "grants",
        "fingerprints",
        # 首次排期种子：稳定序位与算出来的首次到期（pns/runtime/world2_seed.py）。
        "seed",
    }
)
_GRANTS_EXTENSION_PAYLOAD_KEYS = frozenset(
    {
        "operation_id",
        "envelope",
        # 角色 → 要追加的 [[location_id, role], ...]
        "grants",
        # 角色 → {"before": 追加前完整授予的指纹, "after": 追加后的}
        "fingerprints",
    }
)
_SOCIAL_ACCOUNTS_EXTENSION_PAYLOAD_KEYS = frozenset(
    {
        "operation_id",
        "envelope",
        "accounts",
        "grants",
        "follows",
        "fingerprints",
        "baseline",
    }
)
_AUTHORITY_PAYLOAD_KEYS = {
    EventType.WORLD_LOCATIONS_EXTENDED: _EXTENSION_PAYLOAD_KEYS,
    EventType.WORLD_RESIDENT_ADMITTED: _ADMISSION_PAYLOAD_KEYS,
    EventType.WORLD_GRANTS_EXTENDED: _GRANTS_EXTENSION_PAYLOAD_KEYS,
    EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED: _SOCIAL_ACCOUNTS_EXTENSION_PAYLOAD_KEYS,
}


# payload/provenance 只允许放 JSON 安全的值。这不是洁癖：任何别的对象都可能
# 是外部还持有引用的可变结构，放进事件就等于在不可变历史里开了个后门。
# 深冻结/解冻的实现见 pns/models/frozen.py（曝光决策与观察投影共用同一份）。
def _freeze(value, *, path: str = "payload"):
    return freeze_json_value(value, path=path, error=EventError)


def _thaw(value):
    return thaw_json_value(value)


def new_event_id(prefix: str = "evt") -> str:
    """给没有天然稳定 ID 的事件生成一个。"""
    return f"{prefix}_{uuid4().hex}"


def _require_id(value, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise EventError(f"{label} 必须是非空字符串")
    return value


def _optional_id(value, label: str) -> Optional[str]:
    if value is None:
        return None
    return _require_id(value, label)


@dataclass(frozen=True)
class Event:
    """一次被接受的客观发生。"""

    event_id: str
    type: EventType
    occurred_at: datetime
    scope: EventScope
    actor_id: Optional[str] = None
    participants: Tuple[str, ...] = ()
    location_id: Optional[str] = None
    channel_id: Optional[str] = None
    payload: Mapping = field(default_factory=dict)
    provenance: Mapping = field(default_factory=dict)
    causation_id: Optional[str] = None
    correlation_id: Optional[str] = None

    def __post_init__(self) -> None:
        set_ = object.__setattr__

        set_(self, "event_id", _require_id(self.event_id, "event_id"))

        try:
            set_(self, "type", EventType(self.type))
        except ValueError:
            raise EventError(f"未知的事件类型: {self.type!r}") from None
        try:
            set_(self, "scope", EventScope(self.scope))
        except ValueError:
            raise EventError(f"未知的事件 scope: {self.scope!r}") from None

        if not isinstance(self.occurred_at, datetime):
            raise EventError("occurred_at 必须是 datetime（模拟时钟时间）")

        set_(self, "actor_id", _optional_id(self.actor_id, "actor_id"))
        set_(self, "location_id", _optional_id(self.location_id, "location_id"))
        set_(self, "channel_id", _optional_id(self.channel_id, "channel_id"))
        set_(self, "causation_id", _optional_id(self.causation_id, "causation_id"))
        set_(self, "correlation_id", _optional_id(self.correlation_id, "correlation_id"))

        set_(self, "participants", self._normalize_participants(self.participants))

        if not isinstance(self.payload, Mapping):
            raise EventError("payload 必须是字典")
        if not isinstance(self.provenance, Mapping):
            raise EventError("provenance 必须是字典")
        set_(self, "payload", _freeze(self.payload, path="payload"))
        set_(self, "provenance", _freeze(self.provenance, path="provenance"))

        self._validate_scope()
        self._validate_type()

    def __hash__(self) -> int:
        # 冻结后的 payload/provenance 本身不可哈希，而事件的身份本来就是
        # event_id（世界历史里它是唯一的）。按 ID 哈希，免得 set()/dict()
        # 装事件时抛出一个跟真实问题无关的 TypeError。
        return hash(self.event_id)

    @staticmethod
    def _normalize_participants(participants) -> Tuple[str, ...]:
        if isinstance(participants, (str, bytes)) or not isinstance(
            participants, Iterable
        ):
            raise EventError("participants 必须是角色 ID 的序列")
        normalized: List[str] = []
        for participant in participants:
            _require_id(participant, "participant")
            if participant in normalized:
                raise EventError(f"participants 里出现重复角色: {participant}")
            normalized.append(participant)
        return tuple(normalized)

    # ── 校验 ────────────────────────────────────────────────────────────
    def _validate_scope(self) -> None:
        """每档 scope 各自的必填字段 —— 没有边界的事件不算声明了边界。"""
        if self.scope is EventScope.PRIVATE and self.actor_id is None:
            raise EventError("private 事件必须有 actor_id")
        if self.scope is EventScope.PARTICIPANT and not self.participants:
            raise EventError("participant 事件必须至少有一个 participant")
        if self.scope is EventScope.CHANNEL and self.channel_id is None:
            raise EventError("channel 事件必须有 channel_id")
        if self.scope is EventScope.LOCATION and self.location_id is None:
            raise EventError("location 事件必须有 location_id")

    def _validate_type(self) -> None:
        if self.type is EventType.DIALOGUE_SPOKEN:
            self._require_actor()
            self._require_text()
            if self.location_id is None and self.channel_id is None:
                raise EventError(
                    "dialogue.spoken 必须落在某个 location_id 或 channel_id 上"
                )
        elif self.type is EventType.MESSAGE_SENT:
            self._require_actor()
            self._require_text()
            if self.channel_id is None:
                raise EventError("message.sent 必须有 channel_id")
        elif self.type in (
            EventType.PRESENCE_JOINED_CHANNEL,
            EventType.PRESENCE_LEFT_CHANNEL,
        ):
            self._require_actor()
            if self.channel_id is None:
                raise EventError(f"{self.type.value} 必须有 channel_id")
        elif self.type is EventType.WORLD_TIME_ADVANCED:
            if self.actor_id is not None:
                raise EventError("world.time_advanced 是世界事件，不能有 actor_id")
            minutes = self.payload.get("minutes")
            if isinstance(minutes, bool) or not isinstance(minutes, int):
                raise EventError("world.time_advanced 的 payload.minutes 必须是整数")
            if minutes <= 0:
                raise EventError("world.time_advanced 的 payload.minutes 必须大于 0")
        elif self.type is EventType.CHARACTER_LOCATION_CHANGED:
            self._require_actor()
            if self.location_id is None:
                raise EventError("character.location_changed 必须有目标 location_id")
            # 出发地是可选的：FIX-46 之前的历史里没有它，重放必须照样成立。
            # 有它的时候，原地的人才能感知到"ta 离开了"（见 exposure/rules.py）。
            extra = set(self.payload) - {MOVE_ORIGIN_KEY}
            if extra:
                raise EventError(
                    "character.location_changed 的 payload 只能包含 "
                    f"{MOVE_ORIGIN_KEY}，多了 {sorted(extra)}"
                )
            if MOVE_ORIGIN_KEY in self.payload:
                origin = self.payload[MOVE_ORIGIN_KEY]
                if not isinstance(origin, str) or not origin:
                    raise EventError(
                        f"character.location_changed 的 payload.{MOVE_ORIGIN_KEY} "
                        "必须是非空字符串"
                    )
                if origin == self.location_id:
                    raise EventError("character.location_changed 的出发地不能等于目的地")
        elif self.type is EventType.CHARACTER_ACTIVITY_CHANGED:
            self._require_actor()
            if self.scope is not EventScope.PRIVATE:
                raise EventError("character.activity_changed 必须是 private 事件")
            if self.participants or self.location_id is not None or self.channel_id is not None:
                raise EventError(
                    "character.activity_changed 不接受 participants、地点或频道锚点"
                )
            if set(self.payload) != {"activity"}:
                raise EventError(
                    "character.activity_changed 的 payload 只能包含 activity"
                )
            activity = self.payload.get("activity")
            if not isinstance(activity, str) or not activity:
                raise EventError(
                    "character.activity_changed 的 payload.activity 必须是非空字符串"
                )
        elif self.type in PICSHARE_EVENT_TYPES:
            self._validate_picshare_shape()
        elif self.type in AUTHORITY_EVENT_TYPES:
            self._validate_authority_shape()

    def _validate_picshare_shape(self) -> None:
        """Picshare 四种异步事件的严格形状与白名单校验。"""
        name = self.type.value
        self._require_actor()
        if self.participants or self.location_id is not None or self.channel_id is not None:
            raise EventError(f"{name} 不接受 participants、地点或频道锚点")
        if self.type is EventType.PICSHARE_BROWSED:
            if self.scope is not EventScope.PRIVATE:
                raise EventError("picshare.browsed 的 scope 必须是 private")
            if set(self.payload) != {"seen_posts", "own_updates"}:
                raise EventError(
                    "picshare.browsed 的 payload 键必须正好是 own_updates、seen_posts"
                )
            validate_browse_payload_shape(
                self.payload["seen_posts"],
                self.payload["own_updates"],
                error=EventError,
            )
            return

        if self.scope is not EventScope.PUBLIC:
            raise EventError(f"{name} 的 scope 必须是 public")
        try:
            if self.type is EventType.PICSHARE_POSTED:
                keys = set(self.payload)
                if not {"post_id", "account_id", "text"}.issubset(keys):
                    raise EventError("picshare.posted 缺少必填 payload 键（post_id/account_id/text）")
                extra = keys - {"post_id", "account_id", "text", "title"}
                if extra:
                    raise EventError(f"picshare.posted 不接受 payload 键: {sorted(extra)}")
                validate_picshare_post_id(self.payload["post_id"])
                validate_social_account_id(self.payload["account_id"])
                self._require_text()
                if "title" in self.payload and self.payload["title"] is not None:
                    title = self.payload["title"]
                    if not isinstance(title, str) or not title.strip():
                        raise EventError("picshare.posted 的 payload.title 必须是非空字符串")
            elif self.type is EventType.PICSHARE_REPLIED:
                if set(self.payload) != {"post_id", "account_id", "reply_to_post_id", "text"}:
                    raise EventError(
                        "picshare.replied 的 payload 键必须正好是 account_id、post_id、reply_to_post_id、text"
                    )
                validate_picshare_post_id(self.payload["post_id"])
                validate_social_account_id(self.payload["account_id"])
                validate_picshare_post_id(self.payload["reply_to_post_id"])
                if self.payload["post_id"] == self.payload["reply_to_post_id"]:
                    raise EventError("picshare.replied 不能回复自己")
                self._require_text()
            elif self.type is EventType.PICSHARE_LIKED:
                if set(self.payload) != {"target_post_id"}:
                    raise EventError("picshare.liked 的 payload 键必须正好是 target_post_id")
                validate_picshare_post_id(self.payload["target_post_id"])
        except PicshareError as e:
            raise EventError(str(e)) from None

    def _validate_authority_shape(self) -> None:
        """权威操作的形状：世界级、无锚点、payload 白名单。内容合不合法由提交边界对着世界判。"""
        name = self.type.value
        if self.actor_id is not None or self.participants:
            raise EventError(f"{name} 是世界级操作，不能有 actor 或 participants")
        if self.location_id is not None or self.channel_id is not None:
            # 入住的落点只放在类型化 payload 里：顶层锚点会被曝光规则当成"在哪发生"。
            raise EventError(f"{name} 的顶层 location_id / channel_id 必须为空")
        if self.scope is not EventScope.PUBLIC:
            raise EventError(f"{name} 的 scope 必须是 public（不可感知由类型决定）")
        keys = _AUTHORITY_PAYLOAD_KEYS[self.type]
        if set(self.payload) != keys:
            raise EventError(
                f"{name} 的 payload 键必须正好是 {'、'.join(sorted(keys))}，"
                f"收到 {'、'.join(sorted(map(str, self.payload))) or '空'}"
            )
        operation_id = self.payload["operation_id"]
        if not isinstance(operation_id, str) or not operation_id:
            raise EventError(f"{name} 的 payload.operation_id 必须是非空字符串")
        if not isinstance(self.payload["envelope"], Mapping):
            raise EventError(f"{name} 的 payload.envelope 必须是字典")

    def _require_actor(self) -> None:
        if self.actor_id is None:
            raise EventError(f"{self.type.value} 必须有 actor_id")

    def _require_text(self) -> None:
        text = self.payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise EventError(f"{self.type.value} 的 payload.text 必须是非空字符串")

    # ── 序列化 ──────────────────────────────────────────────────────────
    def to_dict(self) -> Dict:
        """完整公开形状；返回值是全新的可变结构，改它影响不到事件本身。"""
        return {
            "event_id": self.event_id,
            "type": self.type.value,
            "occurred_at": self.occurred_at.isoformat(),
            "scope": self.scope.value,
            "actor_id": self.actor_id,
            "participants": list(self.participants),
            "location_id": self.location_id,
            "channel_id": self.channel_id,
            "payload": _thaw(self.payload),
            "provenance": _thaw(self.provenance),
            "causation_id": self.causation_id,
            "correlation_id": self.correlation_id,
        }

    @classmethod
    def from_dict(cls, payload: Dict) -> "Event":
        return cls(
            event_id=payload["event_id"],
            type=payload["type"],
            occurred_at=datetime.fromisoformat(payload["occurred_at"]),
            scope=payload["scope"],
            actor_id=payload.get("actor_id"),
            participants=tuple(payload.get("participants", ())),
            location_id=payload.get("location_id"),
            channel_id=payload.get("channel_id"),
            payload=payload.get("payload", {}),
            provenance=payload.get("provenance", {}),
            causation_id=payload.get("causation_id"),
            correlation_id=payload.get("correlation_id"),
        )
