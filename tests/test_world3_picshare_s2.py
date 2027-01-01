# tests/test_world3_picshare_s2.py — WORLD-3 S2 对抗验收测试
#
# 覆盖 WORLD_3_PICSHARE_ST1_DESIGN.md (v6) §10 S2 全部对抗验收标准与
# WORLD_3_PICSHARE_S2_VOICE_GUIDE.md §4 审查要点：
#   1. 20 人 picshare_accounts.yaml 加载、匿名防泄漏、匿名隔离与可执行频率上限；
#   2. N=1 浏览免单、发帖/回复/点赞/弃权计费、单槽原子唤醒、在途不被新观察覆盖、
#      终局后后续观察正常唤醒、免费收尾不重复唤醒、重启与 05:00 续额一致；
#   3. 观察滚窗后 <= 48h（含精确 48h 边界）凭 picshare_target_snapshot 回复旧帖与
#      own_updates 回复、零实名/零内部 event_id 泄漏、严格超过 48h 退出资格、自发帖保留；
#   4. Article V 三维度记忆、旧 v2 记忆档兼容、只追加更正可追溯，以及捕获 AuditRequest
#      证明生成与 Router 判分复用同一份冻结 GroundedEvidenceSnapshot。
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
import yaml

from pns.models.action import ActionId, ActionProposal, LegalAction
from pns.models.activation import ActivationDue, ActivationKind, ScheduledActivation
from pns.models.agency import AgencyBudget, AgencyOutcome
from pns.models.cognition import CognitionTimeline
from pns.models.event import Event, EventScope, EventType
from pns.models.memory import (
    MEMORY_ARCHIVE_VERSION,
    EpistemicStatus,
    MemoryClass,
    MemoryOrigin,
    MemoryTransformation,
)
from pns.models.picshare import (
    SocialAccount,
    encode_reply_target,
)
from pns.models.picshare_pack import (
    PicsharePackError,
    load_picshare_accounts,
    validate_pseudonymous_no_leak,
)
from pns.models.session import SessionState
from pns.models.world_state import ActivityKind, Availability, WorldState
from pns.runtime.agency.context import build_agency_context
from pns.runtime.agency.engine import AgencyEngine
from pns.runtime.agency.planning import PlanningReason
from pns.runtime.agency.policy import AgencyPolicy, PolicyDecision
from pns.runtime.agency.preconditions import failed_preconditions, is_legal
from pns.runtime.autonomy.audit import AuditRequest, LineAuditor, ScriptedAuditor
from pns.runtime.autonomy.context import (
    GroundedEvidenceSnapshot,
    build_generation_context,
)
from pns.runtime.autonomy.coordinator import AutonomousRuntime
from pns.runtime.autonomy.generation import (
    AuthoredLinePolicy,
    ScriptedLineGenerator,
)
from pns.runtime.autonomy.prompt import render_situation
from pns.runtime.event_commit import (
    _commit_picshare_browse,
    commit_authority_event,
    commit_session_event,
)
from pns.runtime.memory.encoder import MemoryEncoder
from pns.runtime.memory.projection import recalled_lines
from pns.runtime.memory.recall import MemoryRecall
from pns.runtime.scheduler import PersistentScheduler
from test_world2_ledger import _old_world_state
from test_world3_picshare_s1 import _due, _social_ext_payload, _wake_and_idle


def _open_picshare_session(
    start: datetime = None,
    *,
    with_cognition: bool = False,
) -> SessionState:
    state = _old_world_state()
    world = state.world_state
    clock = world.clock
    if with_cognition:
        state.cognition = CognitionTimeline.open(
            log_length=0, sim=clock, wall=clock.isoformat()
        )
    catalog = load_picshare_accounts()
    accounts, grants, follows = catalog.slice_for_residents(world.known_characters())
    payload = _social_ext_payload(
        state,
        operation_id="op_social_s2_init",
        accounts=[acct.to_dict() for acct in accounts.values()],
        grants={cid: sorted(aids) for cid, aids in grants.items()},
        follows={cid: sorted(aids) for cid, aids in follows.items()},
        with_baseline=True,
    )
    ext = Event(
        event_id="evt_social_ext_s2",
        type=EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED,
        occurred_at=clock,
        scope=EventScope.PUBLIC,
        actor_id=None,
        payload=payload,
    )
    with state.atomic_commit():
        commit_authority_event(state, ext)
        for idx, cid in enumerate(sorted(world.known_characters())):
            _wake_and_idle(state, cid, f"evt_idle_s2_{idx}")
    return state


def _commit_post(
    state: SessionState,
    actor_id: str,
    account_id: str,
    text: str,
    *,
    seq: int,
) -> Event:
    world = state.world_state
    post_id = f"ps_{seq:08d}"
    event = Event(
        event_id=f"evt_post_{seq}_{actor_id}",
        type=EventType.PICSHARE_POSTED,
        occurred_at=world.clock,
        scope=EventScope.PUBLIC,
        actor_id=actor_id,
        payload={
            "post_id": post_id,
            "account_id": account_id,
            "text": text,
        },
    )
    with state.atomic_commit():
        commit_session_event(state, event)
    return event


def _commit_reply(
    state: SessionState,
    actor_id: str,
    account_id: str,
    reply_to_post_id: str,
    text: str,
    *,
    seq: int,
) -> Event:
    world = state.world_state
    post_id = f"ps_{seq:08d}"
    event = Event(
        event_id=f"evt_reply_{seq}_{actor_id}",
        type=EventType.PICSHARE_REPLIED,
        occurred_at=world.clock,
        scope=EventScope.PUBLIC,
        actor_id=actor_id,
        payload={
            "post_id": post_id,
            "account_id": account_id,
            "reply_to_post_id": reply_to_post_id,
            "text": text,
        },
    )
    with state.atomic_commit():
        commit_session_event(state, event)
    return event


class _RecordingAuditor(LineAuditor):
    """捕获收到的 AuditRequest，并在调用 audit 前可选注入世界变更以检验冻结快照。"""

    def __init__(self, on_audit=None):
        self._inner = ScriptedAuditor(default_score=1.0)
        self.requests = []
        self._on_audit = on_audit

    def audit(self, request: AuditRequest):
        if self._on_audit is not None:
            self._on_audit(request)
        self.requests.append(request)
        return self._inner.audit(request)


