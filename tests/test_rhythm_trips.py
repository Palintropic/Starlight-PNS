# tests/test_rhythm_trips.py — 作息的行程与频道（WORLD-1 设计 §4、§12.5–§12.6）。
#
# 内容侧（构建内容快照时就拒绝）：
#   1. 作息声明的频道必须存在，而且角色是它的成员；
#   2. 一整天（含跨零点）的每一次换地方，路都走得通、时间排得下；
#   3. commuting 不能写进作息表：路上的时间由行程算出来。
# 运行时（逐边界推进）：
#   4. 按时出门、准点到；每一跳只到相邻地点，间隔不少于路程；晚出门就晚到；
#   5. 段内别人做的决定压过行程；走不到的段记一次处置，之后不再重试；
#   6. 频道进出由作息管理，只在段开始时发生；
#   7. next_boundary_after 与规划同源：给出的每个时刻都真的会发生点什么。
#
# 运行: python -m unittest discover -s tests -p test_rhythm_trips.py
import unittest
from datetime import datetime, timedelta

from grants_support import grant_everything
from pns.models.event import Event, EventScope, EventType
from pns.models.location import Connection, Location, LocationGraph
from pns.models.session import SessionState
from pns.models.world_state import ActivityKind, WorldState
from pns.runtime.autonomy.audit import ScriptedAuditor
from pns.runtime.autonomy.coordinator import AutonomousRuntime
from pns.runtime.event_commit import (
    EventCommitError,
    _commit_rhythm_event,
    _commit_session_event,
    commit_event,
    commit_session_event,
)
from pns.runtime.rhythm import RhythmDirector
from pns.world.channels import build_default_channel_registry
from pns.world.grants import (
    GrantError,
    parse_access_grants,
    require_rhythm_channels_joinable,
    require_rhythm_trips_fit,
)
from pns.world.locations import build_default_location_graph
from pns.world.rhythm import (
    DailyRhythm,
    RhythmError,
    RhythmSegment,
    parse_daily_rhythm,
    parse_day_minute,
)

LOCATIONS = build_default_location_graph()
CHANNELS = build_default_channel_registry()

MIZUKI_GRANTS = parse_access_grants(
    {
        "locations": [
            {"location_id": "mizuki_home", "role": "household"},
            {"location_id": "mizuki_home_room", "role": "household"},
            {"location_id": "kamiyama_high", "role": "student"},
            {"location_id": "clothing_store_floor", "role": "staff"},
        ],
        "channels": ["nightcord"],
    },
    character_id="mizuki",
    locations=LOCATIONS,
    channels=CHANNELS,
)


def _rhythm(*entries):
    return parse_daily_rhythm(
        [dict(entry, source="inferred") for entry in entries],
        character_id="mizuki",
        locations=LOCATIONS,
        channels=CHANNELS,
    )


class ContentChannelTests(unittest.TestCase):
    def test_an_unknown_channel_is_rejected_at_parse(self):
        with self.assertRaises(RhythmError):
            _rhythm({"at": "01:00", "activity": "online_chatting", "channel_id": "discord"})

    def test_a_non_member_channel_is_rejected_at_build(self):
        rhythm = _rhythm(
            {"at": "01:00", "activity": "online_chatting", "channel_id": "nightcord"},
            {"at": "04:00", "activity": "resting"},
        )
        require_rhythm_channels_joinable(rhythm, MIZUKI_GRANTS)
        with self.assertRaises(GrantError):
            require_rhythm_channels_joinable(rhythm, None)

    def test_segments_differing_only_by_channel_are_distinct(self):
        _rhythm(
            {"at": "01:00", "activity": "online_chatting", "channel_id": "nightcord"},
            {"at": "04:00", "activity": "online_chatting"},
        )

    def test_commuting_is_not_an_authored_activity(self):
        with self.assertRaises(RhythmError):
            _rhythm({"at": "08:00", "activity": "commuting"})


