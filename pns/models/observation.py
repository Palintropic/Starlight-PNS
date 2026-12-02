# pns/models/observation.py — 事件在单个角色视角下的投影
#
# Observation 是"这个角色感知到了什么"，不是"世界上发生了什么"（那是 Event），
# 也不是"这个角色记住了什么"（那是 Memory，后续阶段）。三者必须分开：
#
#     世界历史  ≠  角色观察  ≠  角色记忆
#
# 一条观察里只允许出现该角色确实感知得到的信息。事件里那些属于系统侧的字段
# —— provenance（哪个模型生成的、Router 打了几分、是不是 OOC）、correlation_id、
# causation_id —— 一律不进观察：系统过程不等于角色经验。
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Iterable, Iterator, List, Mapping, Optional, Set, Tuple

from pns.models.exposure import ExposureReason
from pns.models.frozen import freeze_json_value, thaw_json_value


# 离场的感知类型：一条 character.location_changed 在出发地的人那里的样子（FIX-46）。
# 它只出现在观察里，不是 EventType，不能被提交。
DEPARTED_PERCEIVED_TYPE = "character.departed"

# 不等于自身事件类型的感知类型 → 它只能来自的那种事件类型。没登记的感知类型
# 必须与事件类型相同；存档校验按这张表把观察对回事件。
PERCEIVED_EVENT_TYPES: Dict[str, str] = {
    DEPARTED_PERCEIVED_TYPE: "character.location_changed",
}


def event_type_for_perceived(perceived_type) -> Optional[str]:
    """这个感知类型应该对应的事件类型；默认就是它自己。"""
    return PERCEIVED_EVENT_TYPES.get(perceived_type, perceived_type)


class ObservationError(ValueError):
    """观察记录自身不合法（缺 ID、未知理由码、perceived 非法等）。"""


@dataclass(frozen=True)
class Observation:
    """一条已提交事件在某个角色感知里的样子。"""

    source_event_id: str
    observer_id: str
    reason: ExposureReason
    observed_at: datetime
    perceived: Mapping = field(default_factory=dict)

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        if not isinstance(self.source_event_id, str) or not self.source_event_id:
            raise ObservationError("source_event_id 必须是非空字符串")
        if not isinstance(self.observer_id, str) or not self.observer_id:
            raise ObservationError("observer_id 必须是非空字符串")
        try:
            reason = ExposureReason(self.reason)
        except ValueError:
            raise ObservationError(f"未知的曝光理由码: {self.reason!r}") from None
        if not reason.exposed:
            # 没被曝光却生成了观察，是这一层最严重的错误：角色会"知道"一件
            # 它感知不到的事。这里直接拦死，不留一条靠调用方自觉的路。
            raise ObservationError(
                f"理由码 {reason.value} 表示未曝光，不能据此生成观察"
            )
        set_(self, "reason", reason)
        if not isinstance(self.observed_at, datetime):
            raise ObservationError("observed_at 必须是 datetime（模拟时钟时间）")
        if not isinstance(self.perceived, Mapping):
            raise ObservationError("perceived 必须是字典")
        set_(
            self,
            "perceived",
            freeze_json_value(self.perceived, path="perceived", error=ObservationError),
        )

    def __hash__(self) -> int:
        # 同 ExposureDecision：perceived 冻结后不可哈希，身份是 (事件, 观察者)。
        return hash((self.source_event_id, self.observer_id))

    @property
    def observation_id(self) -> str:
        """这条观察的身份：由 (观察者, 事件) 推导，不另存一个字段。

        记忆层要指回"我是从哪条观察记住这件事的"，而观察的身份本来就是这一对
        （日志对它有唯一性约束）。推导而不是新增字段，是为了让存档往返之后它
        还是同一个 ID，也不会出现"存了个 ID 却跟字段对不上"的记录。
        """
        return f"{self.observer_id}@{self.source_event_id}"

    @property
    def is_self_observation(self) -> bool:
        return self.reason is ExposureReason.SELF_ACTION

    def render_line(self) -> Optional[str]:
        """渲染成遗留角色历史里的那一行；不是台词类观察就返回 None。

        放在模型上而不是运行时投影层，是为了让 SessionState 能在不反向依赖
        pns.runtime 的前提下，把兼容用的角色历史真正**从观察推导出来**，
        而不是另起一套按角色 ID 复制文本的逻辑。
        """
        text = self.perceived.get("text")
        if not isinstance(text, str) or not text:
            return None
        speaker = self.perceived.get("char_name") or self.perceived.get("actor_id")
        return f"{speaker}：{text}" if speaker else text

    def to_dict(self) -> Dict:
        return {
            "source_event_id": self.source_event_id,
            "observer_id": self.observer_id,
            "reason": self.reason.value,
            "observed_at": self.observed_at.isoformat(),
            "perceived": thaw_json_value(self.perceived),
        }

    @classmethod
    def from_dict(cls, payload: Dict) -> "Observation":
        return cls(
            source_event_id=payload["source_event_id"],
            observer_id=payload["observer_id"],
            reason=payload["reason"],
            observed_at=datetime.fromisoformat(payload["observed_at"]),
            perceived=payload.get("perceived", {}),
        )