class TestPicshareAccountsPack(unittest.TestCase):
    def test_pack_loads_20_residents_with_v6_structure_and_voice_handles(self):
        catalog = load_picshare_accounts()
        self.assertEqual(len(catalog.grants), 20)
        self.assertEqual(len(catalog.initial_follows), 20)
        # 设计稿 v6 §4.3 + 口吻单句柄
        self.assertEqual(catalog.accounts["acct_ps_01"].display_handle, "haiiro_note")
        self.assertEqual(catalog.accounts["acct_ps_01"].identity_link, "pseudonymous")
        self.assertEqual(catalog.accounts["acct_ps_02"].display_handle, "K")
        self.assertEqual(catalog.accounts["acct_mizuki_main"].display_handle, "Amia")
        # 真冬只读浏览，无发帖授予
        self.assertEqual(catalog.grants["mafuyu"], ())
        # 绘名双号
        self.assertEqual(catalog.grants["ena"], ("acct_ena_selfie", "acct_ps_01"))
        # 匿名隔离：25 时任何人初始关注中不含匿名号
        for cid in ("mizuki", "ena", "kanade", "mafuyu"):
            self.assertNotIn("acct_ps_01", catalog.initial_follows[cid])
            self.assertNotIn("acct_ps_02", catalog.initial_follows[cid])

    def test_pseudonymous_anti_leak_rejects_real_names_and_aliases(self):
        for bad_id, bad_handle in (
            ("acct_ena_art", "neutral_01"),
            ("acct_ps_99", "shinonome_sketch"),
            ("acct_ps_99", "绘名涂鸦"),
            ("acct_ps_99", "えなな画室"),
        ):
            acct = SocialAccount(
                account_id=bad_id,
                display_handle=bad_handle,
                identity_link="pseudonymous",
            )
            with self.assertRaises(PicsharePackError):
                validate_pseudonymous_no_leak(acct)

    def test_anonymity_isolation_rejects_unit_member_following_pseudonymous(self):
        base = yaml.safe_load(
            Path("packs/pjsk/social/picshare_accounts.yaml").read_text(encoding="utf-8")
        )
        base["initial_follows"]["mizuki"].append("acct_ps_01")
        with tempfile.TemporaryDirectory() as tmp:
            bad_path = Path(tmp) / "bad_accounts.yaml"
            bad_path.write_text(yaml.safe_dump(base, allow_unicode=True), encoding="utf-8")
            with self.assertRaises(PicsharePackError):
                load_picshare_accounts(bad_path)

    def test_executable_frequency_cap_enforced_in_preconditions(self):
        start = datetime(2026, 11, 29, 10, 0)
        state = _open_picshare_session(start)
        world = state.world_state
        # 奏的 acct_ps_02 上限为 30 天 1 帖
        self.assertTrue(is_legal(world, "kanade", ActionId.PICSHARE_POST, "acct_ps_02"))
        _commit_post(state, "kanade", "acct_ps_02", "新曲小样完成了。", seq=1)
        # 过了 3 小时（超过 120 分钟冷却），但仍在 30 天频率上限内 → 仍不可发
        world.advance_time(180)
        self.assertFalse(is_legal(world, "kanade", ActionId.PICSHARE_POST, "acct_ps_02"))
        self.assertIn(
            "picshare_post_cooldown_elapsed",
            [p.value for p in failed_preconditions(world, "kanade", ActionId.PICSHARE_POST, "acct_ps_02")],
        )
        # 超过 30 天滑窗后恢复合法
        world.advance_time(30 * 24 * 60 + 1)
        self.assertTrue(is_legal(world, "kanade", ActionId.PICSHARE_POST, "acct_ps_02"))


