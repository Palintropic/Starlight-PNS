# tests/test_world3_picshare_s1.py — WORLD-3 S1（Picshare 底座、P6 异步曝光与 WORLD-2/v5 兼容）对抗验收
import copy
from datetime import datetime, timedelta
import unittest
from unittest.mock import patch

from pns.models.action import (
    ActionId,
    ActionProposal,
    AnchorKind,
    action_definition,
    verify_agency_event,
)
from pns.models.activation import ActivationDue, ActivationKind
from pns.models.authored import GenerationAudit
from pns.models.event import Event, EventScope, EventType
from pns.models.exposure import ExposureDecision, ExposureReason
from pns.models.observation import Observation
from pns.models.picshare import (
    MAX_PICSHARE_POST_SEQ,
    PicshareError,
    SocialAccount,
    decode_reply_target,
    encode_reply_target,
    format_picshare_post_id,
)
from pns.models.session import SessionState
from pns.models.world_state import ActivityKind, Availability
from pns.runtime.agency.effects import event_for_proposal
from pns.runtime.agency.preconditions import is_legal, legal_actions
from pns.runtime.event_commit import (
    EventCommitError,
    _commit_picshare_browse,
    commit_authority_event,
    commit_event,
    commit_session_event,
    social_state_fingerprint,
)
from pns.runtime.persistence.archive import (
    WORLD_ARCHIVE_VERSION,
    ArchiveError,
    WorldArchive,
)
from pns.runtime.world2_baseline import (
    BASELINE_SCHEMA,
    BASELINE_SCHEMA_V1,
    WORLD_FIELDS_V1,
    build_baseline,
)
from pns.runtime.world2_replay import WorldReplayError, verify_world2_history
from test_world2_ledger import (
    BOUNDARY,
    _admitted_world,
    _advance,
    _event as _w2_event,
    _extension_payload,
    _old_world_state,
)


def _audit_for(proposal: ActionProposal, audited_at: datetime) -> GenerationAudit:
    return GenerationAudit(
        proposal_id=proposal.proposal_id,
        character_id=proposal.character_id,
        payload=dict(proposal.payload),
        drift_score=1.0,
        threshold=4.0,
        audited_at=audited_at,
        evaluator_model="test-judge",
        action_id=proposal.action_id.value,
        target_id=proposal.target_id,
    )


def _due(character_id: str, fired_at: datetime, seq: int = 1) -> ActivationDue:
    return ActivationDue(
        activation_id=f"act_{character_id}",
        kind=ActivationKind.CHARACTER_ACTIVATION,
        due_at=fired_at,
        fired_at=fired_at,
        sequence=seq,
        character_id=character_id,
    )


def _social_ext_payload(
    state: SessionState,
    *,
    operation_id: str,
    accounts,
    grants,
    follows,
    with_baseline: bool,
):
    world = state.world_state
    before_fp = social_state_fingerprint(
        world.social_accounts, world.social_account_grants, world.picshare.follows
    )
    after_accounts = {
        **world.social_accounts,
        **{a["account_id"]: SocialAccount.from_dict(a) for a in accounts},
    }
    after_grants = {cid: set(aids) for cid, aids in world.social_account_grants.items()}
    for cid, aids in grants.items():
        after_grants.setdefault(cid, set()).update(aids)
    after_follows = {cid: set(aids) for cid, aids in world.picshare.follows.items()}
    for cid, aids in follows.items():
        after_follows.setdefault(cid, set()).update(aids)
    after_fp = social_state_fingerprint(after_accounts, after_grants, after_follows)

    baseline = None
    if with_baseline:
        rhythms = BOUNDARY.active().rhythms()
        resident_rhythms = {cid: rhythms[cid] for cid in state.characters}
        baseline = build_baseline(state, resident_rhythms)

    return {
        "operation_id": operation_id,
        "envelope": {"source": "test", "reason": "picshare-s1"},
        "accounts": list(accounts),
        "grants": dict(grants),
        "follows": dict(follows),
        "fingerprints": {"before": before_fp, "after": after_fp},
        "baseline": baseline,
    }


def _default_accounts_spec():
    accounts = [
        {
            "account_id": "acct_mizuki_main",
            "display_handle": "Amia",
            "identity_link": "public_self",
            "visibility": "public",
            "unit_id": None,
        },
        {
            "account_id": "acct_ps_01",
            "display_handle": "palette_night",
            "identity_link": "public_self",
            "visibility": "public",
            "unit_id": None,
        },
        {
            "account_id": "acct_ps_02",
            "display_handle": "K",
            "identity_link": "public_self",
            "visibility": "public",
            "unit_id": None,
        },
    ]
    grants = {
        "mizuki": ["acct_mizuki_main"],
        "ena": ["acct_ps_01"],
        "kanade": ["acct_ps_02"],
    }
    follows = {
        "mizuki": ["acct_ps_01"],
        "ena": ["acct_mizuki_main"],
    }
    return accounts, grants, follows


def _wake_and_idle(state: SessionState, character_id: str, event_id: str) -> None:
    world = state.world_state
    if world.availability_of(character_id) is Availability.ASLEEP:
        world.set_availability(character_id, Availability.AVAILABLE)
    if world.activity_of(character_id).kind is not ActivityKind.IDLE:
        commit_session_event(
            state,
            Event(
                event_id=event_id,
                type=EventType.CHARACTER_ACTIVITY_CHANGED,
                occurred_at=world.clock,
                scope=EventScope.PRIVATE,
                actor_id=character_id,
                payload={"activity": ActivityKind.IDLE.value},
            ),
        )


