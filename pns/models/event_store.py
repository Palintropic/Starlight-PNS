# pns/models/event_store.py — 客观世界历史
#
# 一个会话只有一份 EventStore，只追加、不改写。它是"发生过什么"的权威记录，
# 与"某个角色知道什么"是两件事：事件不会被复制进角色历史，角色记忆要等
# 后续阶段的 Observation 通道，不从这里直接读。
#
# 排序策略是显式的：事件的模拟时间不允许倒退，时间相同的事件按追加顺序排列。
# 因此追加顺序本身就是确定的世界历史顺序，不需要事后再排序。
from bisect import bisect_left
from datetime import datetime
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from pns.models.event import Event, EventType


class EventStoreError(ValueError):
    """对事件历史的非法操作（重复 ID、时间倒流、回滚越界等）。"""


class EventStore:
    """一个会话里唯一一份只追加的已提交事件历史。

    对外只提供读取；带下划线的写入/回滚方法只供 runtime 提交事务使用。
    """

    def __init__(self, events: Iterable[Event] = ()):
        self._events: List[Event] = []
        # event_id → 序号。记忆层按来源事件的序号判事实先后（FIX-46），每次召回
        # 都要问，线性扫描会让成本随世界寿命一起涨。
        self._ids: Dict[str, int] = {}
        # 不是时间推进的那些事件的序号，升序。时间推进每模拟分钟一条，占了历史的
        # 大头；看板每几秒要一次"最近的 N 条别的事件"，没有这份索引就得把整份
        # 历史拷一遍再倒着扫。
        self._non_clock: List[int] = []
        for event in events:
            self._append(event)

    # ── 追加 ────────────────────────────────────────────────────────────
    def _check_can_append(self, event: Event) -> None:
        """提交前的纯校验：只看能不能追加，不改任何状态。"""
        if not isinstance(event, Event):
            raise EventStoreError("只能向世界历史追加 Event")
        if event.event_id in self._ids:
            raise EventStoreError(f"重复的 event_id: {event.event_id}")
        if self._events and event.occurred_at < self._events[-1].occurred_at:
            raise EventStoreError(
                f"世界历史不能倒流：事件 '{event.event_id}' 的时间 "
                f"{event.occurred_at.isoformat()} 早于上一条 "
                f"{self._events[-1].occurred_at.isoformat()}"
            )

    def _append(self, event: Event) -> int:
        """提交边界内部追加一条已验证事件，返回它的序号。"""
        self._check_can_append(event)
        self._events.append(event)
        sequence = len(self._events) - 1
        self._ids[event.event_id] = sequence
        if event.type is not EventType.WORLD_TIME_ADVANCED:
            self._non_clock.append(sequence)
        return sequence

    def _rollback_to(self, length: int) -> None:
        """中止一次进行中的提交时回退到之前的长度。

        这不是"编辑历史"的接口 —— 只有提交事务在失败路径上才允许调用它，
        已经成功提交的事件不会被任何正常路径删掉。
        """
        if not isinstance(length, int) or isinstance(length, bool):
            raise EventStoreError("回滚长度必须是整数")
        if length < 0 or length > len(self._events):
            raise EventStoreError(f"回滚长度越界: {length}")
        for event in self._events[length:]:
            self._ids.pop(event.event_id, None)
        del self._events[length:]
        del self._non_clock[bisect_left(self._non_clock, length):]

    # ── 读取 ────────────────────────────────────────────────────────────
    def __len__(self) -> int:
        return len(self._events)

    def __iter__(self) -> Iterator[Event]:
        return iter(tuple(self._events))

    def has(self, event_id: str) -> bool:
        return event_id in self._ids

    def events(self) -> Tuple[Event, ...]:
        """按世界历史顺序返回全部事件（元组，外部改不动内部列表）。"""
        return tuple(self._events)

    def get(self, event_id: str) -> Event:
        for event in self._events:
            if event.event_id == event_id:
                return event
        raise EventStoreError(f"未知的 event_id: {event_id}")

    def sequence_of(self, event_id: str) -> int:
        try:
            return self._ids[event_id]
        except (KeyError, TypeError):
            raise EventStoreError(f"未知的 event_id: {event_id}") from None

    def latest(self) -> Optional[Event]:
        return self._events[-1] if self._events else None

    def first(self) -> Optional[Event]:
        return self._events[0] if self._events else None

    def recent_non_clock(self, limit: int) -> Tuple[Tuple[int, Event], ...]:
        """最近 `limit` 条不是时间推进的事件，带全历史序号，旧的在前。

        成本只跟 `limit` 有关，跟世界活了多久无关。
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise EventStoreError("limit 必须是非负整数")
        if limit == 0:
            return ()
        return tuple((seq, self._events[seq]) for seq in self._non_clock[-limit:])

    def since(self, occurred_at: datetime) -> Tuple[Event, ...]:
        """`occurred_at` 那一刻及之后的事件，按世界历史顺序。

        追加时时间不允许倒退（见 _check_can_append），所以从尾部往回扫、遇到
        第一条更早的就停是完备的：不可能有更早的事件排在更晚的后面。代价因此
        只跟窗口内的事件条数有关，而不是整段历史的长度 —— 调用方每次推进都会
        问一次这个问题（"这个角色在当前时段里有没有发生过状态变更"），拿整份
        历史的副本去回答它，会让每一次推进的成本随世界寿命一起涨。
        """
        if not isinstance(occurred_at, datetime):
            raise EventStoreError("since() 需要一个 datetime")
        cut = len(self._events)
        while cut > 0 and self._events[cut - 1].occurred_at >= occurred_at:
            cut -= 1
        return tuple(self._events[cut:])

    def newest_first(self) -> Iterator[Event]:
        """从最近一条往回逐条给，不复制历史。用来找"上一次……是什么时候"。

        成本只跟找到为止走过的条数有关。迭代期间不许追加。
        """
        return reversed(self._events)

    def by_type(self, event_type) -> Tuple[Event, ...]:
        return tuple(event for event in self._events if event.type == event_type)

    # ── 序列化 ──────────────────────────────────────────────────────────
    def to_dict(self, start: int = 0) -> Dict:
        """安全序列化：每条事件都是新的可变结构，序号即世界历史顺序。

        `start` 只给分卷存档用：已经封存进分卷的前缀不必每次 checkpoint 都重新
        序列化一遍。序号仍是全历史里的序号，所以结果不是一份能单独恢复的历史。
        """
        if isinstance(start, bool) or not isinstance(start, int):
            raise EventStoreError("序列化起点必须是整数")
        if start < 0 or start > len(self._events):
            raise EventStoreError(f"序列化起点越界: {start}")
        return {
            "events": [
                {"sequence": index, **self._events[index].to_dict()}
                for index in range(start, len(self._events))
            ]
        }

    @classmethod
    def from_dict(cls, payload: Dict) -> "EventStore":
        if not isinstance(payload, dict):
            raise EventStoreError("事件历史必须是字典")
        entries = payload.get("events", [])
        if not isinstance(entries, list):
            raise EventStoreError("事件历史的 events 必须是数组")

        restored = []
        for expected, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise EventStoreError(f"事件历史第 {expected} 项必须是字典")
            sequence = entry.get("sequence")
            if (
                not isinstance(sequence, int)
                or isinstance(sequence, bool)
                or sequence != expected
            ):
                raise EventStoreError(
                    f"事件历史 sequence 不连续：第 {expected} 项收到 {sequence!r}"
                )
            restored.append(Event.from_dict(entry))
        return cls(restored)