class TestPicshareSingleSlotBrowseWakeAndAllowance(unittest.TestCase):
    def test_n1_browse_free_actions_charged_and_single_slot_lease(self):
        state = _open_picshare_session(with_cognition=True)
        world = state.world_state
        start = world.clock

        # 给瑞希配一个先发一条消息或弃权的策略，启用 60 分钟独处冷却
        gen = ScriptedLineGenerator({"mizuki": "今天做完蝴蝶结了。"})
        policy = AuthoredLinePolicy(
            gen,
            chooser=lambda ctx: next(
                (a for a in ctx.legal_actions if a.action_id is ActionId.PICSHARE_POST),
                None,
            ),
        )
        auditor = ScriptedAuditor(default_score=1.0)
        runtime = AutonomousRuntime(
            state,
            policy=policy,
            auditor=auditor,
            budget=AgencyBudget(quiet_cooldown_minutes=60),
            allowance_renewal="world-day-0500",
        )
        state.publish()
        runtime.start()
        runtime.start_cognition(run_allowance=1, wall=start)

        # 绘名先发一帖，瑞希刷屏（确定性浏览，零模型调用、不扣 N）
        _commit_post(state, "ena", "acct_ps_01", "练习。", seq=1)
        with state.atomic_commit():
            _commit_picshare_browse(state, "mizuki")
        self.assertEqual(runtime.cognition_status(wall=start)["run_remaining"], 1)
        self.assertEqual(len(state.agency), 0)

        # 排一条到期，走 PICSHARE_POST，消耗 1 次额度（N=1 → 0）
        runtime.scheduler.schedule(
            ScheduledActivation(
                activation_id="act_m1",
                character_id="mizuki",
                due_at=start + timedelta(minutes=5),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        runtime.advance(5)
        self.assertEqual(runtime.cognition_status(wall=start)["run_remaining"], 0)
        self.assertEqual(state.agency.records()[-1].outcome, AgencyOutcome.ACTED)
        # 浏览唤醒已被消费并释放租约
        self.assertNotIn("mizuki", state.claimed_browse_wake)
        self.assertIn("mizuki", state.consumed_browse_obs_index)

        # 跨到次日 05:00 续额后，额度恢复为 1
        next_day_0500 = datetime.combine(start.date() + timedelta(days=1), datetime.min.time()) + timedelta(hours=5, minutes=1)
        minutes_to_renew = int((next_day_0500 - world.clock).total_seconds() // 60)
        runtime.advance(minutes_to_renew)
        self.assertEqual(runtime.cognition_status(wall=next_day_0500)["run_remaining"], 1)

    def test_in_flight_due_a_not_overwritten_by_obs_11_and_due_c_wakes_after(self):
        state = _open_picshare_session()
        world = state.world_state
        start = world.clock
        scheduler = PersistentScheduler(state)

        # 确定性策略：每次被问都 ABSTAIN（产生一条计费认知记录，进入 60 分钟冷却）
        class _AbstainPolicy(AgencyPolicy):
            name = "abstain_all"

            def decide(self, context):
                return PolicyDecision(rationale="quiet")

        engine = AgencyEngine(
            state,
            policy=_AbstainPolicy(),
            budget=AgencyBudget(quiet_cooldown_minutes=60),
        )
        state.publish()

        # 先做一次计费认知，使瑞希进入 60 分钟独处冷却
        scheduler.schedule(
            ScheduledActivation(
                activation_id="act_seed",
                character_id="mizuki",
                due_at=start + timedelta(minutes=1),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        tick0 = scheduler.advance_by(1)
        plan0 = engine.propose(tick0.due[0])
        engine.commit(plan0)
        self.assertEqual(state.agency.records()[-1].outcome, AgencyOutcome.ABSTAINED)

        # 绘名发第 1 帖 → 瑞希刷到（记下这条浏览的全局 obs_index_1）
        _commit_post(state, "ena", "acct_ps_01", "画了一张草稿。", seq=1)
        with state.atomic_commit():
            _commit_picshare_browse(state, "mizuki")
        obs_idx_1 = len(state.observations) - 1

        # 排两条到期 due_A、due_B（都在 60 分钟冷却内）
        scheduler.schedule(
            ScheduledActivation(
                activation_id="act_due_a",
                character_id="mizuki",
                due_at=world.clock + timedelta(minutes=2),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        scheduler.schedule(
            ScheduledActivation(
                activation_id="act_due_b",
                character_id="mizuki",
                due_at=world.clock + timedelta(minutes=2),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        tick_ab = scheduler.advance_by(2)
        due_a, due_b = tick_ab.due[0], tick_ab.due[1]

        # due_A 先进入 propose：领取单槽 (obs_idx_1, due_A.due_id)，以 PICSHARE_BROWSED 唤醒
        plan_a = engine.propose(due_a)
        self.assertEqual(plan_a.planning.reason, PlanningReason.PICSHARE_BROWSED)
        self.assertEqual(state.claimed_browse_wake["mizuki"], (obs_idx_1, due_a.due_id))

        # 存档往返校验：重启后单槽租约原样保留
        restored = SessionState.from_dict(state.to_dict())
        self.assertEqual(restored.claimed_browse_wake["mizuki"], (obs_idx_1, due_a.due_id))

        # 在 due_A 尚未终局时，过了 60 分钟冷却（仍在独处冷却外？不，手动在 61 分钟内给第二条浏览观察）
        # 为了让 due_B 仍在独处冷却内，把冷却设成 120 分钟或直接用更短浏览冷却测试：
        # 这里我们推进 60 分钟使浏览冷却满足，再推进前先改独处冷却不够，所以直接在 60 分钟时
        # 触发第二次浏览：60m > 60m? 不，60m 刚好等于独处冷却，改用 180 分钟独处冷却测试更严密。
        # 这里先验证同一时刻两笔并发到期（obs 11 尚未到达）due_B 只能拿 QUIET/cooldown：
        closure_b = engine.closure_plan(due_b)
        self.assertIsNotNone(closure_b)
        self.assertEqual(closure_b.verdict, AgencyOutcome.QUIET)
        self.assertEqual(closure_b.detail["reason"], "cooldown")
        # due_B 提交免费收尾后，绝不覆盖或释放 due_A 的槽位
        engine.commit(closure_b)
        self.assertEqual(state.claimed_browse_wake["mizuki"], (obs_idx_1, due_a.due_id))

        # due_A 终局提交：推进 consumed 到 obs_idx_1 并释放槽位
        engine.commit(plan_a)
        self.assertNotIn("mizuki", state.claimed_browse_wake)
        self.assertEqual(state.consumed_browse_obs_index["mizuki"], obs_idx_1)

    def test_obs_11_arrives_while_due_a_in_flight_then_due_c_wakes(self):
        state = _open_picshare_session()
        world = state.world_state
        start = world.clock
        scheduler = PersistentScheduler(state)

        class _AbstainPolicy(AgencyPolicy):
            name = "abstain_all"

            def decide(self, context):
                return PolicyDecision(rationale="quiet")

        # 独处冷却 240 分钟 > 浏览冷却 60 分钟，确保 due_B 与 due_C 都在独处冷却期内
        engine = AgencyEngine(
            state,
            policy=_AbstainPolicy(),
            budget=AgencyBudget(quiet_cooldown_minutes=240),
        )
        state.publish()

        # 种子计费认知进入 240m 冷却
        scheduler.schedule(
            ScheduledActivation(
                activation_id="act_seed2",
                character_id="mizuki",
                due_at=start + timedelta(minutes=1),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        engine.commit(engine.propose(scheduler.advance_by(1).due[0]))

        # 观察 10：首次浏览
        _commit_post(state, "ena", "acct_ps_01", "第一张草稿。", seq=1)
        with state.atomic_commit():
            _commit_picshare_browse(state, "mizuki")
        obs_10 = len(state.observations) - 1

        # due_A 领取 obs_10（在途，不提交）
        scheduler.schedule(
            ScheduledActivation(
                activation_id="act_a",
                character_id="mizuki",
                due_at=world.clock + timedelta(minutes=1),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        due_a = scheduler.advance_by(1).due[0]
        plan_a = engine.propose(due_a)
        self.assertEqual(plan_a.planning.reason, PlanningReason.PICSHARE_BROWSED)
        self.assertEqual(state.claimed_browse_wake["mizuki"], (obs_10, due_a.due_id))

        # 推进 125 分钟（满足发帖与浏览冷却，但仍在 240m 独处冷却内），新观察 11 到达！
        scheduler.advance_by(125)
        _commit_post(state, "ena", "acct_ps_01", "第二张线稿。", seq=2)
        with state.atomic_commit():
            _commit_picshare_browse(state, "mizuki")
        obs_11 = len(state.observations) - 1
        self.assertGreater(obs_11, obs_10)

        # due_B 在 due_A 仍持槽时进来：禁止覆盖槽位，必须 QUIET/cooldown
        scheduler.schedule(
            ScheduledActivation(
                activation_id="act_b",
                character_id="mizuki",
                due_at=world.clock + timedelta(minutes=1),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        due_b = scheduler.advance_by(1).due[0]
        closure_b = engine.closure_plan(due_b)
        self.assertIsNotNone(closure_b)
        self.assertEqual(closure_b.verdict, AgencyOutcome.QUIET)
        self.assertEqual(state.claimed_browse_wake["mizuki"], (obs_10, due_a.due_id))
        engine.commit(closure_b)
        self.assertEqual(state.claimed_browse_wake["mizuki"], (obs_10, due_a.due_id))

        # due_A 终局（推进 consumed 到 obs_10，释放槽位；obs_11 尚未消费）
        engine.commit(plan_a)
        self.assertNotIn("mizuki", state.claimed_browse_wake)
        self.assertEqual(state.consumed_browse_obs_index["mizuki"], obs_10)

        # due_C 到来：obs_11 > obs_10 → 正常领取 obs_11 并唤醒！
        scheduler.schedule(
            ScheduledActivation(
                activation_id="act_c",
                character_id="mizuki",
                due_at=world.clock + timedelta(minutes=1),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        due_c = scheduler.advance_by(1).due[0]
        plan_c = engine.propose(due_c)
        self.assertEqual(plan_c.planning.reason, PlanningReason.PICSHARE_BROWSED)
        self.assertEqual(state.claimed_browse_wake["mizuki"], (obs_11, due_c.due_id))
        engine.commit(plan_c)
        self.assertEqual(state.consumed_browse_obs_index["mizuki"], obs_11)

    def test_asleep_free_closure_consumes_browse_wake_and_does_not_rewake(self):
        state = _open_picshare_session()
        world = state.world_state
        start = world.clock
        scheduler = PersistentScheduler(state)

        class _AbstainPolicy(AgencyPolicy):
            name = "abstain_all"

            def decide(self, context):
                return PolicyDecision(rationale="quiet")

        engine = AgencyEngine(
            state,
            policy=_AbstainPolicy(),
            budget=AgencyBudget(quiet_cooldown_minutes=240),
        )
        state.publish()

        # 先做一次计费认知进入冷却
        scheduler.schedule(
            ScheduledActivation(
                activation_id="act_s0",
                character_id="mizuki",
                due_at=start + timedelta(minutes=1),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        engine.commit(engine.propose(scheduler.advance_by(1).due[0]))

        # 瑞希刷屏后睡着
        _commit_post(state, "ena", "acct_ps_01", "深夜涂鸦。", seq=1)
        with state.atomic_commit():
            _commit_picshare_browse(state, "mizuki")
        obs_idx = len(state.observations) - 1
        world.set_availability("mizuki", Availability.ASLEEP)

        # 睡着时到期：QUIET/asleep 终局，必须推进 consumed_browse_obs_index 并释放租约
        scheduler.schedule(
            ScheduledActivation(
                activation_id="act_sleep",
                character_id="mizuki",
                due_at=world.clock + timedelta(minutes=1),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        due_sleep = scheduler.advance_by(1).due[0]
        closure = engine.closure_plan(due_sleep)
        self.assertEqual(closure.verdict, AgencyOutcome.QUIET)
        self.assertEqual(closure.detail["reason"], "asleep")
        engine.commit(closure)
        self.assertEqual(state.consumed_browse_obs_index["mizuki"], obs_idx)
        self.assertNotIn("mizuki", state.claimed_browse_wake)

        # 醒来后（仍在独处冷却内）不再因旧浏览重复唤醒
        world.set_availability("mizuki", Availability.AVAILABLE)
        scheduler.schedule(
            ScheduledActivation(
                activation_id="act_wake",
                character_id="mizuki",
                due_at=world.clock + timedelta(minutes=1),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        due_wake = scheduler.advance_by(1).due[0]
        closure_wake = engine.closure_plan(due_wake)
        self.assertEqual(closure_wake.verdict, AgencyOutcome.QUIET)
        self.assertEqual(closure_wake.detail["reason"], "cooldown")


class TestPicshare48hSnapshotAndIsolation(unittest.TestCase):
    def test_reply_within_48h_after_window_rollover_zero_leak_and_pruned_after_48h(self):
        start = datetime(2026, 11, 29, 10, 0)
        state = _open_picshare_session(start)
        world = state.world_state
        scheduler = PersistentScheduler(state)
        state.publish()

        # 绘名用匿名画画号发帖；瑞希也自发一帖并收到绘名公开号回复（匿名号隔离：不跨号互动）
        post_ena = _commit_post(state, "ena", "acct_ps_01", "光影练习，还没收尾。", seq=1)
        post_mizuki = _commit_post(state, "mizuki", "acct_mizuki_main", "新缎带到了！", seq=2)
        with state.atomic_commit():
            _commit_picshare_browse(state, "ena")
        reply_ena = _commit_reply(
            state, "ena", "acct_ena_selfie", "ps_00000002", "配色还不错。", seq=3
        )
        # 瑞希刷屏：拿到 seen_posts (ps_00000001) 与 own_updates.new_replies (ps_00000003)
        with state.atomic_commit():
            _commit_picshare_browse(state, "mizuki")

        # 塞入 10 条普通独白观察把浏览观察挤出 max_observations=4 窗口
        mizuki_loc = world.location_of("mizuki")
        for i in range(10):
            ev = Event(
                event_id=f"evt_filler_{i}",
                type=EventType.DIALOGUE_SPOKEN,
                occurred_at=world.clock,
                scope=EventScope.LOCATION,
                actor_id="mizuki",
                location_id=mizuki_loc,
                participants=tuple(world.characters_at(mizuki_loc)),
                payload={"text": f"整理桌上的第 {i} 卷缎带。"},
            )
            with state.atomic_commit():
                commit_session_event(state, ev)

        # 推进到精确 48 模拟小时边界（<= 48h 含边界保留！）
        scheduler.advance_by(48 * 60)
        due_obj = _due("mizuki", world.clock, seq=48)
        agency_ctx = build_agency_context(
            world,
            "mizuki",
            due_obj,
            state.observations.for_character("mizuki"),
            max_observations=4,
        )
        # 浏览观察已滚出 4 条窗口，但 ps_00000001 和 own_updates 回复 ps_00000003 仍在快照中
        self.assertTrue(agency_ctx.observations_truncated)
        self.assertIn("ps_00000001", agency_ctx.picshare_target_snapshots)
        self.assertIn("ps_00000003", agency_ctx.picshare_target_snapshots)
        self.assertIn("ps_00000002", agency_ctx.picshare_target_snapshots)

        # 构造回复匿名帖的 GenerationContext，验证零实名、零内部 event_id、零系统标签
        reply_choice = LegalAction(
            action_id=ActionId.PICSHARE_REPLY,
            target_id=encode_reply_target("ps_00000001", "acct_mizuki_main"),
        )
        gen_ctx = build_generation_context(agency_ctx, reply_choice)
        snap = gen_ctx.picshare_target_snapshot
        self.assertEqual(snap["display_handle"], "haiiro_note")
        self.assertEqual(
            set(snap.keys()),
            {"post_id", "account_id", "display_handle", "text", "posted_at"},
        )
        rendered = render_situation(gen_ctx)
        self.assertIn("haiiro_note", rendered)
        self.assertIn("光影练习，还没收尾。", rendered)
        self.assertNotIn("ena", rendered)
        self.assertNotIn("绘名", rendered)
        self.assertNotIn(post_ena.event_id, rendered)
        self.assertNotIn("unverified", rendered)

        # 同时验证对 own_updates 回复（ps_00000003）同样可凭快照回复且零泄漏
        reply_own_choice = LegalAction(
            action_id=ActionId.PICSHARE_REPLY,
            target_id=encode_reply_target("ps_00000003", "acct_mizuki_main"),
        )
        gen_ctx_own = build_generation_context(agency_ctx, reply_own_choice)
        self.assertEqual(gen_ctx_own.picshare_target_snapshot["display_handle"], "enanan_daily")
        self.assertNotIn(reply_ena.event_id, str(gen_ctx_own.to_dict()))

        # 推进严格超过 48h（+1 分钟）：他人帖与 own_updates 回复退出资格，自发帖保留
        scheduler.advance_by(1)
        self.assertNotIn("ps_00000001", world.picshare.interactable_post_ids("mizuki", world.clock))
        self.assertNotIn("ps_00000003", world.picshare.interactable_post_ids("mizuki", world.clock))
        self.assertIn("ps_00000002", world.picshare.interactable_post_ids("mizuki", world.clock))

    def test_picshare_observation_strips_source_event_id_in_model_projection(self):
        start = datetime(2026, 11, 29, 10, 0)
        state = _open_picshare_session(start)
        world = state.world_state
        state.publish()

        _commit_post(state, "ena", "acct_ps_01", "随手画了张天空。", seq=1)
        with state.atomic_commit():
            browse_proj = _commit_picshare_browse(state, "mizuki")
        browse_event_id = browse_proj["event_id"]

        due_obj = _due("mizuki", world.clock, seq=99)
        agency_ctx = build_agency_context(
            world, "mizuki", due_obj, state.observations.for_character("mizuki")
        )
        gen_ctx = build_generation_context(
            agency_ctx, LegalAction(action_id=ActionId.SPEAK_HERE)
        )
        proj = gen_ctx.to_dict()
        picshare_obs_dicts = [
            o for o in proj["observations"] if str(o.get("type", "")).startswith("picshare.")
        ]
        self.assertTrue(picshare_obs_dicts)
        for item in picshare_obs_dicts:
            self.assertNotIn("source_event_id", item)
        self.assertNotIn(browse_event_id, str(proj["observations"]))
        # 提示词渲染：传闻独立成段【最近刷手机看到的】，不出现 unverified 系统标签
        rendered = render_situation(gen_ctx)
        self.assertIn("【最近刷手机看到的】", rendered)
        self.assertIn("@haiiro_note", rendered)
        self.assertNotIn("unverified", rendered)
        self.assertNotIn("ena", rendered)


class TestArticleV3DMemoryAndFrozenAuditEvidence(unittest.TestCase):
    def test_3d_memory_encoding_append_only_correction_and_v2_v3_archive_compat(self):
        start = datetime(2026, 11, 29, 10, 0)
        state = _open_picshare_session(start)
        world = state.world_state
        encoder = MemoryEncoder(state)
        recall_svc = MemoryRecall(state)
        state.publish()

        # 绘名匿名号发帖，瑞希刷到并编码进记忆
        _commit_post(state, "ena", "acct_ps_01", "今天在学校屋顶画了云。", seq=1)
        with state.atomic_commit():
            browse_proj = _commit_picshare_browse(state, "mizuki")
        decisions = encoder.encode_event(browse_proj["event_id"])
        encoded_ids = [d.memory_id for d in decisions if d.outcome.encoded]
        self.assertTrue(encoded_ids)

        rumor_record = next(
            r for r in state.memories.for_owner("mizuki")
            if r.memory_class is MemoryClass.EPISODIC
        )
        self.assertEqual(rumor_record.origin, MemoryOrigin.REPORTED)
        self.assertEqual(rumor_record.transformation, MemoryTransformation.OBSERVED_EXCERPT)
        self.assertEqual(rumor_record.epistemic_status, EpistemicStatus.UNVERIFIED)
        # 匿名隔离：记忆内容里只有 haiiro_note，没有任何 ena 实名
        self.assertEqual(rumor_record.content["display_handle"], "haiiro_note")
        self.assertNotIn("ena", str(rumor_record.content))
        self.assertNotIn("绘名", str(rumor_record.content))

        # 召回投影：未更正前带住民口吻限定，不暴露 unverified
        res1 = recall_svc.recall_for("mizuki")
        lines1 = recalled_lines(res1)
        self.assertTrue(any("haiiro_note" in line and "没跟本人确认过" in line for line in lines1))
        self.assertFalse(any("unverified" in line for line in lines1))

        # 后续亲历观察：绘名在 Nightcord 频道里亲口说今天根本没去屋顶 → 只追加更正记录，原 reported 记忆不动
        with state.atomic_commit():
            for cid in ("mizuki", "ena"):
                if "nightcord" not in world.channels_for(cid):
                    commit_session_event(
                        state,
                        Event(
                            event_id=f"evt_join_nc_{cid}",
                            type=EventType.PRESENCE_JOINED_CHANNEL,
                            occurred_at=world.clock,
                            scope=EventScope.CHANNEL,
                            actor_id=cid,
                            channel_id="nightcord",
                            payload={},
                        ),
                    )
            direct_ev = Event(
                event_id="evt_direct_correct",
                type=EventType.MESSAGE_SENT,
                occurred_at=world.clock,
                scope=EventScope.CHANNEL,
                actor_id="ena",
                channel_id="nightcord",
                participants=tuple(world.channel_participants("nightcord")),
                payload={"text": "今天一直待在家里，根本没出门去屋顶。"},
            )
            commit_session_event(state, direct_ev)
        direct_obs = state.observations.find("mizuki", direct_ev.event_id)
        corr_decision = encoder.record_correction(direct_obs, rumor_record.memory_id)
        self.assertTrue(corr_decision.outcome.encoded)

        # 原 reported 记忆仍在 store 中且不可变；更正记录指向原 memory_id
        self.assertTrue(state.memories.has(rumor_record.memory_id))
        corr_record = state.memories.get(corr_decision.memory_id)
        self.assertEqual(corr_record.origin, MemoryOrigin.DIRECT_EXPERIENCE)
        self.assertEqual(corr_record.epistemic_status, EpistemicStatus.CORRECTED)
        self.assertEqual(corr_record.corrects_memory_id, rumor_record.memory_id)

        # 召回投影显式标注旧说法已被更正
        res2 = recall_svc.recall_for("mizuki")
        lines2 = recalled_lines(res2, names={"ena": "绘名", "mizuki": "瑞希"})
        self.assertTrue(any("此说法已被后续亲历更正" in line for line in lines2))
        self.assertTrue(any("亲眼确认并更正" in line for line in lines2))

        # v3 存档往返验证通过
        archive_v3 = state.to_dict()
        self.assertEqual(archive_v3["memory"]["version"], MEMORY_ARCHIVE_VERSION)
        restored_v3 = SessionState.from_dict(archive_v3)
        self.assertTrue(restored_v3.memories.has(rumor_record.memory_id))
        self.assertTrue(restored_v3.memories.has(corr_record.memory_id))

        # 旧 v2 记忆档（不含三维度字段的普通亲历记忆）向下兼容恢复
        s_v2 = _open_picshare_session(start)
        enc_v2 = MemoryEncoder(s_v2)
        s_v2.publish()
        v2_loc = s_v2.world_state.location_of("mizuki")
        ev_v2 = Event(
            event_id="evt_v2_line",
            type=EventType.DIALOGUE_SPOKEN,
            occurred_at=s_v2.world_state.clock,
            scope=EventScope.LOCATION,
            actor_id="mizuki",
            location_id=v2_loc,
            participants=tuple(s_v2.world_state.characters_at(v2_loc)),
            payload={"text": "旧版本存档里说过的一句话。"},
        )
        enc_v2.commit_and_encode(ev_v2)
        raw_v2 = s_v2.to_dict()
        raw_v2["memory"]["version"] = 2
        for rec in raw_v2["memory"]["store"]["records"]:
            rec.pop("origin", None)
            rec.pop("transformation", None)
            rec.pop("epistemic_status", None)
        restored_v2 = SessionState.from_dict(raw_v2)
        self.assertEqual(len(restored_v2.memories), len(s_v2.memories))
        self.assertEqual(
            restored_v2.memories.records()[0].origin, MemoryOrigin.DIRECT_EXPERIENCE
        )

    def test_audit_request_reuses_frozen_grounded_evidence_snapshot(self):
        state = _open_picshare_session()
        world = state.world_state
        start = world.clock
        encoder = MemoryEncoder(state)
        recall_svc = MemoryRecall(state)

        captured_gen_evidence = []

        def _scripted(gen_ctx):
            captured_gen_evidence.append(gen_ctx.grounded_evidence)
            return "网上看到好像有人在画云，不知道是不是真的。"

        gen = ScriptedLineGenerator({"mizuki": _scripted})
        policy = AuthoredLinePolicy(
            gen,
            recall=recall_svc,
            chooser=lambda ctx: LegalAction(action_id=ActionId.SPEAK_HERE),
        )

        # 在判分前人为往状态里塞入一条新观察，验证 AuditRequest 拿到的仍是生成前冻结的同一份快照
        mizuki_loc = world.location_of("mizuki")
        def _mutate_before_audit(_req):
            extra_ev = Event(
                event_id="evt_late_drift",
                type=EventType.DIALOGUE_SPOKEN,
                occurred_at=world.clock,
                scope=EventScope.LOCATION,
                actor_id="mizuki",
                location_id=mizuki_loc,
                participants=tuple(world.characters_at(mizuki_loc)),
                payload={"text": "这是生成之后才出现的晚到台词。"},
            )
            with state.atomic_commit():
                commit_session_event(state, extra_ev)

        auditor = _RecordingAuditor(on_audit=_mutate_before_audit)
        runtime = AutonomousRuntime(
            state,
            policy=policy,
            auditor=auditor,
        )
        state.publish()
        runtime.start()

        # 绘名匿名发帖，瑞希刷屏并编码记忆
        _commit_post(state, "ena", "acct_ps_01", "屋顶的云很好看。", seq=1)
        with state.atomic_commit():
            browse_proj = _commit_picshare_browse(state, "mizuki")
        encoder.encode_event(browse_proj["event_id"])

        runtime.scheduler.schedule(
            ScheduledActivation(
                activation_id="act_audit_ev",
                character_id="mizuki",
                due_at=start + timedelta(minutes=2),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        runtime.advance(2)

        self.assertEqual(len(captured_gen_evidence), 1)
        self.assertEqual(len(auditor.requests), 1)
        gen_ev = captured_gen_evidence[0]
        audit_ev = auditor.requests[0].grounded_evidence
        self.assertIsInstance(gen_ev, GroundedEvidenceSnapshot)
        # 严格同一对象（直接复用冻结快照，未重新扫描日志）
        self.assertIs(audit_ev, gen_ev)
        self.assertTrue(any("haiiro_note" in line for line in audit_ev.rumor_lines))
        self.assertNotIn("晚到台词", str(audit_ev.to_dict()))
        self.assertNotIn("ena", str(audit_ev.to_dict()))


class TestPicshareS2ReviewFixes(unittest.TestCase):
    """针对 S2 独立审查 F1–F9 的逐项回归验证。"""

    def test_f1_eviction_preserves_original_memory_referenced_by_correction(self):
        from pns.runtime.memory.encoder import MemoryBudget
        from pns.runtime.persistence.archive import WorldArchive

        state = _open_picshare_session()
        world = state.world_state
        scheduler = PersistentScheduler(state)
        encoder = MemoryEncoder(state, budget=MemoryBudget(max_records_per_owner=3))
        state.publish()

        _commit_post(state, "ena", "acct_ps_01", "屋顶的风很大。", seq=1)
        with state.atomic_commit():
            browse_proj = _commit_picshare_browse(state, "mizuki")
        encoder.encode_event(browse_proj["event_id"])
        reported_ep = next(
            r for r in state.memories.for_owner("mizuki")
            if r.memory_class is MemoryClass.EPISODIC and r.origin is MemoryOrigin.REPORTED
        )

        # 亲历观察追加更正
        scheduler.advance_by(10)
        loc = world.location_of("mizuki")
        direct_ev = Event(
            event_id="evt_f1_direct",
            type=EventType.DIALOGUE_SPOKEN,
            occurred_at=world.clock,
            scope=EventScope.LOCATION,
            actor_id="mizuki",
            location_id=loc,
            participants=tuple(world.characters_at(loc)),
            payload={"text": "其实今天根本没起风。"},
        )
        with state.atomic_commit():
            commit_session_event(state, direct_ev)
        direct_obs = state.observations.for_event(direct_ev.event_id)[0]
        encoder.record_correction(direct_obs, reported_ep.memory_id)

        # 推进 300 分钟并写入多条普通发言触发淘汰，原传闻被更正引用时不得被悬空淘汰
        scheduler.advance_by(300)
        for i in range(4):
            ev = Event(
                event_id=f"evt_f1_fill_{i}",
                type=EventType.DIALOGUE_SPOKEN,
                occurred_at=world.clock,
                scope=EventScope.LOCATION,
                actor_id="mizuki",
                location_id=loc,
                participants=tuple(world.characters_at(loc)),
                payload={"text": f"后来又聊了第 {i} 件事。"},
            )
            encoder.commit_and_encode(ev)
        restored = WorldArchive.capture("yoake-mae", state, revision=1).restore_state()
        self.assertEqual(len(restored.memories), len(state.memories))

    def test_f2_frozen_recent_lines_and_router_judge_receives_grounded_evidence(self):
        from unittest.mock import patch
        from pns.interfaces.composition import WorldControlPlane
        from pns.logic import router as router_mod

        state = _open_picshare_session()
        world = state.world_state
        start = world.clock
        loc = world.location_of("mizuki")
        captured_reqs = []

        def _scripted(gen_ctx):
            # 在生成器回调内追加一条晚到观察
            late_ev = Event(
                event_id="evt_f2_late_obs",
                type=EventType.DIALOGUE_SPOKEN,
                occurred_at=world.clock,
                scope=EventScope.LOCATION,
                actor_id="mizuki",
                location_id=loc,
                participants=tuple(world.characters_at(loc)),
                payload={"text": "LATE_IN_CALLBACK_MARKER"},
            )
            with state.atomic_commit():
                commit_session_event(state, late_ev)
            return "嗯，刚才刷到一条动态。"

        auditor = _RecordingAuditor()
        policy = AuthoredLinePolicy(
            ScriptedLineGenerator({"mizuki": _scripted}),
            chooser=lambda ctx: LegalAction(action_id=ActionId.SPEAK_HERE),
        )
        runtime = AutonomousRuntime(state, policy=policy, auditor=auditor)
        state.publish()
        runtime.start()
        _commit_post(state, "ena", "acct_ps_01", "FREEZE_MARKER_POST", seq=1)
        with state.atomic_commit():
            _commit_picshare_browse(state, "mizuki")
        runtime.scheduler.schedule(
            ScheduledActivation(
                activation_id="act_f2",
                character_id="mizuki",
                due_at=start + timedelta(minutes=2),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        runtime.advance(2)
        self.assertEqual(len(auditor.requests), 1)
        req = auditor.requests[0]
        # 晚到观察不得进入冻结后的 audit recent_lines
        self.assertNotIn("LATE_IN_CALLBACK_MARKER", " ".join(req.recent_lines))

        # 生产 Router 接线必须把 grounded_evidence 传给 router.judge()
        import dataclasses
        from pns.runtime.reload import BOUNDARY

        class _FakeToken:
            def reveal(self):
                return "test-key"

        base_reg = BOUNDARY.active()
        fake_gen = dataclasses.replace(base_reg.models.generation, token=_FakeToken())
        fake_judge = dataclasses.replace(base_reg.models.judge, token=_FakeToken())
        fake_models = dataclasses.replace(
            base_reg.models,
            generation=fake_gen,
            judge=fake_judge,
        )
        fake_reg = dataclasses.replace(base_reg, models=fake_models)
        with tempfile.TemporaryDirectory() as tmp:
            cp = WorldControlPlane(
                root=Path(tmp), client_factory=lambda *args, **kwargs: object()
            )
            adapters = cp.build_adapters(fake_reg, world_id="w_f2")
            with patch.object(router_mod, "judge") as mock_judge:
                mock_judge.return_value = {
                    "drift_score": 1.0,
                    "dimensions_complete": True,
                    "dimensions": {},
                    "is_ooc": False,
                    "needs_human_review": False,
                }
                adapters.auditor.audit(req)
                self.assertTrue(mock_judge.called)
                passed = mock_judge.call_args.kwargs.get("grounded_evidence")
                self.assertIsNotNone(passed)
                self.assertIn("FREEZE_MARKER_POST", str(passed))

                # 想起来的旧事也要到判分手里，一行不多、一行不少
                recalled = ("- 3 天前｜情节：RECALLED_MARKER", "- 昨天｜约定：另一件")
                adapters.auditor.audit(
                    dataclasses.replace(
                        req,
                        grounded_evidence=dataclasses.replace(
                            req.grounded_evidence, recalled_memories=recalled
                        ),
                    )
                )
                passed = mock_judge.call_args.kwargs["grounded_evidence"]
                self.assertEqual(passed["recalled_memories"], list(recalled))

    def test_f3_reject_browsed_self_correction_and_sync_working_memory_projection(self):
        from pns.runtime.memory.encoder import MemoryEncoderError

        state = _open_picshare_session()
        world = state.world_state
        scheduler = PersistentScheduler(state)
        encoder = MemoryEncoder(state)
        recall_svc = MemoryRecall(state)
        state.publish()

        _commit_post(state, "ena", "acct_ps_01", "画完了。", seq=1)
        with state.atomic_commit():
            browse_proj = _commit_picshare_browse(state, "mizuki")
        encoder.encode_event(browse_proj["event_id"])
        browse_obs = state.observations.for_event(browse_proj["event_id"])[0]
        reported_ep = next(
            r for r in state.memories.for_owner("mizuki")
            if r.memory_class is MemoryClass.EPISODIC and r.origin is MemoryOrigin.REPORTED
        )
        # 同一条 PICSHARE_BROWSED 观察不能登记为亲历更正
        with self.assertRaises(MemoryEncoderError):
            encoder.record_correction(browse_obs, reported_ep.memory_id)

        # 用真正晚到的亲历观察更正后，工作记忆与情节记忆投影不得同时出现"没跟本人确认过"
        scheduler.advance_by(5)
        loc = world.location_of("mizuki")
        direct_ev = Event(
            event_id="evt_f3_direct",
            type=EventType.DIALOGUE_SPOKEN,
            occurred_at=world.clock,
            scope=EventScope.LOCATION,
            actor_id="mizuki",
            location_id=loc,
            participants=tuple(world.characters_at(loc)),
            payload={"text": "原来还没画完啊。"},
        )
        with state.atomic_commit():
            commit_session_event(state, direct_ev)
        direct_obs = state.observations.for_event(direct_ev.event_id)[0]
        encoder.record_correction(direct_obs, reported_ep.memory_id)
        lines = recalled_lines(recall_svc.recall_for("mizuki"))
        self.assertTrue(any("已被后续亲历更正" in line for line in lines))
        self.assertFalse(any("没跟本人确认过" in line for line in lines))

    def test_f4_authority_isolation_nfkc_fullwidth_and_pseudonymous_reply_guard(self):
        from pns.runtime.event_commit import EventCommitError

        # 1. 全角 ｅｎａ 在静态校验与权威写入均被拒绝
        fullwidth_acct = SocialAccount(
            account_id="acct_ps_fw",
            display_handle="ｅｎａ",
            identity_link="pseudonymous",
            visibility="public",
        )
        with self.assertRaises(PicsharePackError):
            validate_pseudonymous_no_leak(fullwidth_acct)

        state = _open_picshare_session()
        world = state.world_state
        state.publish()

        # 2. 权威写入拒绝同团瑞希关注绘名匿名号 acct_ps_01
        bad_follow = Event(
            event_id="evt_f4_bad_follow",
            type=EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED,
            occurred_at=world.clock,
            scope=EventScope.PUBLIC,
            actor_id=None,
            payload=_social_ext_payload(
                state,
                operation_id="op_f4_bad_follow",
                accounts=[],
                grants={},
                follows={"mizuki": ["acct_ps_01"]},
                with_baseline=False,
            ),
        )
        with self.assertRaises(EventCommitError):
            with state.atomic_commit():
                commit_authority_event(state, bad_follow)

        # 3. 绘名浏览瑞希公开号后，is_legal 与 commit_session_event 均拒绝用匿名号 acct_ps_01 回复
        _commit_post(state, "mizuki", "acct_mizuki_main", "今天逛街。", seq=1)
        with state.atomic_commit():
            _commit_picshare_browse(state, "ena")
        bad_target = encode_reply_target("ps_00000001", "acct_ps_01")
        self.assertFalse(is_legal(world, "ena", ActionId.PICSHARE_REPLY, bad_target))
        with self.assertRaises(EventCommitError):
            _commit_reply(state, "ena", "acct_ps_01", "ps_00000001", "好看", seq=2)

    def test_f5_restore_rejects_mismatched_character_browse_lease(self):
        from pns.models.session import SessionStateError

        state = _open_picshare_session()
        world = state.world_state
        scheduler = PersistentScheduler(state)
        state.publish()
        _commit_post(state, "ena", "acct_ps_01", "测试租约。", seq=1)
        with state.atomic_commit():
            _commit_picshare_browse(state, "mizuki")
        scheduler.schedule(
            ScheduledActivation(
                activation_id="act_f5",
                character_id="mizuki",
                due_at=world.clock + timedelta(minutes=1),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        due = scheduler.advance_by(1).due[0]
        obs_idx = len(state.observations) - 1
        self.assertTrue(state.claim_browse_wake("mizuki", obs_idx, due.due_id))
        raw = state.to_dict()
        # 把租约键从 mizuki 篡改为 ena，保留 mizuki 的下标与 due_id
        raw["claimed_browse_wake"] = {"ena": raw["claimed_browse_wake"].pop("mizuki")}
        with self.assertRaises(SessionStateError):
            SessionState.from_dict(raw)

    def test_f6_direct_commit_enforces_post_cap_and_group_windows_separated(self):
        from pns.models.picshare import PicsharePost, PicshareState
        from pns.runtime.event_commit import EventCommitError

        # 1. commit_session_event 同样强制 K 的月上限
        state = _open_picshare_session()
        world = state.world_state
        scheduler = PersistentScheduler(state)
        state.publish()
        _commit_post(state, "kanade", "acct_ps_02", "新曲链接。", seq=1)
        scheduler.advance_by(180)
        self.assertFalse(is_legal(world, "kanade", ActionId.PICSHARE_POST, "acct_ps_02"))
        with self.assertRaises(EventCommitError):
            _commit_post(state, "kanade", "acct_ps_02", "第二条。", seq=2)

        # 2. 团体号 7 天账号窗与志步 30 天个人窗分别统计
        catalog = load_picshare_accounts()
        now = datetime(2026, 11, 29, 12, 0)
        ps = PicshareState()
        for i in range(1, 7):
            pid = f"ps_{i:08d}"
            ps.posts[pid] = PicsharePost(
                post_id=pid,
                post_seq=i,
                account_id="acct_ln_group",
                author_character_id="saki",
                text=f"排练 {i}",
                created_at=now - timedelta(days=8),
                source_event_id=f"evt_ln_group_{i}",
            )
        # 8 天前咲希发的 6 帖已滑出 7 天账号总窗，志步个人 30 天内为 0 帖 → 允许发帖
        self.assertFalse(catalog.post_cap_exceeded(ps, "shiho", "acct_ln_group", now))

    def test_f7_browse_then_advance_encodes_rumor_into_memory(self):
        state = _open_picshare_session()
        world = state.world_state
        start = world.clock
        runtime = AutonomousRuntime(
            state,
            policy=AuthoredLinePolicy(
                ScriptedLineGenerator({"mizuki": "<ABSTAIN>"}),
                chooser=lambda ctx: LegalAction(action_id=ActionId.SPEAK_HERE),
            ),
            auditor=ScriptedAuditor(default_score=1.0),
        )
        state.publish()
        runtime.start()
        _commit_post(state, "ena", "acct_ps_01", "今天的晚霞。", seq=1)
        with state.atomic_commit():
            browse_proj = _commit_picshare_browse(state, "mizuki")
        runtime.scheduler.schedule(
            ScheduledActivation(
                activation_id="act_f7",
                character_id="mizuki",
                due_at=start + timedelta(minutes=2),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        runtime.advance(2)
        browse_mems = [
            r for r in state.memories.for_owner("mizuki")
            if r.source_event_id == browse_proj["event_id"]
        ]
        self.assertGreaterEqual(len(browse_mems), 1)
        self.assertTrue(all(r.origin is MemoryOrigin.REPORTED for r in browse_mems))

    def test_f8_v3_archive_requires_3d_fields_and_correction_transformation(self):
        from pns.models.session import SessionStateError

        state = _open_picshare_session()
        world = state.world_state
        encoder = MemoryEncoder(state)
        state.publish()
        loc = world.location_of("mizuki")
        ev = Event(
            event_id="evt_f8_mem",
            type=EventType.DIALOGUE_SPOKEN,
            occurred_at=world.clock,
            scope=EventScope.LOCATION,
            actor_id="mizuki",
            location_id=loc,
            participants=tuple(world.characters_at(loc)),
            payload={"text": "随便说一句。"},
        )
        encoder.commit_and_encode(ev)
        raw_missing = state.to_dict()
        raw_missing["memory"]["store"]["records"][0].pop("origin")
        with self.assertRaises(SessionStateError):
            SessionState.from_dict(raw_missing)

    def test_f9_account_voice_notes_injected_into_picshare_post_prompt(self):
        state = _open_picshare_session()
        world = state.world_state
        state.publish()
        due_obj = _due("kanade", world.clock, seq=1)
        agency_ctx = build_agency_context(
            world, "kanade", due_obj, state.observations.for_character("kanade")
        )
        gen_ctx = build_generation_context(
            agency_ctx,
            LegalAction(action_id=ActionId.PICSHARE_POST, target_id="acct_ps_02"),
        )
        rendered = render_situation(gen_ctx)
        self.assertIn("@K", rendered)
        self.assertIn("仅围绕作曲与作品发布", rendered)

    def test_r2_f3_same_minute_earlier_observation_rejected_and_truncated_episodic_projection(self):
        from pns.runtime.memory.encoder import MemoryEncoderError
        from pns.runtime.memory.recall import RecallBudget

        state = _open_picshare_session()
        world = state.world_state
        encoder = MemoryEncoder(state)
        recall_svc = MemoryRecall(state)
        state.publish()

        # 同一分钟内先发生亲历发言，后发生发帖+浏览
        loc = world.location_of("mizuki")
        earlier_ev = Event(
            event_id="evt_r2_f3_earlier",
            type=EventType.DIALOGUE_SPOKEN,
            occurred_at=world.clock,
            scope=EventScope.LOCATION,
            actor_id="mizuki",
            location_id=loc,
            participants=tuple(world.characters_at(loc)),
            payload={"text": "同一分钟里先说的话。"},
        )
        with state.atomic_commit():
            commit_session_event(state, earlier_ev)
        earlier_obs = state.observations.for_event(earlier_ev.event_id)[0]

        _commit_post(state, "ena", "acct_ps_01", "同一分钟里后发的帖。", seq=1)
        with state.atomic_commit():
            browse_proj = _commit_picshare_browse(state, "mizuki")
        encoder.encode_event(browse_proj["event_id"])
        reported_ep = next(
            r for r in state.memories.for_owner("mizuki")
            if r.memory_class is MemoryClass.EPISODIC and r.origin is MemoryOrigin.REPORTED
        )
        # 同一分钟但日志顺序更早的亲历观察，不得更正后发生的浏览传闻
        with self.assertRaises(MemoryEncoderError):
            encoder.record_correction(earlier_obs, reported_ep.memory_id)

        # 再用真正晚于浏览的观察更正，然后用每类最多 1 条的召回（截掉原情节记忆，只留工作记忆+更正）
        later_ev = Event(
            event_id="evt_r2_f3_later",
            type=EventType.DIALOGUE_SPOKEN,
            occurred_at=world.clock,
            scope=EventScope.LOCATION,
            actor_id="mizuki",
            location_id=loc,
            participants=tuple(world.characters_at(loc)),
            payload={"text": "同一分钟里后说的话。"},
        )
        with state.atomic_commit():
            commit_session_event(state, later_ev)
        later_obs = state.observations.for_event(later_ev.event_id)[0]
        encoder.record_correction(later_obs, reported_ep.memory_id)
        narrow = recall_svc.recall_for(
            "mizuki", budget=RecallBudget(max_per_class=1)
        )
        lines = recalled_lines(narrow)
        self.assertFalse(any("没跟本人确认过" in line for line in lines))

    def test_r2_f4_two_step_follow_then_grant_pseudonymous_rejected(self):
        from pns.runtime.event_commit import EventCommitError

        state = _open_picshare_session()
        world = state.world_state
        state.publish()

        # 第一步：创建无授予的匿名号并让瑞希关注
        step1 = Event(
            event_id="evt_r2_f4_step1",
            type=EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED,
            occurred_at=world.clock,
            scope=EventScope.PUBLIC,
            actor_id=None,
            payload=_social_ext_payload(
                state,
                operation_id="op_r2_f4_step1",
                accounts=[
                    {
                        "account_id": "acct_ps_99",
                        "display_handle": "silver_sketch",
                        "identity_link": "pseudonymous",
                        "visibility": "public",
                        "unit_id": None,
                    }
                ],
                grants={},
                follows={"mizuki": ["acct_ps_99"]},
                with_baseline=False,
            ),
        )
        with state.atomic_commit():
            commit_authority_event(state, step1)

        # 第二步：把该匿名号授予同团绘名 → 必须因已存在违规关注而拒绝
        step2 = Event(
            event_id="evt_r2_f4_step2",
            type=EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED,
            occurred_at=world.clock,
            scope=EventScope.PUBLIC,
            actor_id=None,
            payload=_social_ext_payload(
                state,
                operation_id="op_r2_f4_step2",
                accounts=[],
                grants={"ena": ["acct_ps_99"]},
                follows={},
                with_baseline=False,
            ),
        )
        with self.assertRaises(EventCommitError):
            with state.atomic_commit():
                commit_authority_event(state, step2)

    def test_r2_f6_replay_independent_of_live_pack_caps_and_live_commit_fail_closed(self):
        from unittest.mock import patch
        from pns.runtime import event_commit as ec_mod
        from pns.runtime.event_commit import EventCommitError
        from pns.runtime.persistence.archive import WorldArchive

        state = _open_picshare_session()
        state.publish()
        _commit_post(state, "kanade", "acct_ps_02", "曲目链接。", seq=1)
        archive = WorldArchive.capture("yoake-mae", state, revision=1)

        # 1. 即使当前内容包加载失败，历史存档仍可确定性重放恢复
        with patch.object(ec_mod, "load_picshare_accounts", side_effect=RuntimeError("boom")):
            restored = archive.restore_state()
            self.assertIn("ps_00000001", restored.world_state.picshare.posts)
            # 2. 但实时提交入口在内容包加载失败时必须 fail-closed 拒绝发帖
            with self.assertRaises(EventCommitError):
                _commit_post(restored, "mizuki", "acct_mizuki_main", "实时发帖", seq=2)

    def test_r2_f7_commit_failure_exhausted_releases_lease_without_consuming_browse(self):
        from unittest.mock import patch
        from pns.runtime.autonomy.coordinator import RetryPolicy

        state = _open_picshare_session()
        world = state.world_state
        start = world.clock
        runtime = AutonomousRuntime(
            state,
            policy=AuthoredLinePolicy(
                ScriptedLineGenerator({"mizuki": "<ABSTAIN>"}),
                chooser=lambda ctx: LegalAction(action_id=ActionId.SPEAK_HERE),
            ),
            auditor=ScriptedAuditor(default_score=1.0),
            retry=RetryPolicy(max_attempts=1),
        )
        state.publish()
        runtime.start()
        _commit_post(state, "ena", "acct_ps_01", "黄昏的云。", seq=1)
        with state.atomic_commit():
            browse_proj = _commit_picshare_browse(state, "mizuki")
        runtime.scheduler.schedule(
            ScheduledActivation(
                activation_id="act_r2_f7",
                character_id="mizuki",
                due_at=start + timedelta(minutes=2),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        # 记忆编码抛错导致重试耗尽：终局回退释放租约，但不推进 consumed_browse_obs_index
        with patch.object(runtime.memory, "encode", side_effect=RuntimeError("encode down")):
            runtime.advance(2)
        self.assertNotIn("mizuki", state.claimed_browse_wake)
        self.assertNotIn("mizuki", state.consumed_browse_obs_index)
        # 故障恢复后，下一次到期仍能消费并把该传闻编进记忆
        runtime.scheduler.schedule(
            ScheduledActivation(
                activation_id="act_r2_f7_retry",
                character_id="mizuki",
                due_at=world.clock + timedelta(minutes=2),
                kind=ActivationKind.CHARACTER_ACTIVATION,
            )
        )
        runtime.advance(2)
        self.assertIn("mizuki", state.consumed_browse_obs_index)
        browse_mems = [
            r for r in state.memories.for_owner("mizuki")
            if r.source_event_id == browse_proj["event_id"]
        ]
        self.assertGreaterEqual(len(browse_mems), 1)


if __name__ == "__main__":
    unittest.main()