class ContentTripFeasibilityTests(unittest.TestCase):
    def test_the_shipped_mizuki_day_fits(self):
        rhythm = _rhythm(
            {"at": "01:00", "activity": "online_chatting", "location_id": "mizuki_home_room"},
            {"at": "04:00", "activity": "resting", "location_id": "mizuki_home_room"},
            {"at": "12:00", "activity": "studying", "location_id": "kamiyama_high"},
            {"at": "15:00", "activity": "working_part_time", "location_id": "clothing_store_floor"},
            {"at": "19:00", "activity": "idle", "location_id": "mizuki_home_room"},
        )
        require_rhythm_trips_fit(rhythm, MIZUKI_GRANTS, LOCATIONS)

    def test_a_trip_longer_than_the_gap_is_rejected(self):
        # 房间 → 教室要 16 分钟，两段之间只有 10 分钟。
        rhythm = _rhythm(
            {"at": "07:50", "activity": "idle", "location_id": "mizuki_home_room"},
            {"at": "08:00", "activity": "studying", "location_id": "kamiyama_high"},
        )
        with self.assertRaises(GrantError) as caught:
            require_rhythm_trips_fit(rhythm, MIZUKI_GRANTS, LOCATIONS)
        self.assertIn("16", str(caught.exception))

    def test_the_wrap_around_midnight_is_checked_too(self):
        # 23:55 在学校，次日 00:05 要回到房间：跨零点只有 10 分钟。
        rhythm = _rhythm(
            {"at": "00:05", "activity": "resting", "location_id": "mizuki_home_room"},
            {"at": "23:55", "activity": "studying", "location_id": "kamiyama_high"},
        )
        with self.assertRaises(GrantError):
            require_rhythm_trips_fit(rhythm, MIZUKI_GRANTS, LOCATIONS)

    def test_an_unlocated_segment_keeps_the_previous_place(self):
        # 07:50 没写地点 = 仍在房间；到 08:00 的学校只有 10 分钟，照样排不下。
        rhythm = _rhythm(
            {"at": "07:00", "activity": "resting", "location_id": "mizuki_home_room"},
            {"at": "07:50", "activity": "idle"},
            {"at": "08:00", "activity": "studying", "location_id": "kamiyama_high"},
        )
        with self.assertRaises(GrantError):
            require_rhythm_trips_fit(rhythm, MIZUKI_GRANTS, LOCATIONS)

    def test_a_route_only_through_forbidden_places_is_rejected(self):
        # 没有学生授予：教室根本进不去，路也就不存在。
        no_school = parse_access_grants(
            {"locations": [{"location_id": "mizuki_home_room", "role": "household"},
                           {"location_id": "mizuki_home", "role": "household"}]},
            character_id="mizuki",
            locations=LOCATIONS,
            channels=CHANNELS,
        )
        rhythm = _rhythm(
            {"at": "07:00", "activity": "resting", "location_id": "mizuki_home_room"},
            {"at": "12:00", "activity": "studying", "location_id": "kamiyama_high"},
        )
        with self.assertRaises(GrantError):
            require_rhythm_trips_fit(rhythm, no_school, LOCATIONS)


def _segment(at, activity, location_id=None, channel_id=None):
    return RhythmSegment(
        at=parse_day_minute(at),
        activity=activity,
        location_id=location_id,
        channel_id=channel_id,
    )


SCHOOL_DAY = DailyRhythm(
    character_id="mizuki",
    segments=(
        _segment("01:00", ActivityKind.ONLINE_CHATTING, "mizuki_home_room", "nightcord"),
        _segment("04:00", ActivityKind.RESTING, "mizuki_home_room"),
        _segment("12:00", ActivityKind.STUDYING, "kamiyama_high"),
        _segment("15:00", ActivityKind.WORKING_PART_TIME, "clothing_store_floor"),
        _segment("19:00", ActivityKind.IDLE, "mizuki_home_room"),
    ),
)


def _runtime(clock, rhythm=SCHOOL_DAY, *, home_only=False, place="mizuki_home_room", align=True,
             graph=None):
    world = WorldState(
        clock=clock,
        locations=graph if graph is not None else build_default_location_graph(),
        channels=build_default_channel_registry(),
    )
    if home_only:
        world._grant_location("mizuki", "mizuki_home_room", "household")
        world._grant_location("mizuki", "mizuki_home", "household")
    else:
        grant_everything(world)
    world.place_character("mizuki", place)
    state = SessionState(session_id="s1", scene="gate", characters=["mizuki"])
    state.attach_world_state(world)
    state.initialize_runtime("开场")
    runtime = AutonomousRuntime(
        state, auditor=ScriptedAuditor(), rhythm=RhythmDirector({"mizuki": rhythm})
    )
    runtime.start()
    if align:
        # 跟正式世界的 bootstrap 一样：开局就按作息对齐（见 test_daily_rhythm._rig）。
        runtime.apply_rhythm()
    return state, runtime


def _reopened(state, rhythm):
    """存档恢复：从耐久状态重新打开。"""
    restored = SessionState.from_dict(state.to_dict())
    runtime = AutonomousRuntime(
        restored, auditor=ScriptedAuditor(), rhythm=RhythmDirector({"mizuki": rhythm})
    )
    runtime.start()
    return restored, runtime