class ObservationLog:
    """会话里所有角色观察的只追加日志。

    按角色分流的读取接口在这里，但存储是一条时间线：观察之间的先后顺序
    本身就是信息，按角色拆成几个列表反而会把它丢掉。
    """

    def __init__(self, observations: Iterable[Observation] = ()):
        self._observations: List[Observation] = []
        # (事件, 观察者) → 日志位置。记忆层按来源观察的位置判世界事实先后（FIX-46）。
        self._keys: Dict[Tuple[str, str], int] = {}
        for observation in observations:
            self._append(observation)

    # ── 写入（只供提交边界使用） ────────────────────────────────────────
    def _append(self, observation: Observation) -> int:
        if not isinstance(observation, Observation):
            raise ObservationError("只能向观察日志追加 Observation")
        key = (observation.source_event_id, observation.observer_id)
        if key in self._keys:
            raise ObservationError(
                "观察日志里已存在事件 "
                f"'{observation.source_event_id}' 对角色 "
                f"'{observation.observer_id}' 的观察"
            )
        self._observations.append(observation)
        self._keys[key] = len(self._observations) - 1
        return len(self._observations) - 1

    def _rollback_to(self, length: int) -> None:
        if not isinstance(length, int) or isinstance(length, bool):
            raise ObservationError("回滚长度必须是整数")
        if length < 0 or length > len(self._observations):
            raise ObservationError(f"回滚长度越界: {length}")
        del self._observations[length:]
        self._keys = {
            (observation.source_event_id, observation.observer_id): index
            for index, observation in enumerate(self._observations)
        }

    # ── 读取 ────────────────────────────────────────────────────────────
    def __len__(self) -> int:
        return len(self._observations)

    def __iter__(self) -> Iterator[Observation]:
        return iter(tuple(self._observations))

    def observations(self) -> Tuple[Observation, ...]:
        return tuple(self._observations)

    def for_character(self, character_id: str) -> Tuple[Observation, ...]:
        """某个角色按感知顺序看到的一切 —— 后续记忆管线的唯一入口。"""
        return tuple(o for o in self._observations if o.observer_id == character_id)

    def for_character_since(
        self, character_id: str, position: int
    ) -> Tuple[Observation, ...]:
        """某个角色在日志位置 position（含）之后感知到的一切。

        位置是全局日志下标：日志只追加、不分卷、不压缩，所以同一分钟里的先后
        在存档往返之后仍然可以重建，不用拿分钟精度的 observed_at 去比。
        """
        if isinstance(position, bool) or not isinstance(position, int) or position < 0:
            raise ObservationError(f"观察日志位置必须是非负整数，收到 {position!r}")
        return tuple(
            o for o in self._observations[position:] if o.observer_id == character_id
        )

    def latest_nonempty_picshare_browse_index(
        self, character_id: str, after_index: int = -1
    ) -> Optional[int]:
        """返回全局下标严格大于 after_index 的最新非空 picshare.browsed 观察下标。"""
        if isinstance(after_index, bool) or not isinstance(after_index, int) or after_index < -1:
            raise ObservationError(f"after_index 必须是 >= -1 的整数，收到 {after_index!r}")
        for idx in range(len(self._observations) - 1, after_index, -1):
            obs = self._observations[idx]
            if obs.observer_id != character_id:
                continue
            perceived = obs.perceived
            if perceived.get("type") != "picshare.browsed":
                continue
            if perceived.get("seen_posts") or perceived.get("own_updates"):
                return idx
        return None

    def position_of(self, observer_id: str, source_event_id: str) -> int:
        """这条观察在日志里的位置。

        日志按提交顺序追加（会话恢复时核对来源事件序号单调不减），所以同一个
        观察者的两条观察，位置大的那条就是后发生的那件事 —— 而且这是这个角色
        自己的经历顺序，用它判先后不必去读全知的世界历史。
        """
        try:
            return self._keys[(source_event_id, observer_id)]
        except (KeyError, TypeError):
            raise ObservationError(
                f"观察日志里没有事件 '{source_event_id}' 对角色 '{observer_id}' 的观察"
            ) from None

    def for_event(self, event_id: str) -> Tuple[Observation, ...]:
        return tuple(o for o in self._observations if o.source_event_id == event_id)

    def observers_of(self, event_id: str) -> Tuple[str, ...]:
        return tuple(o.observer_id for o in self.for_event(event_id))

    def find(self, observer_id: str, source_event_id: str) -> Optional[Observation]:
        """某个角色对某条事件的观察；同一对只会有一条，没有就返回 None。

        记忆层用它来确认一条观察确实是本会话产出的那一条 —— 手工拼出来的
        观察不该能长出记忆。
        """
        for observation in self._observations:
            if (
                observation.observer_id == observer_id
                and observation.source_event_id == source_event_id
            ):
                return observation
        return None

    # ── 序列化 ──────────────────────────────────────────────────────────
    def to_dict(self) -> Dict:
        return {"observations": [o.to_dict() for o in self._observations]}

    @classmethod
    def from_dict(cls, payload: Dict) -> "ObservationLog":
        if not isinstance(payload, dict):
            raise ObservationError("观察日志必须是字典")
        entries = payload.get("observations", [])
        if not isinstance(entries, list):
            raise ObservationError("观察日志的 observations 必须是数组")
        return cls(Observation.from_dict(entry) for entry in entries)
