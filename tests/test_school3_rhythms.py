# tests/test_school3_rhythms.py — SCHOOL-3 阶段 B：到校段改去教室，MMJ 午饭去中庭。
#
# 设计稿 kickoff/SCHOOL_3_CLASSROOMS_DESIGN.md §5–§8。
# "每张表的路程都排得下"（require_rhythm_trips_fit）不在这里重复：内容装载对每个角色
# 都跑它（content_registry），任何调用 BOUNDARY.active() 的用例都过了这道门。
#
# 运行: python -m unittest tests.test_school3_rhythms -v
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (str(REPO_ROOT), str(REPO_ROOT / "scripts")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from pns.interfaces.composition import AutonomySettings, WorldControlPlane  # noqa: E402
from pns.interfaces.content_maintenance import read_conflicts, run_content_decisions  # noqa: E402
from pns.models.event import Event, EventScope, EventType  # noqa: E402
from pns.models.session import SessionState  # noqa: E402
from pns.models.world_state import ActivityKind, WorldState  # noqa: E402
from pns.runtime.autonomy.audit import ScriptedAuditor  # noqa: E402
from pns.runtime.autonomy.clock_worker import ClockConfig  # noqa: E402
from pns.runtime.autonomy.coordinator import AutonomousRuntime  # noqa: E402
from pns.runtime.exposure import evaluate_event_exposure  # noqa: E402
from pns.runtime.formal_world import rhythm_fingerprint  # noqa: E402
from pns.runtime.reload import BOUNDARY  # noqa: E402
from pns.runtime.rhythm import RhythmDirector  # noqa: E402
from pns.world.channels import build_default_channel_registry  # noqa: E402
from pns.world.grants import install_grants  # noqa: E402
from pns.world.locations import build_default_location_graph  # noqa: E402

from tests.autonomy_support import clock_threads, wait_for  # noqa: E402
from tests.school3_support import before_school3_rhythms  # noqa: E402
from tests.test_mvp_generation import CANARY, FakeProvider  # noqa: E402
from tests.test_world2_admission import CADENCE, MMJ, AdmissionTestCase, _adapters  # noqa: E402
from tests.test_world2_content import LN_ROOMS  # noqa: E402

SEVEN = ("mafuyu", "mizuki", "ena", *MMJ)
# 改动之前 main（2f49f2b）上七张作息的指纹：历史基线，不跟着内容走。
OLD_FINGERPRINTS = {
    "mafuyu": "4853b98eb9d7f35a2db0e01f6cd90e196a2c547bb651c2cf845062b098bb73c3",
    "mizuki": "8c186ae99976bb59d334f1090feb347bd8acba6407362c6bcf5e416c03e28427",
    "ena": "527340c48420ad29445a64674cc85ce0e28f29f2d4a080961d9dfea420a16d6b",
    "airi": "ca28ab86a5276f72d80f2ace034259c5f2829237ccbed297f536e5eb1c39bb4c",
    "minori": "4cda65193dc806334b4922d7ae76741d9c8c3c3cbf76fdf76c05cb1a5da474c8",
    "haruka": "df9b64f609a5442311ccdb6a19cd2010e9b96829da1fa18fdcb361b94a0b7422",
    "shizuku": "0d7af7158c0dbf4363cc329ca3b1d1d0dc61740571313cdc663d5cfa4491c3fd",
}
CLASSROOMS = {
    "mafuyu": "miyamasuzaka_3b",
    "minori": "miyamasuzaka_2d",
    "haruka": "miyamasuzaka_2d",
    "airi": "miyamasuzaka_3e",
    "shizuku": "miyamasuzaka_3e",
    "mizuki": "kamiyama_2b",
}


class _AdmittedWorld(AdmissionTestCase):
    """周日 23:30 建局，MMJ 入住完毕。"""

    def setUp(self):
        super().setUp()
        self.extend()
        for cid in MMJ:
            self.admit(cid)


class SchoolDayTests(_AdmittedWorld):
    def advance_to(self, hour, minute=0):
        clock = self.state.world_state.clock
        target = clock.replace(day=28, hour=hour, minute=minute)  # 2026-09-28 周一
        self.world.runtime.advance(int((target - clock).total_seconds() // 60))

    def heard_by(self, speaker):
        world = self.state.world_state
        event = Event(
            event_id=f"probe:{speaker}",
            type=EventType.DIALOGUE_SPOKEN,
            occurred_at=world.clock,
            scope=EventScope.LOCATION,
            actor_id=speaker,
            location_id=world.location_of(speaker),
            payload={"text": "喵？", "char_name": speaker},
        )
        return {
            d.character_id for d in evaluate_event_exposure(world, event) if d.exposed
        } - {speaker}

    def test_lunch_in_the_courtyard_and_classes_apart(self):
        self.advance_to(11, 0)
        world = self.state.world_state
        for cid in ("mafuyu", "minori", "haruka"):
            self.assertEqual(world.location_of(cid), CLASSROOMS[cid], cid)
        self.assertEqual(self.heard_by("minori"), {"haruka"})

        self.advance_to(12, 45)
        for cid in MMJ:
            self.assertEqual(world.location_of(cid), "miyamasuzaka_courtyard", cid)
        self.assertEqual(self.heard_by("airi"), set(MMJ) - {"airi"})

        self.advance_to(14, 0)
        for cid, room in CLASSROOMS.items():
            self.assertEqual(world.location_of(cid), room, cid)
        self.assertEqual(self.heard_by("airi"), {"shizuku"})
        self.assertEqual(self.heard_by("mafuyu"), set())

        self.advance_to(18, 0)
        self.assertEqual(world.location_of("ena"), "kamiyama_3d_evening")


class SwitchMomentTests(unittest.TestCase):
    """换上新作息的那一刻，人可能正在旧地点上课、吃饭或准备出门。"""

    def switch_at(self, cid, hour, minute):
        current = BOUNDARY.active()
        world = WorldState(
            clock=datetime(2026, 9, 28, 9, 0),  # 周一
            locations=build_default_location_graph(),
            channels=build_default_channel_registry(),
        )
        world.place_character(cid, "city_streets")
        install_grants(world, current.grants(cid))
        state = SessionState(session_id="s1", scene="gate", characters=[cid])
        state.attach_world_state(world)
        state.initialize_runtime("开场")
        before = before_school3_rhythms(current).rhythm(cid)
        self.runtime(state, before).advance(hour * 60 + minute - 9 * 60)
        restored = SessionState.from_dict(state.to_dict())
        return restored, self.runtime(restored, current.rhythm(cid))

    @staticmethod
    def runtime(state, rhythm):
        runtime = AutonomousRuntime(
            state,
            auditor=ScriptedAuditor(),
            rhythm=RhythmDirector({rhythm.character_id: rhythm}),
        )
        runtime.start()
        return runtime

    def test_nobody_is_left_on_the_road(self):
        for cid, hour, minute, arrives in (
            ("minori", 13, 12, (13, 15)),
            ("haruka", 13, 12, (13, 15)),
            ("minori", 14, 35, None),
            ("haruka", 14, 35, None),
            ("airi", 15, 38, None),
            ("shizuku", 15, 38, None),
        ):
            with self.subTest(character_id=cid, switched_at=f"{hour}:{minute}"):
                state, runtime = self.switch_at(cid, hour, minute)
                world = state.world_state
                if arrives is not None:
                    clock = world.clock
                    due = clock.replace(hour=arrives[0], minute=arrives[1])
                    runtime.advance(int((due - clock).total_seconds() // 60) - 1)
                    self.assertNotEqual(world.location_of(cid), CLASSROOMS[cid], "提前到了")
                    runtime.advance(1)
                    self.assertEqual(world.location_of(cid), CLASSROOMS[cid])
                runtime.advance(
                    int((datetime(2026, 9, 29, 14, 0) - world.clock).total_seconds() // 60)
                )
                self.assertEqual(world.location_of(cid), CLASSROOMS[cid])
                self.assertIs(world.activity_of(cid).kind, ActivityKind.STUDYING)

    def test_someone_already_at_school_walks_to_the_classroom(self):
        # 这一段早先已经走过一趟到校的路；换了目的地要重新出门，不能直接出现在教室里。
        for cid in ("mafuyu", "minori", "haruka"):
            with self.subTest(character_id=cid):
                state, runtime = self.switch_at(cid, 10, 30)
                seen = len(state.events.events())
                runtime.advance(5)
                moved = [
                    (e.type, e.payload.get("activity") or e.location_id, e.occurred_at.minute)
                    for e in state.events.events()[seen:]
                    if e.actor_id == cid
                ]
                self.assertEqual(
                    moved,
                    [
                        (EventType.CHARACTER_ACTIVITY_CHANGED, "commuting", 31),
                        (EventType.CHARACTER_LOCATION_CHANGED, CLASSROOMS[cid], 32),
                        (EventType.CHARACTER_ACTIVITY_CHANGED, "studying", 32),
                    ],
                )


class TransitionTests(AdmissionTestCase):
    """阶段 A 之后的旧作息世界（十二位住民都在），换上现行内容恢复。"""

    def make_registry(self):
        return before_school3_rhythms(BOUNDARY.active())

    def setUp(self):
        super().setUp()
        self.extend()
        for cid in MMJ:
            self.admit(cid)
        for ordinal, cid in enumerate(LN_ROOMS):
            self.admit(cid, ordinal=ordinal, roommates=[])
        self.world.close("before phase B")

    def test_the_helper_reproduces_the_old_rhythms(self):
        for cid in SEVEN:
            self.assertEqual(
                rhythm_fingerprint(self.registry.rhythm(cid)), OLD_FINGERPRINTS[cid], cid
            )

    def test_exactly_seven_pend_and_adopting_each_completes_the_gate(self):
        current = BOUNDARY.active()
        env = patch.dict(os.environ, {current.models.env_key_name: CANARY})
        env.start()
        self.addCleanup(env.stop)
        before = set(clock_threads())
        plane = WorldControlPlane(
            root=self.root,
            client_factory=lambda *a, **k: FakeProvider(),
            autonomy=AutonomySettings(
                clock=ClockConfig(rate=1.0, interval_seconds=0.01, stop_timeout_seconds=2.0),
                cadence=CADENCE,
                shutdown_timeout_seconds=1.0,
            ),
        )
        self.addCleanup(
            lambda: wait_for(lambda: not (set(clock_threads()) - before), what="worker 退出")
        )
        self.addCleanup(plane.service.release_all)

        held = self.service.restore("yoake-mae", adapters=_adapters(current))
        self.assertIsNotNone(held.held, "作息门不齐时世界不能运行")
        self.assertEqual(
            sorted(c.subject for c in held.state.content.pending()),
            sorted(f"rhythm:{cid}" for cid in SEVEN),
        )
        held.close("pending")

        views = read_conflicts(plane, "yoake-mae")
        self.assertEqual(len(views), 7)
        for view in views:
            report = run_content_decisions(plane, "yoake-mae", [(view.conflict_id, "adopted")])
            self.assertEqual(report.errors, [])
            self.assertTrue(report.on_disk)

        world = self.service.restore("yoake-mae", adapters=_adapters(current))
        self.assertIsNone(world.held)
        self.assertEqual(world.state.content.pending(), ())
        for cid in SEVEN:
            self.assertTrue(
                world.state.content.accepts(
                    f"rhythm:{cid}", rhythm_fingerprint(current.rhythm(cid))
                ),
                cid,
            )


if __name__ == "__main__":
    unittest.main()
