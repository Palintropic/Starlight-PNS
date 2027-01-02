# tests/test_log_lookups.py — EventStore.get 与 ObservationLog.find 走索引。
#
# 恢复世界时每条 Agency 记录和记忆都要按 ID 查一次来源。逐条扫历史会让恢复
# 时间随世界寿命一起涨，所以这里守两件事：结果跟逐条扫一模一样（追加、回滚、
# 重建之后都是），而且查找时一次都不遍历日志。
#
# 运行: python -m unittest tests.test_log_lookups -v
import unittest
from datetime import datetime, timedelta

from pns.models.event import Event, EventScope, EventType
from pns.models.event_store import EventStore, EventStoreError
from pns.models.exposure import ExposureReason
from pns.models.observation import Observation, ObservationLog

T0 = datetime(2027, 1, 2, 8, 0)
OBSERVERS = ("ena", "mizuki")


def _event(n: int, text: str = "") -> Event:
    return Event(
        type=EventType.DIALOGUE_SPOKEN,
        occurred_at=T0 + timedelta(minutes=n),
        scope=EventScope.LOCATION,
        actor_id="mizuki",
        location_id="mizuki_room",
        payload={"text": text or f"line {n}"},
        event_id=f"e{n}",
    )


def _observation(n: int, observer: str, text: str = "") -> Observation:
    return Observation(
        source_event_id=f"e{n}",
        observer_id=observer,
        observed_at=T0 + timedelta(minutes=n),
        reason=ExposureReason.SAME_LOCATION,
        perceived={"type": "dialogue.spoken", "text": text or f"line {n}"},
    )


class _NoScan(list):
    """按下标取可以，遍历就失败。"""

    def __iter__(self):
        raise AssertionError("查找不该遍历日志")


class EventLookupTests(unittest.TestCase):
    def setUp(self):
        self.store = EventStore(_event(n) for n in range(6))

    def test_get_returns_the_same_event_a_scan_would(self):
        for event in self.store.events():
            self.assertIs(self.store.get(event.event_id), event)

    def test_unknown_or_unusable_ids_are_refused(self):
        for bad in ("nope", "", None, ["e1"]):
            with self.subTest(bad=bad), self.assertRaises(EventStoreError):
                self.store.get(bad)

    def test_get_follows_a_rollback_and_a_reused_id(self):
        self.store._rollback_to(3)
        with self.assertRaises(EventStoreError):
            self.store.get("e3")
        replacement = _event(3, "said again")
        self.store._append(replacement)
        self.assertIs(self.store.get("e3"), replacement)
        self.assertEqual(self.store.get("e2").payload["text"], "line 2")

    def test_get_works_after_an_archive_round_trip(self):
        restored = EventStore.from_dict(self.store.to_dict())
        for event in self.store.events():
            self.assertEqual(restored.get(event.event_id), event)

    def test_get_never_walks_the_history(self):
        last = self.store.events()[-1]
        self.store._events = _NoScan(self.store._events)
        self.assertIs(self.store.get("e5"), last)
        with self.assertRaises(EventStoreError):
            self.store.get("nope")


class ObservationLookupTests(unittest.TestCase):
    def setUp(self):
        self.log = ObservationLog(
            _observation(n, who) for n in range(4) for who in OBSERVERS
        )

    def test_find_returns_the_same_observation_a_scan_would(self):
        for observation in self.log.observations():
            self.assertIs(
                self.log.find(observation.observer_id, observation.source_event_id),
                observation,
            )

    def test_a_pair_that_was_never_observed_gives_none(self):
        for observer, event in (
            ("kanade", "e1"),
            ("ena", "nope"),
            # 参数写反了也不该碰巧找到。
            ("e1", "ena"),
            (None, "e1"),
            (["ena"], "e1"),
        ):
            with self.subTest(observer=observer, event=event):
                self.assertIsNone(self.log.find(observer, event))

    def test_find_follows_a_rollback_and_a_reused_pair(self):
        # 停在 e2 的两条观察中间：同一条事件，一个还在、一个没了。
        self.log._rollback_to(5)
        self.assertIsNotNone(self.log.find("ena", "e2"))
        self.assertIsNone(self.log.find("mizuki", "e2"))
        replacement = _observation(2, "mizuki", "heard again")
        self.log._append(replacement)
        self.assertIs(self.log.find("mizuki", "e2"), replacement)

    def test_find_works_after_an_archive_round_trip(self):
        restored = ObservationLog.from_dict(self.log.to_dict())
        for observation in self.log.observations():
            self.assertEqual(
                restored.find(observation.observer_id, observation.source_event_id),
                observation,
            )

    def test_find_never_walks_the_log(self):
        last = self.log.observations()[-1]
        self.log._observations = _NoScan(self.log._observations)
        self.assertIs(self.log.find("mizuki", "e3"), last)
        self.assertIsNone(self.log.find("kanade", "e3"))


if __name__ == "__main__":
    unittest.main()