def _commit_post(
    state: SessionState,
    character_id: str,
    account_id: str,
    text: str,
    *,
    seq: int = 1,
    title=None,
) -> Event:
    world = state.world_state
    payload = {"text": text}
    if title is not None:
        payload["title"] = title
    proposal = ActionProposal(
        proposal_id=f"prop_post_{character_id}_{seq}",
        character_id=character_id,
        action_id=ActionId.PICSHARE_POST,
        target_id=account_id,
        payload=payload,
    )
    due = _due(character_id, world.clock, seq=seq)
    audit = _audit_for(proposal, world.clock)
    event = event_for_proposal(
        world, state.events, state.session_id, due, proposal, policy="test", audit=audit
    )
    commit_session_event(state, event)
    verify_agency_event(
        event,
        state.session_id,
        due,
        proposal,
        occurred_at=event.occurred_at,
        policy="test",
        audit=audit,
    )
    return event


def _commit_reply(
    state: SessionState,
    character_id: str,
    reply_to_post_id: str,
    account_id: str,
    text: str,
    *,
    seq: int = 1,
) -> Event:
    world = state.world_state
    target = encode_reply_target(reply_to_post_id, account_id)
    proposal = ActionProposal(
        proposal_id=f"prop_reply_{character_id}_{seq}",
        character_id=character_id,
        action_id=ActionId.PICSHARE_REPLY,
        target_id=target,
        payload={"text": text},
    )
    due = _due(character_id, world.clock, seq=seq)
    audit = _audit_for(proposal, world.clock)
    event = event_for_proposal(
        world, state.events, state.session_id, due, proposal, policy="test", audit=audit
    )
    commit_session_event(state, event)
    verify_agency_event(
        event,
        state.session_id,
        due,
        proposal,
        occurred_at=event.occurred_at,
        policy="test",
        audit=audit,
    )
    return event


def _commit_like(
    state: SessionState,
    character_id: str,
    target_post_id: str,
    *,
    seq: int = 1,
) -> Event:
    world = state.world_state
    proposal = ActionProposal(
        proposal_id=f"prop_like_{character_id}_{seq}",
        character_id=character_id,
        action_id=ActionId.PICSHARE_LIKE,
        target_id=target_post_id,
        payload={},
    )
    due = _due(character_id, world.clock, seq=seq)
    event = event_for_proposal(
        world, state.events, state.session_id, due, proposal, policy="test"
    )
    commit_session_event(state, event)
    verify_agency_event(
        event,
        state.session_id,
        due,
        proposal,
        occurred_at=event.occurred_at,
        policy="test",
    )
    return event