def _fork():
    """a—b 十二分钟，a—c 六分钟，b→c 一分钟（单向，不然去 b 会绕 c 走）。"""
    roads = {"a": (("b", 12), ("c", 6)), "b": (("a", 12), ("c", 1)), "c": (("a", 6),)}
    return LocationGraph(
        [
            Location(
                location_id=name,
                name=name,
                connections=tuple(Connection(to, travel_minutes=m) for to, m in links),
                access={"public": True},
            )
            for name, links in roads.items()
        ]
    )


def _of(state, kind):
    return [event for event in state.events.events() if event.type is kind]


def t(hour, minute=0, day=27):
    return datetime(2026, 9, day, hour, minute)


class TripRuntimeTests(unittest.TestCase):
    def test_on_time_trip_departs_and_arrives_exactly(self):
        state, runtime = _runtime(t(11, 30))
        runtime.advance(40)  # → 12:10
        commuting = [
            e for e in _of(state, EventType.CHARACTER_ACTIVITY_CHANGED)
            if e.payload["activity"] == "commuting"
        ]
        self.assertEqual([e.occurred_at for e in commuting], [t(11, 44)])
        hops = _of(state, EventType.CHARACTER_LOCATION_CHANGED)
        self.assertEqual(
            [(e.location_id, e.occurred_at) for e in hops],
            [
                ("mizuki_home", t(11, 45)),
                ("city_streets", t(11, 57)),
                ("kamiyama_high_gate", t(11, 58)),
                ("kamiyama_high", t(12, 0)),
            ],
        )
        self.assertIs(state.world_state.activity_of("mizuki").kind, ActivityKind.STUDYING)
        self.assertEqual(state.world_state.activity_of("mizuki").since, t(12, 0))

    def test_a_late_start_arrives_late_without_compressing_the_road(self):
        # 世界在出发时刻之后才开始走：从现在出发，每一跳照样要走满路程。
        state, runtime = _runtime(t(11, 50), align=False)
        runtime.advance(30)  # → 12:20
        hops = _of(state, EventType.CHARACTER_LOCATION_CHANGED)
        departed = next(
            e.occurred_at for e in _of(state, EventType.CHARACTER_ACTIVITY_CHANGED)
            if e.payload["activity"] == "commuting"
        )
        self.assertEqual(departed, t(11, 51))  # 逾期就在下一分钟出门
        self.assertEqual(hops[-1].location_id, "kamiyama_high")
        self.assertEqual(hops[-1].occurred_at, departed + timedelta(minutes=16))

    def test_every_hop_is_adjacent_and_takes_its_time(self):
        state, runtime = _runtime(t(11, 0))
        runtime.advance(9 * 60)  # 走完上学、打工、回家三趟
        graph = state.world_state.locations
        position, since = "mizuki_home_room", None
        for hop in _of(state, EventType.CHARACTER_LOCATION_CHANGED):
            minutes = graph.travel_minutes(position, hop.location_id)
            self.assertIsNotNone(minutes, f"{position} → {hop.location_id} 是瞬移")
            if since is not None and hop.provenance["trip_leg"]:
                self.assertGreaterEqual(hop.occurred_at - since, timedelta(minutes=minutes))
            position, since = hop.location_id, hop.occurred_at
        self.assertEqual(position, "mizuki_home_room")

    def test_a_move_by_someone_else_mid_trip_abandons_the_trip(self):
        state, runtime = _runtime(t(11, 30))
        runtime.advance(20)  # 11:50：走在 city_streets 之前
        self.assertEqual(state.world_state.location_of("mizuki"), "mizuki_home")
        commit_session_event(
            state,
            Event(
                event_id="agency-move",
                type=EventType.CHARACTER_LOCATION_CHANGED,
                occurred_at=state.world_state.clock,
                scope=EventScope.LOCATION,
                actor_id="mizuki",
                location_id="mizuki_home_room",
            ),
        )
        runtime.advance(60)  # 12:50
        self.assertEqual(state.world_state.location_of("mizuki"), "mizuki_home_room")

    def _commuting_key(self, state):
        commuting = [
            e for e in _of(state, EventType.CHARACTER_ACTIVITY_CHANGED)
            if e.payload["activity"] == "commuting"
        ]
        return commuting[-1].provenance["segment_key"]

    def _idle(self, state, provenance):
        return Event(
            event_id="operator-idle",
            type=EventType.CHARACTER_ACTIVITY_CHANGED,
            occurred_at=state.world_state.clock,
            scope=EventScope.PRIVATE,
            actor_id="mizuki",
            payload={"activity": ActivityKind.IDLE.value},
            provenance=provenance,
        )

    def test_no_public_commit_can_borrow_the_rhythm_identity(self):
        # 审查 F6 / R2-F5：外部事件带上作息身份，作息就会把它当成自己的决定、
        # 把行程继续走下去。身份只由作息自己的提交入口签发，所有公开提交入口
        # （操作者入口、会话提交、底层提交）都拒绝它。
        state, runtime = _runtime(t(11, 30))
        runtime.advance(14)  # 11:44 出门
        key = self._commuting_key(state)
        before = len(state.events)
        entries = {
            "commit_external_event": runtime.commit_external_event,
            "commit_session_event": lambda event: commit_session_event(state, event),
            "commit_event": lambda event: commit_event(
                state.world_state, state.events, event
            ),
        }
        identities = {
            "segment_key": {"segment_key": key},
            "kind": {"kind": "daily_rhythm"},
            "trip_leg": {"trip_leg": 0},
            "full identity": {"kind": "daily_rhythm", "segment_key": key},
        }
        for entry, commit in entries.items():
            for label, provenance in identities.items():
                with self.subTest(entry=entry, identity=label):
                    with self.assertRaises(EventCommitError):
                        commit(self._idle(state, provenance))
        self.assertEqual(len(state.events), before)
        runtime.advance(1)  # 行程照常：11:45 到 mizuki_home
        self.assertEqual(state.world_state.location_of("mizuki"), "mizuki_home")

    def test_the_rhythm_entry_only_takes_rhythm_events(self):
        # 作息的内部提交入口不是一条能提交任意事件的后门。
        state, _unused = _runtime(t(11, 30))
        before = len(state.events)
        with self.assertRaises(EventCommitError):
            _commit_rhythm_event(state, self._idle(state, {}))
        self.assertEqual(len(state.events), before)

    def test_only_rhythm_events_carry_a_segment_key(self):
        # 第二道闸：即使一条带 key、却不是作息种类的事件进了历史（比如来自旧存档，
        # 这里走内部提交模拟），作息也把它当外部决定——行程停下，角色留在原地。
        state, runtime = _runtime(t(11, 30))
        runtime.advance(14)  # 11:44 出门，还在 mizuki_home_room
        key = self._commuting_key(state)
        _commit_session_event(state, self._idle(state, {"segment_key": key}))
        runtime.advance(1)  # 11:45：作息自己的话这一刻走到 mizuki_home
        self.assertEqual(state.world_state.location_of("mizuki"), "mizuki_home_room")
        self.assertIs(state.world_state.activity_of("mizuki").kind, ActivityKind.IDLE)

    def test_an_unreachable_segment_is_recorded_once_and_not_retried(self):
        # 没有学生授予：到不了学校。这一段沉默，记一次处置，不瞬移、不反复记。
        state, runtime = _runtime(t(11, 30), home_only=True)
        runtime.advance(60)  # → 12:30
        self.assertEqual(state.world_state.location_of("mizuki"), "mizuki_home_room")
        self.assertEqual(
            state.rhythm_dispositions, {"mizuki:12:00@2026-09-27T12:00:00"}
        )
        self.assertEqual(_of(state, EventType.CHARACTER_LOCATION_CHANGED), [])
        runtime.advance(60)
        self.assertEqual(len(state.rhythm_dispositions), 1)
        restored = SessionState.from_dict(state.to_dict())
        self.assertEqual(restored.rhythm_dispositions, state.rhythm_dispositions)

    def test_a_segment_that_takes_over_mid_trip_still_gets_there(self):
        # 上一段的行程没走完，下一段就接管了：人已经在路上，不会再有一条出门事件。
        rhythm = DailyRhythm(
            character_id="mizuki",
            segments=(
                _segment("04:00", ActivityKind.RESTING, "mizuki_home_room"),
                _segment("12:00", ActivityKind.STUDYING, "kamiyama_high"),
                _segment("12:20", ActivityKind.IDLE, "clothing_store_floor"),
            ),
        )
        state, runtime = _runtime(t(11, 58), rhythm, align=False)
        runtime.advance(90)  # → 13:28
        world = state.world_state
        self.assertEqual(world.location_of("mizuki"), "clothing_store_floor")
        self.assertIs(world.activity_of("mizuki").kind, ActivityKind.IDLE)
        commuting = [
            e for e in _of(state, EventType.CHARACTER_ACTIVITY_CHANGED)
            if e.payload["activity"] == "commuting"
        ]
        self.assertEqual(len(commuting), 1, "前提：换段时一直在路上")
        hops = _of(state, EventType.CHARACTER_LOCATION_CHANGED)
        self.assertNotEqual(
            commuting[0].provenance["segment_key"], hops[-1].provenance["segment_key"],
            "前提：换过段",
        )
        position, since = "mizuki_home_room", commuting[0].occurred_at
        for hop in hops:
            minutes = world.locations.travel_minutes(position, hop.location_id)
            self.assertGreaterEqual(hop.occurred_at - since, timedelta(minutes=minutes))
            position, since = hop.location_id, hop.occurred_at

    def test_a_decision_right_after_a_takeover_is_respected(self):
        # 接管的那一段没有自己的出门事件；第一跳之前别人做的决定照样要算数。
        rhythm = DailyRhythm(
            character_id="mizuki",
            segments=(
                _segment("01:00", ActivityKind.ONLINE_CHATTING, "mizuki_home_room", "nightcord"),
                _segment("04:00", ActivityKind.RESTING, "mizuki_home_room"),
                _segment("12:00", ActivityKind.STUDYING, "kamiyama_high"),
                _segment("12:23", ActivityKind.IDLE, "clothing_store_floor"),
                _segment("19:00", ActivityKind.RESTING, "mizuki_home_room"),
            ),
        )

        def decide(kind, **extra):
            return lambda clock: Event(
                event_id="someone-else", type=kind, occurred_at=clock, actor_id="mizuki", **extra
            )

        cases = {
            "活动": decide(
                EventType.CHARACTER_ACTIVITY_CHANGED,
                scope=EventScope.PRIVATE, payload={"activity": ActivityKind.IDLE.value},
            ),
            "地点": decide(
                EventType.CHARACTER_LOCATION_CHANGED,
                scope=EventScope.LOCATION, location_id="mizuki_home_room",
            ),
            "频道": decide(
                EventType.PRESENCE_JOINED_CHANNEL,
                scope=EventScope.CHANNEL, channel_id="nightcord",
            ),
        }
        for name, event in cases.items():
            with self.subTest(name):
                state, runtime = _runtime(t(11, 58), rhythm, align=False)
                world = state.world_state
                runtime.advance(7)  # 12:05：在家门口，还没走到街上，下一段已经接管
                self.assertIs(world.activity_of("mizuki").kind, ActivityKind.COMMUTING)
                self.assertFalse(
                    any(
                        "12:23@" in (e.provenance or {}).get("segment_key", "")
                        for e in state.events.events()
                    ),
                    "前提：接管的那一段还没留下任何事件",
                )
                commit_session_event(state, event(world.clock))
                settled = (
                    world.location_of("mizuki"),
                    world.activity_of("mizuki").kind,
                    world.is_in_channel("mizuki", "nightcord"),
                )
                for minutes in (1, 18, 60):  # 12:06、12:24（段已开始）、13:24
                    runtime.advance(minutes)
                    self.assertEqual(
                        (
                            world.location_of("mizuki"),
                            world.activity_of("mizuki").kind,
                            world.is_in_channel("mizuki", "nightcord"),
                        ),
                        settled,
                    )
                runtime.advance(6 * 60)  # 下一段照常接管
                self.assertEqual(world.location_of("mizuki"), "mizuki_home_room")
                self.assertIs(world.activity_of("mizuki").kind, ActivityKind.RESTING)
                self.assertFalse(world.is_in_channel("mizuki", "nightcord"))

    def test_a_decision_about_one_segment_does_not_cancel_the_next(self):
        # 12:00 段还没开始就被人叫停；紧跟着的 12:12 段路更远，但那时它还不是下一段。
        rhythm = DailyRhythm(
            character_id="mizuki",
            segments=(
                _segment("04:00", ActivityKind.RESTING, "mizuki_home_room"),
                _segment("12:00", ActivityKind.STUDYING, "kamiyama_high"),
                _segment("12:12", ActivityKind.IDLE, "clothing_store_floor"),
            ),
        )
        state, runtime = _runtime(t(11, 30), rhythm)
        runtime.advance(22)  # 11:52：在去学校的路上
        world = state.world_state
        self.assertIs(world.activity_of("mizuki").kind, ActivityKind.COMMUTING)
        commit_session_event(state, self._idle(state, {}))
        runtime.advance(7)  # 11:59：12:00 段闭嘴
        self.assertIs(world.activity_of("mizuki").kind, ActivityKind.IDLE)
        runtime.advance(60)
        self.assertEqual(world.location_of("mizuki"), "clothing_store_floor")

    def _abandoned_trip(self):
        """11:44 出门上学，11:52 停在 mizuki_home：上学那趟按规则作废，人还算在路上。"""
        rhythm = DailyRhythm(
            character_id="mizuki",
            segments=(
                _segment("04:00", ActivityKind.RESTING, "mizuki_home_room"),
                _segment("12:00", ActivityKind.STUDYING, "kamiyama_high"),
                _segment("12:12", ActivityKind.IDLE, "clothing_store_floor"),
            ),
        )
        state, runtime = _runtime(t(11, 30), rhythm)
        runtime.advance(22)
        self.assertEqual(state.world_state.location_of("mizuki"), "mizuki_home")
        commit_session_event(
            state,
            Event(
                event_id="agency-join",
                type=EventType.PRESENCE_JOINED_CHANNEL,
                occurred_at=state.world_state.clock,
                scope=EventScope.CHANNEL,
                actor_id="mizuki",
                channel_id="nightcord",
            ),
        )
        return state, runtime

    def test_a_trip_does_not_borrow_time_from_before_its_takeover(self):
        # 12:12 段到 12:00 才轮到它管；从 mizuki_home 走 21 分钟，最早 12:21 到。
        state, runtime = self._abandoned_trip()
        runtime.advance(60)
        hops = [
            (e.location_id, e.occurred_at)
            for e in _of(state, EventType.CHARACTER_LOCATION_CHANGED)
            if e.occurred_at >= t(12)
        ]
        self.assertEqual(
            hops,
            [
                ("city_streets", t(12, 12)),
                ("clothing_store", t(12, 20)),
                ("clothing_store_floor", t(12, 21)),
            ],
        )

    def test_a_new_direction_starts_where_the_old_trip_stopped(self):
        # a→b 走到一半换成去 c：到 b 的那几分钟不能算成去 c 的路程。跨午夜也一样。
        for name, first, second, start in (
            ("白天", "12:00", "12:01", t(11, 50)),
            ("跨午夜", "23:59", "00:00", t(23, 49)),
        ):
            with self.subTest(name):
                segments = [
                    _segment("04:00", ActivityKind.RESTING, "a"),
                    _segment(first, ActivityKind.STUDYING, "b"),
                    _segment(second, ActivityKind.IDLE, "c"),
                ]
                segments.sort(key=lambda segment: segment.at)
                rhythm = DailyRhythm(character_id="mizuki", segments=tuple(segments))
                state, runtime = _runtime(start, rhythm, place="a", graph=_fork())
                runtime.advance(30)
                takeover = start + timedelta(minutes=10)
                self.assertEqual(
                    [
                        (e.location_id, e.occurred_at)
                        for e in _of(state, EventType.CHARACTER_LOCATION_CHANGED)
                    ],
                    [("c", takeover + timedelta(minutes=6))],
                )

    def test_a_takeover_by_departure_time_does_not_arrive_early(self):
        # 停在路上的人等到本段该出门的时刻才接管：从那一刻走满全程，刚好准点。
        rhythm = DailyRhythm(
            character_id="mizuki",
            segments=(
                _segment("04:00", ActivityKind.RESTING, "a"),
                _segment("12:00", ActivityKind.STUDYING, "b"),
                _segment("13:00", ActivityKind.IDLE, "c"),
            ),
        )
        state, runtime = _runtime(t(11, 40), rhythm, place="a", graph=_fork())
        runtime.advance(10)  # 11:50：在去 b 的路上
        self.assertIs(state.world_state.activity_of("mizuki").kind, ActivityKind.COMMUTING)
        commit_session_event(
            state,
            Event(
                event_id="agency-join",
                type=EventType.PRESENCE_JOINED_CHANNEL,
                occurred_at=state.world_state.clock,
                scope=EventScope.CHANNEL,
                actor_id="mizuki",
                channel_id="nightcord",
            ),
        )
        runtime.advance(100)
        self.assertEqual(
            [
                (e.location_id, e.occurred_at)
                for e in _of(state, EventType.CHARACTER_LOCATION_CHANGED)
            ],
            [("c", t(13))],
        )

    def test_a_new_rhythm_mid_trip_does_not_count_time_before_setting_out(self):
        # 路上换了作息：新的一段 12:16 就该出门，但人 12:18 才真的动身，得走满六分钟。
        def day(at, place):
            return DailyRhythm(
                character_id="mizuki",
                segments=(
                    _segment("04:00", ActivityKind.RESTING, "a"),
                    _segment(at, ActivityKind.STUDYING, place),
                ),
            )

        state, runtime = _runtime(t(12, 10), day("12:30", "b"), place="a", graph=_fork())
        runtime.advance(10)  # 12:20
        self.assertEqual(state.world_state.activity_of("mizuki").since, t(12, 18))
        state, runtime = _reopened(state, day("12:22", "c"))
        runtime.advance(10)
        self.assertEqual(
            [
                (e.location_id, e.occurred_at)
                for e in _of(state, EventType.CHARACTER_LOCATION_CHANGED)
            ],
            [("c", t(12, 24))],
        )

    def test_a_nearer_target_at_the_same_time_does_not_arrive_early(self):
        # 同一个到达时刻、换成更近的地方：两趟是同一个 segment_key，旧的出门事件
        # 不能让人绕过新路线该出门的时刻（12:24）。
        def day(place):
            return DailyRhythm(
                character_id="mizuki",
                segments=(
                    _segment("04:00", ActivityKind.RESTING, "a"),
                    _segment("12:30", ActivityKind.STUDYING, place),
                ),
            )

        for switched_at in (18, 20, 25):
            with self.subTest(switched_at=switched_at):
                state, runtime = _runtime(t(12, 10), day("b"), place="a", graph=_fork())
                runtime.advance(switched_at - 10)
                state, runtime = _reopened(state, day("c"))
                boundaries = []
                while state.world_state.location_of("mizuki") != "c":
                    due = runtime.rhythm.next_boundary_after(state.world_state, state.events)
                    boundaries.append(due)
                    runtime.advance(int((due - state.world_state.clock).total_seconds() // 60))
                self.assertEqual(boundaries[-1], t(12, 30))
                self.assertEqual(
                    [e.occurred_at for e in _of(state, EventType.CHARACTER_LOCATION_CHANGED)],
                    [t(12, 30)],
                )

    def test_an_unknown_origin_does_not_cancel_a_trip_hours_away(self):
        # 查不出那时在哪儿，但不管在哪儿都还没到该去打工的时候：下午照常去。
        rhythm = DailyRhythm(character_id="mizuki", segments=SCHOOL_DAY.segments[1:])
        for payload in ({"from_location_id": "mizuki_home"}, {}):
            with self.subTest(payload=payload):
                state, runtime = _runtime(t(11, 58), rhythm, place="mizuki_home", align=False)
                runtime.advance(3)  # 12:01：在上学路上，还没走第一跳
                self.assertEqual(_of(state, EventType.CHARACTER_LOCATION_CHANGED), [])
                commit_session_event(
                    state,
                    Event(
                        event_id="someone-else",
                        type=EventType.CHARACTER_LOCATION_CHANGED,
                        occurred_at=state.world_state.clock,
                        scope=EventScope.LOCATION,
                        actor_id="mizuki",
                        location_id="city_streets",
                        payload=payload,
                    ),
                )
                state, runtime = _reopened(state, rhythm)
                runtime.advance(3 * 60)  # 15:01
                world = state.world_state
                self.assertEqual(world.location_of("mizuki"), "clothing_store_floor")
                self.assertIs(
                    world.activity_of("mizuki").kind, ActivityKind.WORKING_PART_TIME
                )

    def test_a_first_move_without_an_origin_is_still_a_decision(self):
        # 旧历史里的移动可以不带出发地；没有更早的移动可查时，不能拿目的地当出发地。
        for payload in ({"from_location_id": "mizuki_home"}, {}):
            with self.subTest(payload=payload):
                rhythm = DailyRhythm(
                    character_id="mizuki",
                    segments=(
                        _segment("04:00", ActivityKind.RESTING, "mizuki_home"),
                        _segment("12:00", ActivityKind.STUDYING, "kamiyama_high"),
                        _segment("12:12", ActivityKind.IDLE, "clothing_store_floor"),
                    ),
                )
                state, runtime = _runtime(t(11, 58), rhythm, place="mizuki_home", align=False)
                runtime.advance(3)  # 12:01：12:12 段已接管，还没走第一跳
                world = state.world_state
                self.assertIs(world.activity_of("mizuki").kind, ActivityKind.COMMUTING)
                self.assertEqual(_of(state, EventType.CHARACTER_LOCATION_CHANGED), [])
                commit_session_event(
                    state,
                    Event(
                        event_id="someone-else",
                        type=EventType.CHARACTER_LOCATION_CHANGED,
                        occurred_at=world.clock,
                        scope=EventScope.LOCATION,
                        actor_id="mizuki",
                        location_id="city_streets",
                        payload=payload,
                    ),
                )
                state, runtime = _reopened(state, rhythm)
                runtime.advance(45)
                self.assertEqual(state.world_state.location_of("mizuki"), "city_streets")

    def test_a_trip_that_began_over_a_day_ago_still_respects_a_decision(self):
        # 前一天就停在路上的人：第二天接管之后，别人把活动改掉，照样算数。
        rhythm = DailyRhythm(
            character_id="mizuki",
            segments=(_segment("12:00", ActivityKind.STUDYING, "kamiyama_high"),),
        )
        # 11:43 开局：再早就会先去补昨天那一趟。
        state, runtime = _runtime(t(11, 43), rhythm, align=False)
        runtime.advance(6)  # 11:49
        world = state.world_state
        self.assertIs(world.activity_of("mizuki").kind, ActivityKind.COMMUTING)
        commit_session_event(
            state,
            Event(
                event_id="agency-join",
                type=EventType.PRESENCE_JOINED_CHANNEL,
                occurred_at=world.clock,
                scope=EventScope.CHANNEL,
                actor_id="mizuki",
                channel_id="nightcord",
            ),
        )
        runtime.advance(24 * 60 + 1)  # 第二天 11:50：新一趟已接管，还没走第一跳
        self.assertIs(world.activity_of("mizuki").kind, ActivityKind.COMMUTING)
        runtime.commit_external_event(self._idle(state, {}))
        state, runtime = _reopened(state, rhythm)
        runtime.advance(60)
        world = state.world_state
        self.assertIs(world.activity_of("mizuki").kind, ActivityKind.IDLE)
        self.assertEqual(world.location_of("mizuki"), "mizuki_home")

    def test_a_restore_mid_trip_continues_from_where_she_is(self):
        state, runtime = _runtime(t(11, 30))
        runtime.advance(20)  # 11:50 在 mizuki_home，路走了一跳
        restored = SessionState.from_dict(state.to_dict())
        again = AutonomousRuntime(
            restored, auditor=ScriptedAuditor(), rhythm=RhythmDirector({"mizuki": SCHOOL_DAY})
        )
        again.start()
        again.advance(20)  # 12:10
        hops = _of(restored, EventType.CHARACTER_LOCATION_CHANGED)
        self.assertEqual(
            [e.location_id for e in hops],
            ["mizuki_home", "city_streets", "kamiyama_high_gate", "kamiyama_high"],
        )
        commuting = [
            e for e in _of(restored, EventType.CHARACTER_ACTIVITY_CHANGED)
            if e.payload["activity"] == "commuting"
        ]
        self.assertEqual(len(commuting), 1, "恢复之后不会再出一次门")


class ChannelRuntimeTests(unittest.TestCase):
    def test_nightcord_is_joined_at_one_and_left_at_four(self):
        state, runtime = _runtime(t(0, 30))
        runtime.advance(4 * 60)  # → 04:30
        joins = _of(state, EventType.PRESENCE_JOINED_CHANNEL)
        leaves = _of(state, EventType.PRESENCE_LEFT_CHANNEL)
        self.assertEqual([(e.channel_id, e.occurred_at) for e in joins], [("nightcord", t(1))])
        self.assertEqual([(e.channel_id, e.occurred_at) for e in leaves], [("nightcord", t(4))])
        self.assertFalse(state.world_state.is_in_channel("mizuki", "nightcord"))

    def test_the_rhythm_does_not_touch_channels_it_does_not_manage(self):
        rhythm = DailyRhythm(
            character_id="mizuki",
            segments=(
                _segment("08:00", ActivityKind.IDLE, "mizuki_home_room"),
                _segment("20:00", ActivityKind.RESTING, "mizuki_home_room"),
            ),
        )
        state, runtime = _runtime(t(7, 30), rhythm)
        state.world_state.join_channel("mizuki", "nightcord")
        runtime.advance(60)
        self.assertTrue(state.world_state.is_in_channel("mizuki", "nightcord"))


class BoundaryTests(unittest.TestCase):
    def test_the_next_boundaries_are_departure_hops_and_segment_starts(self):
        state, runtime = _runtime(t(11, 30))
        director = runtime.rhythm
        seen = []
        for _ in range(6):
            boundary = director.next_boundary_after(
                state.world_state, state.events, dispositions=state.rhythm_dispositions
            )
            seen.append(boundary)
            runtime.advance(int((boundary - state.world_state.clock).total_seconds() // 60))
        self.assertEqual(
            seen, [t(11, 44), t(11, 45), t(11, 57), t(11, 58), t(12, 0), t(14, 48)]
        )

    def test_every_boundary_step_commits_something(self):
        # 同源：边界不是空跑。每一个非终点的时钟步都真的提交了作息事件。
        state, runtime = _runtime(t(11, 30))
        report = runtime.advance(3 * 60)  # → 14:30；15:00 那趟 14:48 才出发
        # 12:00 那一趟：出门（commuting）+ 四跳 + 开始上课。
        self.assertEqual(len(report["rhythm_events"]), 1 + 4 + 1)
        steps = _of(state, EventType.WORLD_TIME_ADVANCED)
        # time_advanced 盖的是推进**之前**的时刻。各步依次推进到：11:44 出门、
        # 11:45/11:57/11:58/12:00 四跳（12:00 同时开始上课），最后一步到 14:30。
        self.assertEqual(
            [step.occurred_at for step in steps],
            [t(11, 30), t(11, 44), t(11, 45), t(11, 57), t(11, 58), t(12, 0)],
        )
        self.assertEqual(state.world_state.clock, t(14, 30))


if __name__ == "__main__":
    unittest.main()