class PicshareS1AcceptanceTests(unittest.TestCase):
    def _new_world_with_social_baseline(self) -> SessionState:
        state = _old_world_state()
        accounts, grants, follows = _default_accounts_spec()
        payload = _social_ext_payload(
            state,
            operation_id="op-social-1",
            accounts=accounts,
            grants=grants,
            follows=follows,
            with_baseline=True,
        )
        commit_authority_event(
            state,
            _w2_event(
                state.world_state,
                EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED,
                payload,
                "w3:social:1",
            ),
        )
        return state

    # ① 全链路：无旧基准新世界 + 有旧 v1 基准世界 + v4→v5 升级
    def test_end_to_end_new_world_post_exposure_browse_reply_checkpoint_restore(self):
        state = self._new_world_with_social_baseline()
        world = state.world_state
        _wake_and_idle(state, "ena", "act:ena:idle")
        _wake_and_idle(state, "mizuki", "act:mizuki:idle")
        # 奏进入 resting（睡眠）事件，验证旁观者睡眠得到 UNAVAILABLE 且零观察，且重放一致
        if world.activity_of("kanade").kind is not ActivityKind.RESTING:
            commit_session_event(
                state,
                Event(
                    event_id="act:kanade:rest",
                    type=EventType.CHARACTER_ACTIVITY_CHANGED,
                    occurred_at=world.clock,
                    scope=EventScope.PRIVATE,
                    actor_id="kanade",
                    payload={"activity": ActivityKind.RESTING.value},
                ),
            )

        # 绘名用匿名画画号发帖
        post_event = _commit_post(state, "ena", "acct_ps_01", "今天把线稿画完了。", seq=1)
        self.assertEqual(post_event.payload["post_id"], "ps_00000001")
        self.assertIsNone(post_event.location_id)
        self.assertIsNone(post_event.channel_id)
        self.assertIs(action_definition(ActionId.PICSHARE_POST).anchor_kind, AnchorKind.NONE)

        # 验证曝光判定：本人 SELF_ACTION、清醒旁观者 PUBLIC_NOT_PERCEIVED、睡眠旁观者 UNAVAILABLE
        decisions = {
            d.character_id: d.reason
            for d in state.exposures.decisions()
            if d.event_id == post_event.event_id
        }
        self.assertIs(decisions["ena"], ExposureReason.SELF_ACTION)
        self.assertIs(decisions["mizuki"], ExposureReason.PUBLIC_NOT_PERCEIVED)
        self.assertIs(decisions["kanade"], ExposureReason.UNAVAILABLE)
        # 旁观者零 Observation
        post_observers = [
            o.observer_id
            for o in state.observations.observations()
            if o.source_event_id == post_event.event_id
        ]
        self.assertEqual(post_observers, ["ena"])

        # 刷屏前，瑞希不能回复或点赞
        self.assertFalse(
            is_legal(world, "mizuki", ActionId.PICSHARE_REPLY, "ps_00000001@acct_mizuki_main")
        )
        self.assertFalse(is_legal(world, "mizuki", ActionId.PICSHARE_LIKE, "ps_00000001"))

        # 瑞希通过专用入口刷屏
        browse_proj = _commit_picshare_browse(state, "mizuki")
        seen = browse_proj["payload"]["seen_posts"]
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["post_id"], "ps_00000001")
        self.assertEqual(seen[0]["account_id"], "acct_ps_01")
        self.assertEqual(seen[0]["display_handle"], "palette_night")
        # 匿名防泄漏：快照与观察里绝不含 actor_id 或内部 event_id
        self.assertNotIn("actor_id", seen[0])
        self.assertNotIn("source_event_id", seen[0])
        self.assertNotIn("ena", seen[0]["post_id"])
        self.assertNotIn("ena", seen[0]["account_id"])

        # 刷完后合法动作枚举包含回复与点赞
        actions, _ = legal_actions(world, "mizuki")
        reply_target = encode_reply_target("ps_00000001", "acct_mizuki_main")
        self.assertEqual(decode_reply_target(reply_target), ("ps_00000001", "acct_mizuki_main"))
        self.assertTrue(any(a.action_id is ActionId.PICSHARE_REPLY and a.target_id == reply_target for a in actions))
        self.assertTrue(any(a.action_id is ActionId.PICSHARE_LIKE and a.target_id == "ps_00000001" for a in actions))

        # 瑞希合法回复
        reply_event = _commit_reply(state, "mizuki", "ps_00000001", "acct_mizuki_main", "线稿好利落！", seq=2)
        self.assertEqual(reply_event.payload["post_id"], "ps_00000002")

        # checkpoint 写 v5 并恢复验证
        archive = WorldArchive.capture("world3", state, revision=1)
        self.assertEqual(archive.version, WORLD_ARCHIVE_VERSION)
        self.assertEqual(archive.version, 5)
        restored = WorldArchive.from_dict(archive.to_dict()).restore_state()
        self.assertEqual(restored.world_state.picshare.next_seq, 2)
        self.assertIn("ps_00000002", restored.world_state.picshare.pending_own_replies["ena"])

    def test_legacy_v1_baseline_world_admits_social_accounts_and_restores(self):
        state = _admitted_world()
        # 把首笔地点扩展的 baseline 降成 v1 形状，模拟现有生产 yoake-mae 存档
        raw = state.to_dict()
        ext_entry = next(
            e for e in raw["events"]["events"] if e["type"] == EventType.WORLD_LOCATIONS_EXTENDED.value
        )
        ext_entry["payload"]["baseline"]["schema"] = BASELINE_SCHEMA_V1
        ext_entry["payload"]["baseline"]["world"] = {
            k: ext_entry["payload"]["baseline"]["world"][k] for k in WORLD_FIELDS_V1
        }
        v1_state = SessionState.from_dict(raw)
        verify_world2_history(v1_state)

        # 在已有 v1 基准的世界里追加 social_accounts_extended（baseline=None）
        accounts, grants, follows = _default_accounts_spec()
        payload = _social_ext_payload(
            v1_state,
            operation_id="op-social-after-v1",
            accounts=accounts,
            grants=grants,
            follows=follows,
            with_baseline=False,
        )
        commit_authority_event(
            v1_state,
            _w2_event(
                v1_state.world_state,
                EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED,
                payload,
                "w3:social:v1",
            ),
        )
        _wake_and_idle(v1_state, "ena", "act:v1:ena")
        _wake_and_idle(v1_state, "mizuki", "act:v1:mizuki")
        _commit_post(v1_state, "ena", "acct_ps_01", "v1 世界里的新画。", seq=1)
        _commit_picshare_browse(v1_state, "mizuki")

        archive = WorldArchive.capture("yoake", v1_state, revision=2)
        restored = WorldArchive.from_dict(archive.to_dict()).restore_state()
        self.assertEqual(restored.world_state.picshare.next_seq, 1)

    def test_v4_archive_upgrades_cleanly_to_v5_and_restores_again(self):
        state = _old_world_state()
        raw_archive = WorldArchive.capture("legacy4", state, revision=1).to_dict()
        raw_archive["version"] = 4
        restored_v4 = WorldArchive.from_dict(raw_archive).restore_state()
        v5_archive = WorldArchive.capture("legacy4", restored_v4, revision=2)
        self.assertEqual(v5_archive.version, 5)
        restored_v5 = WorldArchive.from_dict(v5_archive.to_dict()).restore_state()
        self.assertEqual(restored_v5.session_id, state.session_id)

    # ② 双公开入口拒绝浏览 + 基准前禁令 + 首份 v2 基准/无基准快照预填账号必拒
    def test_public_commit_entries_refuse_picshare_browsed(self):
        state = self._new_world_with_social_baseline()
        world = state.world_state
        _wake_and_idle(state, "ena", "act:ena")
        _wake_and_idle(state, "mizuki", "act:mizuki")
        _commit_post(state, "ena", "acct_ps_01", "测试帖子。", seq=1)
        seen, own = world.picshare.compute_browse_payload(
            "mizuki", world.clock, world.social_accounts
        )
        forged = Event(
            event_id="forged:browse",
            type=EventType.PICSHARE_BROWSED,
            occurred_at=world.clock,
            scope=EventScope.PRIVATE,
            actor_id="mizuki",
            payload={"seen_posts": seen, "own_updates": own},
        )
        with self.assertRaisesRegex(EventCommitError, "专用提交入口"):
            commit_event(world, state.events, forged)
        with self.assertRaisesRegex(EventCommitError, "专用提交入口"):
            commit_session_event(state, forged)

    def test_pre_baseline_picshare_commit_refused(self):
        state = _old_world_state()
        _wake_and_idle(state, "mizuki", "act:m")
        with self.assertRaisesRegex(EventCommitError, "基准之前"):
            _commit_picshare_browse(state, "mizuki")

    def test_v2_baseline_with_prefilled_social_accounts_refused_at_restore(self):
        state = _admitted_world()
        raw = state.to_dict()
        acct = {
            "account_id": "acct_sneak",
            "display_handle": "Sneak",
            "identity_link": "public_self",
            "visibility": "public",
            "unit_id": None,
        }
        ext = next(
            e for e in raw["events"]["events"] if e["type"] == EventType.WORLD_LOCATIONS_EXTENDED.value
        )
        ext["payload"]["baseline"]["world"]["social_accounts"] = {"acct_sneak": acct}
        ext["payload"]["baseline"]["world"]["social_account_grants"] = {"mizuki": ["acct_sneak"]}
        raw["world_state"]["social_accounts"] = {"acct_sneak": acct}
        raw["world_state"]["social_account_grants"] = {"mizuki": ["acct_sneak"]}
        tampered_state = SessionState.from_dict(raw)
        with self.assertRaisesRegex(WorldReplayError, "必须全空"):
            verify_world2_history(tampered_state)

    def test_no_baseline_snapshot_with_prefilled_social_accounts_refused(self):
        state = _old_world_state()
        raw_archive = WorldArchive.capture("nobase", state, revision=1).to_dict()
        acct = {
            "account_id": "acct_sneak",
            "display_handle": "Sneak",
            "identity_link": "public_self",
            "visibility": "public",
            "unit_id": None,
        }
        raw_archive["state"]["world_state"]["social_accounts"] = {"acct_sneak": acct}
        raw_archive["state"]["world_state"]["social_account_grants"] = {"mizuki": ["acct_sneak"]}
        with self.assertRaisesRegex(ArchiveError, "必须全空"):
            WorldArchive.from_dict(raw_archive).restore_state()

    # ③ 单注孤儿曝光（v4/v5、有/无基准、写盘前）+ 孤儿观察 + 伪造曝光 + 篡改浏览快照必拒
    def test_orphan_exposure_rejected_on_v4_v5_and_checkpoint_write(self):
        for label, state in (
            ("no_baseline", _old_world_state()),
            ("with_baseline", self._new_world_with_social_baseline()),
        ):
            with self.subTest(label=label):
                archive_dict = WorldArchive.capture("orphan", state, revision=1).to_dict()
                orphan_decision = ExposureDecision(
                    event_id="evt_missing_ghost",
                    character_id="mizuki",
                    reason=ExposureReason.PRIVATE_SCOPE_DENIED,
                    evaluated_at=state.world_state.clock,
                    detail={"scope": "private"},
                )
                # v5 恢复拒收
                v5_bad = copy.deepcopy(archive_dict)
                v5_bad["state"]["exposures"]["decisions"].append(orphan_decision.to_dict())
                with self.assertRaisesRegex(ArchiveError, "孤儿曝光"):
                    WorldArchive.from_dict(v5_bad).restore_state()
                # v4 恢复也拒收（杜绝恢复后写 v5 自锁）
                v4_bad = copy.deepcopy(v5_bad)
                v4_bad["version"] = 4
                with self.assertRaisesRegex(ArchiveError, "孤儿曝光"):
                    WorldArchive.from_dict(v4_bad).restore_state()
                # 写 v5 checkpoint 前同样拒收
                with self.assertRaisesRegex(ArchiveError, "孤儿曝光"):
                    WorldArchive.from_state_payload("orphan", v5_bad["state"], revision=2)
                state_copy = SessionState.from_dict(state.to_dict())
                state_copy.exposures._append(orphan_decision)
                with self.assertRaisesRegex(ArchiveError, "孤儿曝光"):
                    WorldArchive.capture("orphan", state_copy, revision=2)

    def test_orphan_picshare_observation_and_tampered_exposure_or_snapshot_rejected(self):
        state = self._new_world_with_social_baseline()
        _wake_and_idle(state, "ena", "act:ena")
        _wake_and_idle(state, "mizuki", "act:mizuki")
        post_event = _commit_post(state, "ena", "acct_ps_01", "原帖。", seq=1)
        browse_proj = _commit_picshare_browse(state, "mizuki")
        base_archive = WorldArchive.capture("tamper", state, revision=1).to_dict()

        # 1. 孤儿 picshare.browsed 观察（有基准 & 无基准）
        orphan_obs = Observation(
            source_event_id="evt_ghost_browse",
            observer_id="mizuki",
            reason=ExposureReason.SELF_ACTION,
            observed_at=state.world_state.clock,
            perceived={"type": "picshare.browsed", "actor_id": "mizuki"},
        ).to_dict()
        bad_obs = copy.deepcopy(base_archive)
        bad_obs["state"]["observations"]["observations"].append(orphan_obs)
        with self.assertRaisesRegex(ArchiveError, "孤儿 Picshare 观察"):
            WorldArchive.from_dict(bad_obs).restore_state()

        nobase_archive = WorldArchive.capture("nobase_obs", _old_world_state(), revision=1).to_dict()
        nobase_archive["state"]["observations"]["observations"].append(orphan_obs)
        with self.assertRaisesRegex(ArchiveError, "孤儿 Picshare 观察"):
            WorldArchive.from_dict(nobase_archive).restore_state()

        # 2. 伪造曝光判定（连 exposed 一起改过解码层，仍被重放互验拦下）
        bad_exp = copy.deepcopy(base_archive)
        for d in bad_exp["state"]["exposures"]["decisions"]:
            if d["event_id"] == post_event.event_id and d["character_id"] == "mizuki":
                d["reason"] = ExposureReason.PUBLIC_VISIBLE.value
                d["exposed"] = True
        with self.assertRaisesRegex(ArchiveError, "存档曝光判定与重算结果不一致"):
            WorldArchive.from_dict(bad_exp).restore_state()

        # 3. 篡改浏览快照正文
        bad_snap = copy.deepcopy(base_archive)
        for e in bad_snap["state"]["events"]["events"]:
            if e["event_id"] == browse_proj["event_id"]:
                e["payload"]["seen_posts"][0]["text"] = "被篡改的正文"
        with self.assertRaisesRegex(ArchiveError, "确定性重算结果不一致"):
            WorldArchive.from_dict(bad_snap).restore_state()

    # ④ 序号上限 99_999_999 与匿名账号防泄漏
    def test_post_seq_upper_bound_and_pseudonymous_leak_guard(self):
        self.assertEqual(format_picshare_post_id(MAX_PICSHARE_POST_SEQ), "ps_99999999")
        with self.assertRaises(PicshareError):
            format_picshare_post_id(MAX_PICSHARE_POST_SEQ + 1)

        state = _old_world_state()
        bad_accounts = [
            {
                "account_id": "acct_ena_secret",
                "display_handle": "secret",
                "identity_link": "pseudonymous",
                "visibility": "public",
                "unit_id": None,
            }
        ]
        payload = _social_ext_payload(
            state,
            operation_id="op-bad-anon",
            accounts=bad_accounts,
            grants={"ena": ["acct_ena_secret"]},
            follows={},
            with_baseline=True,
        )
        with self.assertRaisesRegex(EventCommitError, "不得包含住民标识"):
            commit_authority_event(
                state,
                _w2_event(
                    state.world_state,
                    EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED,
                    payload,
                    "w3:bad:anon",
                ),
            )

    # ⑤ 主时间线 24h 过滤、own_updates 跨 24h 窗 6 取 3、点赞 23:59 vs 24:01、48h 边界
    def test_own_updates_cross_window_6_take_3_and_main_feed_24h_cutoff(self):
        state = self._new_world_with_social_baseline()
        world = state.world_state
        _wake_and_idle(state, "ena", "act:ena")
        _wake_and_idle(state, "mizuki", "act:mizuki")
        _wake_and_idle(state, "kanade", "act:kanade")

        # t=0: 绘名发帖 ps_00000001
        _commit_post(state, "ena", "acct_ps_01", "新画草图", seq=1)
        # 瑞希与奏都刷到该帖
        _commit_picshare_browse(state, "mizuki")
        _commit_picshare_browse(state, "kanade")

        # 24 小时内共收到 6 条他人回复（交替推进 30 分钟满足回复冷却）
        reply_ids = []
        for idx in range(6):
            _advance(state, 35, f"tick:r{idx}")
            actor = "mizuki" if idx % 2 == 0 else "kanade"
            acct = "acct_mizuki_main" if actor == "mizuki" else "acct_ps_02"
            ev = _commit_reply(state, actor, "ps_00000001", acct, f"回复 #{idx + 1}", seq=10 + idx)
            reply_ids.append(ev.payload["post_id"])

        # 推进到 t=23h50m（距发帖 23:50），绘名首刷：拿到最新 3 条 [6, 5, 4]
        remaining_to_2350 = (23 * 60 + 50) - (6 * 35)
        _advance(state, remaining_to_2350, "tick:to2350")
        b1 = _commit_picshare_browse(state, "ena")
        got1 = [r["post_id"] for r in b1["payload"]["own_updates"][0]["new_replies"]]
        self.assertEqual(got1, [reply_ids[5], reply_ids[4], reply_ids[3]])

        # 推进 60 分钟到 t=24h50m（父帖已超 24h！），绘名再刷：仍拿到剩余 [3, 2, 1]
        _advance(state, 60, "tick:to2450")
        b2 = _commit_picshare_browse(state, "ena")
        got2 = [r["post_id"] for r in b2["payload"]["own_updates"][0]["new_replies"]]
        self.assertEqual(got2, [reply_ids[2], reply_ids[1], reply_ids[0]])

        # 超过 24h 的旧帖不再进入主时间线候选池（真冬从未刷过，此时 24:50 刷不到）
        _wake_and_idle(state, "mafuyu", "act:mafuyu")
        with self.assertRaisesRegex(EventCommitError, "没有可刷到"):
            _commit_picshare_browse(state, "mafuyu")

        # 48h 修剪边界：t=24:50 交付的回复在 +48h 恰好仍可互动，+48h1m 超窗失效
        at_48h = world.clock + timedelta(hours=48)
        self.assertIn(reply_ids[0], world.picshare.interactable_post_ids("ena", at_48h))
        self.assertNotIn(
            reply_ids[0], world.picshare.interactable_post_ids("ena", at_48h + timedelta(minutes=1))
        )
        # 自发帖始终保留互动资格
        self.assertIn("ps_00000001", world.picshare.interactable_post_ids("ena", at_48h + timedelta(days=10)))

    def test_like_2359_vs_2401_cross_window_delivery_and_no_resend(self):
        for minute_offset, expected_likes in ((23 * 60 + 59, 1), (24 * 60 + 1, 0)):
            with self.subTest(minute_offset=minute_offset):
                state = self._new_world_with_social_baseline()
                world = state.world_state
                _wake_and_idle(state, "ena", "act:ena")
                _wake_and_idle(state, "mizuki", "act:mizuki")

                _commit_post(state, "ena", "acct_ps_01", "点赞窗口测试", seq=1)
                _commit_picshare_browse(state, "mizuki")

                _advance(state, minute_offset, "tick:like")
                _commit_like(state, "mizuki", "ps_00000001", seq=1)
                post = world.picshare.posts["ps_00000001"]
                self.assertEqual(post.like_count, 1)
                self.assertEqual(post.notifiable_like_count, expected_likes)

                # 推进到 24:50，绘名首次刷屏
                _advance(state, (24 * 60 + 50) - minute_offset, "tick:browse")
                if expected_likes == 1:
                    b1 = _commit_picshare_browse(state, "ena")
                    self.assertEqual(b1["payload"]["own_updates"][0]["new_likes"], 1)
                    # 再推进 60 分钟重刷：无新互动，不重发
                    _advance(state, 60, "tick:rebrowse")
                    with self.assertRaisesRegex(EventCommitError, "没有可刷到"):
                        _commit_picshare_browse(state, "ena")
                    # 存档恢复后同样不重发
                    restored = WorldArchive.from_dict(
                        WorldArchive.capture("likew", state, revision=1).to_dict()
                    ).restore_state()
                    with self.assertRaisesRegex(EventCommitError, "没有可刷到"):
                        _commit_picshare_browse(restored, "ena")
                else:
                    with self.assertRaisesRegex(EventCommitError, "没有可刷到"):
                        _commit_picshare_browse(state, "ena")

    # ⑥ 写入后注错必整体回滚（含曝光与观察实际写入后的故障点）
    def test_injected_failure_after_exposure_rolls_back_all_state(self):
        state = self._new_world_with_social_baseline()
        _wake_and_idle(state, "ena", "act:ena")
        before_dict = state.to_dict()

        real_record = state.record_observations

        def record_then_boom(decisions, observations):
            real_record(decisions, observations)
            raise RuntimeError("injected-after-write")

        with patch.object(state, "record_observations", side_effect=record_then_boom):
            with self.assertRaisesRegex(RuntimeError, "injected-after-write"):
                _commit_post(state, "ena", "acct_ps_01", "应当回滚", seq=1)

        self.assertEqual(state.to_dict(), before_dict)

    # ⑦ R1 审查回归：F1 分卷孤儿曝光 + verify_world2_history、F2 中日文名/别名与 SELF_ACTION 无 actor_id、
    #    F3 commit_event 拒写 Picshare、F4 JSON 严格类型相等、F5 孤儿观察写盘前与 picshare.forged、F6 目标类型与上限一致
    def test_f1_segmented_payload_and_verify_world2_reject_orphan_exposure(self):
        from pns.runtime.persistence.archive import describe_segment, encode_segment

        state = self._new_world_with_social_baseline()
        _wake_and_idle(state, "ena", "act:ena")
        _commit_post(state, "ena", "acct_ps_01", "分卷测试", seq=1)
        all_events = state.to_dict()["events"]["events"]
        blob = encode_segment(all_events[:1])
        seg = describe_segment(1, all_events[:1], blob)
        active_payload = state.to_dict(events_from=1)

        # 不提供 known_event_types 时带分卷必拒
        with self.assertRaisesRegex(ArchiveError, "known_event_types"):
            WorldArchive.from_state_payload(
                "segw", active_payload, revision=2, segments=(seg,)
            )

        # 提供 known_event_types 但注入孤儿曝光时必拒
        known_types = {e["event_id"]: e["type"] for e in all_events}
        orphan = ExposureDecision(
            event_id="evt_missing_seg",
            character_id="mizuki",
            reason=ExposureReason.PRIVATE_SCOPE_DENIED,
            evaluated_at=state.world_state.clock,
            detail={"scope": "private"},
        )
        bad_payload = copy.deepcopy(active_payload)
        bad_payload["exposures"]["decisions"].append(orphan.to_dict())
        with self.assertRaisesRegex(ArchiveError, "孤儿曝光"):
            WorldArchive.from_state_payload(
                "segw", bad_payload, revision=2, segments=(seg,), known_event_types=known_types
            )

        # R2-F5：来源 ID 存在但事件类型不符（如 picshare.forged 指着真实 picshare.posted）写盘前必拒
        posted_id = next(
            e["event_id"] for e in all_events if e["type"] == EventType.PICSHARE_POSTED.value
        )
        mismatched_obs = Observation(
            source_event_id=posted_id,
            observer_id="mizuki",
            reason=ExposureReason.SELF_ACTION,
            observed_at=state.world_state.clock,
            perceived={"type": "picshare.forged"},
        )
        bad_obs_payload = copy.deepcopy(active_payload)
        bad_obs_payload["observations"]["observations"].append(mismatched_obs.to_dict())
        with self.assertRaisesRegex(ArchiveError, "不一致"):
            WorldArchive.from_state_payload(
                "segw", bad_obs_payload, revision=2, segments=(seg,), known_event_types=known_types
            )
        state_bad_obs = SessionState.from_dict(state.to_dict())
        state_bad_obs.observations._append(mismatched_obs)
        with self.assertRaisesRegex(ArchiveError, "不一致"):
            WorldArchive.capture("segw", state_bad_obs, revision=2)

        # R3-F5：传入与活动段事件类型冲突的 known_event_types 也必拒
        spoofed_types = dict(known_types)
        spoofed_types[posted_id] = EventType.PICSHARE_LIKED.value
        with self.assertRaisesRegex(ArchiveError, "known_event_types 与活动段事件"):
            WorldArchive.from_state_payload(
                "segw", active_payload, revision=2, segments=(seg,), known_event_types=spoofed_types
            )

        # 直接调用 verify_world2_history 也必拒孤儿曝光
        state_copy = SessionState.from_dict(state.to_dict())
        state_copy.exposures._append(orphan)
        with self.assertRaisesRegex(WorldReplayError, "孤儿曝光"):
            verify_world2_history(state_copy)

    def test_f2_pseudonymous_blocks_jp_cn_aliases_and_self_observation_omits_actor_id(self):
        for bad_handle in ("東雲絵名", "东云绘名", "えなな"):
            with self.subTest(bad_handle=bad_handle):
                state = _old_world_state()
                bad_accounts = [
                    {
                        "account_id": "acct_ps_99",
                        "display_handle": bad_handle,
                        "identity_link": "pseudonymous",
                        "visibility": "public",
                        "unit_id": None,
                    }
                ]
                payload = _social_ext_payload(
                    state,
                    operation_id="op-bad-name",
                    accounts=bad_accounts,
                    grants={"ena": ["acct_ps_99"]},
                    follows={},
                    with_baseline=True,
                )
                with self.assertRaisesRegex(EventCommitError, "不得包含住民标识或姓名"):
                    commit_authority_event(
                        state,
                        _w2_event(
                            state.world_state,
                            EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED,
                            payload,
                            "w3:bad:name",
                        ),
                    )

        # R2-F2：注册表异常时提交匿名号必须 fail-closed；历史重放不因未来新增别名失败
        state_err = _old_world_state()
        bad_accounts = [
            {
                "account_id": "acct_ps_99",
                "display_handle": "東雲絵名",
                "identity_link": "pseudonymous",
                "visibility": "public",
                "unit_id": None,
            }
        ]
        err_payload = _social_ext_payload(
            state_err,
            operation_id="op-reg-down",
            accounts=bad_accounts,
            grants={"ena": ["acct_ps_99"]},
            follows={},
            with_baseline=True,
        )
        with patch("pns.runtime.reload.BOUNDARY.active", side_effect=RuntimeError("registry-down")):
            with self.assertRaisesRegex(EventCommitError, "无法加载活动内容注册表"):
                commit_authority_event(
                    state_err,
                    _w2_event(
                        state_err.world_state,
                        EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED,
                        err_payload,
                        "w3:reg:down",
                    ),
                )

        # R3-F2：注册表成功加载但缺少任一现有住民时，提交匿名号也必须 fail-closed
        active_reg = BOUNDARY.active()

        class _PartialRegistry:
            def has_character(self, cid):
                return False if cid == "ena" else active_reg.has_character(cid)

            def character_metadata(self, cid):
                return active_reg.character_metadata(cid)

        with patch("pns.runtime.reload.BOUNDARY.active", return_value=_PartialRegistry()):
            with self.assertRaisesRegex(EventCommitError, "缺少现有住民"):
                commit_authority_event(
                    state_err,
                    _w2_event(
                        state_err.world_state,
                        EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED,
                        err_payload,
                        "w3:reg:omit",
                    ),
                )

        # 正常存档在注册表不可用或新增别名时仍能确定性重放恢复
        good_state = self._new_world_with_social_baseline()
        good_archive = WorldArchive.capture("replay_iso", good_state, revision=1).to_dict()
        with patch("pns.runtime.reload.BOUNDARY.active", side_effect=RuntimeError("registry-changed")):
            restored = WorldArchive.from_dict(good_archive).restore_state()
            self.assertIn("acct_ps_01", restored.world_state.social_accounts)

        # 作者自己的 SELF_ACTION 观察绝不携带 actor_id
        state = self._new_world_with_social_baseline()
        _wake_and_idle(state, "ena", "act:ena")
        post_event = _commit_post(state, "ena", "acct_ps_01", "匿名自观察测试", seq=1)
        self_obs = [
            o for o in state.observations.observations() if o.source_event_id == post_event.event_id
        ]
        self.assertEqual(len(self_obs), 1)
        self.assertNotIn("actor_id", self_obs[0].perceived)

    def test_f3_commit_event_refuses_picshare_writes(self):
        state = self._new_world_with_social_baseline()
        world = state.world_state
        _wake_and_idle(state, "ena", "act:ena")
        post_event = Event(
            event_id="direct:post",
            type=EventType.PICSHARE_POSTED,
            occurred_at=world.clock,
            scope=EventScope.PUBLIC,
            actor_id="ena",
            payload={"post_id": "ps_00000001", "account_id": "acct_ps_01", "text": "绕过提交"},
        )
        with self.assertRaisesRegex(EventCommitError, "commit_session_event"):
            commit_event(world, state.events, post_event)

    def test_f4_strict_json_type_rejects_bool_and_float_coercion(self):
        state = self._new_world_with_social_baseline()
        _wake_and_idle(state, "ena", "act:ena")
        _wake_and_idle(state, "mizuki", "act:mizuki")
        _commit_post(state, "ena", "acct_ps_01", "类型测试", seq=1)
        browse_proj = _commit_picshare_browse(state, "mizuki")
        base_archive = WorldArchive.capture("types", state, revision=1).to_dict()

        for field_name, bad_val in (("post_seq", True), ("like_count", False), ("reply_count", 0.0)):
            with self.subTest(target="event", field=field_name, bad_val=bad_val):
                tampered = copy.deepcopy(base_archive)
                for e in tampered["state"]["events"]["events"]:
                    if e["event_id"] == browse_proj["event_id"]:
                        e["payload"]["seen_posts"][0][field_name] = bad_val
                with self.assertRaises(ArchiveError):
                    WorldArchive.from_dict(tampered).restore_state()

        # 单独篡改观察里的 post_seq 为 True（事件保持原样）也必拒
        tampered_obs = copy.deepcopy(base_archive)
        for o in tampered_obs["state"]["observations"]["observations"]:
            if o["source_event_id"] == browse_proj["event_id"]:
                o["perceived"]["seen_posts"][0]["post_seq"] = True
        with self.assertRaisesRegex(ArchiveError, "存档观察与重算结果不一致"):
            WorldArchive.from_dict(tampered_obs).restore_state()

        # R2-F4：篡改曝光记录的 exposed（false / 0 / 1）也必拒
        for bad_exposed in (False, 0, 1):
            with self.subTest(bad_exposed=bad_exposed):
                tampered_exp = copy.deepcopy(base_archive)
                for d in tampered_exp["state"]["exposures"]["decisions"]:
                    if d["reason"] == ExposureReason.SELF_ACTION.value:
                        d["exposed"] = bad_exposed
                        break
                with self.assertRaises(ArchiveError):
                    WorldArchive.from_dict(tampered_exp).restore_state()

    def test_f5_orphan_picshare_observations_rejected_at_write_and_forged_type_at_restore(self):
        state = _old_world_state()
        for ptype in ("picshare.browsed", "picshare.forged"):
            with self.subTest(ptype=ptype):
                orphan_obs = Observation(
                    source_event_id="evt_missing_obs",
                    observer_id="mizuki",
                    reason=ExposureReason.SELF_ACTION,
                    observed_at=state.world_state.clock,
                    perceived={"type": ptype},
                )
                bad_archive = WorldArchive.capture("obs_chk", state, revision=1).to_dict()
                bad_archive["state"]["observations"]["observations"].append(orphan_obs.to_dict())
                with self.assertRaisesRegex(ArchiveError, "孤儿 Picshare 观察"):
                    WorldArchive.from_state_payload("obs_chk", bad_archive["state"], revision=2)
                with self.assertRaisesRegex(ArchiveError, "孤儿 Picshare 观察"):
                    WorldArchive.from_dict(bad_archive).restore_state()

    def test_no_picshare_skips_forward_grouping(self):
        state = self._new_world_with_social_baseline()
        # 反向孤儿检查各读一次。恢复全量正向分组会再遍历两段日志。
        with (
            patch.object(state.exposures, "decisions", wraps=state.exposures.decisions) as decisions,
            patch.object(state.observations, "observations",
                         wraps=state.observations.observations) as observations,
        ):
            verify_world2_history(state)
        decisions.assert_called_once_with()
        observations.assert_called_once_with()

    def test_forged_picshare_type_without_picshare_events_still_checked(self):
        state = self._new_world_with_social_baseline()
        for source, error in (("missing", "孤儿 Picshare"), ("w3:social:1", "类型.*不一致")):
            with self.subTest(source=source):
                raw = WorldArchive.capture("forged", state, revision=1).to_dict()
                raw["state"]["observations"]["observations"].append(Observation(
                    source_event_id=source, observer_id="mizuki",
                    reason=ExposureReason.SELF_ACTION, observed_at=state.world_state.clock,
                    perceived={"type": "picshare.unknown"},
                ).to_dict())
                with self.assertRaisesRegex(WorldReplayError, error):
                    verify_world2_history(SessionState.from_dict(raw["state"]))
                with self.assertRaisesRegex(ArchiveError, error):
                    WorldArchive.from_dict(raw).restore_state()

    def test_extra_ordinary_observation_of_a_real_picshare_post_fails_replay(self):
        state = self._new_world_with_social_baseline()
        _wake_and_idle(state, "ena", "act:ena")
        post = _commit_post(state, "ena", "acct_ps_01", "仅作者可见", seq=1)
        raw = WorldArchive.capture("extra", state, revision=1).to_dict()
        # 保留合法的作者观察，再插一条普通声明。按声明类型过滤会漏掉它。
        raw["state"]["observations"]["observations"].append(Observation(
            source_event_id=post.event_id, observer_id="mizuki",
            reason=ExposureReason.PUBLIC_VISIBLE, observed_at=post.occurred_at,
            perceived={"type": EventType.MESSAGE_SENT.value},
        ).to_dict())
        with self.assertRaisesRegex(ArchiveError, "存档观察与重算结果不一致"):
            WorldArchive.from_dict(raw).restore_state()

    def test_f6_is_legal_enforces_target_kind_and_seq_upper_bound(self):
        state = self._new_world_with_social_baseline()
        world = state.world_state
        _wake_and_idle(state, "ena", "act:ena")
        _wake_and_idle(state, "mizuki", "act:mizuki")
        _commit_post(state, "ena", "acct_ps_01", "合法性测试", seq=1)
        _commit_picshare_browse(state, "mizuki")

        # 单目标动作不得接受回复对目标
        pair = encode_reply_target("ps_00000001", "acct_mizuki_main")
        self.assertFalse(is_legal(world, "mizuki", ActionId.PICSHARE_POST, pair))
        self.assertFalse(is_legal(world, "mizuki", ActionId.PICSHARE_LIKE, pair))
        self.assertTrue(is_legal(world, "mizuki", ActionId.PICSHARE_REPLY, pair))

        # 序号达到上限 99_999_999 时，legal_actions 不得再列出任何 Picshare 动作
        world.picshare.next_seq = MAX_PICSHARE_POST_SEQ
        actions, _ = legal_actions(world, "mizuki")
        picshare_actions = {
            ActionId.PICSHARE_POST,
            ActionId.PICSHARE_REPLY,
            ActionId.PICSHARE_LIKE,
        }
        self.assertFalse(any(a.action_id in picshare_actions for a in actions))


if __name__ == "__main__":
    unittest.main()
