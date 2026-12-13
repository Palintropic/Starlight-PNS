import dataclasses
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

from pns.integrations.sekai_times import (
    ATOMIC_IDEMPOTENCY_VERIFIED_ENV,
    CHARACTERS,
    PSEUDONYMOUS_CATEGORY,
    UNIT_CATEGORIES,
    DeliveryError,
    DeliveryUncertain,
    PendingPost,
    PendingPostOutbox,
    SubmissionError,
    WordPressPendingPosts,
    picshare_slug,
)
from pns.models.action import ActionId, ActionProposal, encode_reply_target
from pns.models.activation import ActivationDue, ActivationKind, ScheduledActivation
from pns.models.agency import AgencyOutcome
from pns.models.authored import AuthoredTextError, GenerationAudit
from pns.models.event import Event, EventScope, EventType
from pns.models.picshare import SocialAccount
from pns.models.session import SessionState
from pns.models.time_events import TimeEventPolicy
from pns.models.world_state import ActivityKind, CharacterActivity, WorldState
from pns.runtime.agency.engine import AgencyEngine
from pns.runtime.agency.policy import PolicyDecision
from pns.runtime.autonomy.audit import AuditRequest, ScriptedAuditor
from pns.runtime.autonomy.generation import AuthoredLinePolicy, ScriptedLineGenerator
from pns.runtime.event_commit import (
    _commit_picshare_browse,
    commit_authority_event,
)
from pns.runtime.memory.recall import MemoryRecall
from pns.runtime.persistence.archive import EventSegment
from pns.runtime.persistence.lifecycle import (
    DurableSnapshotHandle,
    RuntimeAdapters,
    WorldLifecycleService,
    compute_event_prefix_digest,
)
from pns.runtime.persistence.store import FileWorldStore, SaveResult
from test_world2_ledger import _advance, _old_world_state
from test_world3_picshare_s1 import _social_ext_payload


class _Response(io.BytesIO):
    def __init__(self, value, status=200):
        super().__init__(json.dumps(value, ensure_ascii=False).encode("utf-8"))
        self.status = status


class _S3FakeWordPress:
    def __init__(self, *, atomic_idempotency: bool = False):
        self.posts = []
        self.calls = []
        self.atomic_idempotency = atomic_idempotency
        self.categories = {
            "mzk": (10, "暁山瑞希"),
            "ena": (11, "東雲絵名"),
            "kanade": (12, "宵崎奏"),
            "mmj": (20, "MORE MORE JUMP!"),
            "picshare-anon": (30, "Picshare 匿名"),
        }
        self.tamper_create = None
        self.tamper_reconcile = None
        self.lost_response = False
        self.reject = None
        self.on_post = None
        self.on_reconcile = None
        self.on_get_status = None

    def __call__(self, request, timeout):
        self.calls.append(request)
        parsed = urlparse(request.full_url)
        query = parse_qs(parsed.query)

        if parsed.path == "/wp-json/":
            body = {
                "routes": {
                    "/wp/v2/posts": {
                        "endpoints": [
                            {"methods": ["GET"], "args": {}},
                            {
                                "methods": ["POST"],
                                "args": {
                                    "meta": {
                                        "properties": {
                                            "pns_submission_id": {"type": "string"},
                                            "pns_account_handle": {"type": "string"},
                                            "pns_in_reply_to": {"type": "string"},
                                        }
                                    }
                                },
                            },
                        ]
                    }
                }
            }
            if self.atomic_idempotency:
                body["pns_atomic_idempotency"] = True
            return _Response(body)

        if parsed.path.endswith("/categories"):
            slug = query.get("slug", [""])[0]
            if slug in self.categories:
                cid, name = self.categories[slug]
                return _Response([{"id": cid, "slug": slug, "name": name}])
            return _Response([])

        if request.get_method() == "GET" and parsed.path.startswith("/wp-json/wp/v2/posts/"):
            pid = int(parsed.path.rsplit("/", 1)[-1])
            if self.on_get_status is not None:
                self.on_get_status(pid)
            for p in self.posts:
                if p["id"] == pid:
                    return _Response(p)
            raise HTTPError(request.full_url, 404, "not found", {}, None)

        if request.get_method() == "GET":
            if self.on_reconcile is not None:
                self.on_reconcile()
            status = query["status"][0]
            matched = [p for p in self.posts if p["status"] == status]
            offset = int(query.get("offset", [0])[0])
            per_page = int(query.get("per_page", [100])[0])
            page = matched[offset : offset + per_page]
            if self.tamper_reconcile is not None:
                page = [self.tamper_reconcile(dict(p)) for p in page]
            return _Response(page)

        if self.reject:
            raise HTTPError(request.full_url, self.reject, "rejected", {}, None)

        payload = json.loads(request.data)
        if self.on_post is not None:
            self.on_post()
        created = {
            **payload,
            "id": len(self.posts) + 1,
            "title": {"raw": payload["title"]},
            "content": {"raw": payload["content"]},
        }
        self.posts.append(created)
        if self.lost_response:
            self.lost_response = False
            raise URLError("connection reset")
        resp = dict(created)
        if self.tamper_create is not None:
            resp = self.tamper_create(resp)
        return _Response(resp, 201)


def _legacy_blog_post(**overrides) -> PendingPost:
    data = dict(
        world_id="yoake-mae",
        source_id="blog-prop-1",
        session_id="sess-1",
        character_id="mizuki",
        title="今日のこと",
        content="今日は色々あった。",
        drift_score=1.5,
        router_confidence=0.92,
    )
    data.update(overrides)
    return PendingPost(**data)


def _legacy_blog_audit(post: PendingPost, **overrides) -> GenerationAudit:
    data = dict(
        proposal_id=post.source_id,
        character_id=post.character_id,
        payload={"text": post.content, "title": post.title},
        drift_score=post.drift_score,
        threshold=5.0,
        audited_at=datetime(2026, 12, 2, 12, 0),
        confidence=post.router_confidence,
    )
    data.update(overrides)
    return GenerationAudit(**data)


class _QueuedProposalPolicy:
    """Minimal real AgencyPolicy for S3 tests: emits queued ActionProposals."""

    name = "s3-test-policy"

    def __init__(self):
        self.queue = []

    def decide(self, context):
        if self.queue:
            return PolicyDecision(proposals=(self.queue.pop(0),))
        return PolicyDecision.abstain()


def _build_real_picshare_world(store_dir: Path, *, world_id: str = "yoake-mae"):
    """Create a real PersistentWorld with mizuki + ena and social accounts extended."""
    store = FileWorldStore(store_dir)
    service = WorldLifecycleService(store)
    state = _old_world_state()
    t0 = state.world_state.clock
    for cid in ("mizuki", "ena"):
        state.world_state.character_activities[cid] = CharacterActivity(
            kind=ActivityKind.IDLE, since=t0
        )
    policy = _QueuedProposalPolicy()
    adapters = RuntimeAdapters(
        auditor=ScriptedAuditor(default_score=1.0),
        policy_factory=lambda _s: policy,
    )
    world = service.create(world_id, state, adapters=adapters, start=False)
    world._test_policy = policy
    accounts = [
        {
            "account_id": "acct_mizuki_main",
            "display_handle": "Amia",
            "identity_link": "public_self",
            "visibility": "public",
            "unit_id": None,
        },
        {
            "account_id": "acct_ena_selfie",
            "display_handle": "enanan_daily",
            "identity_link": "public_self",
            "visibility": "public",
            "unit_id": None,
        },
        {
            "account_id": "acct_ps_01",
            "display_handle": "haiiro_note",
            "identity_link": "pseudonymous",
            "visibility": "public",
            "unit_id": None,
        },
    ]
    ext_payload = _social_ext_payload(
        state,
        operation_id="op-social-1",
        accounts=accounts,
        grants={"mizuki": ["acct_mizuki_main"], "ena": ["acct_ena_selfie", "acct_ps_01"]},
        follows={"ena": ["acct_mizuki_main"], "mizuki": []},
        with_baseline=True,
    )
    ext_event = Event(
        event_id="world2:op-social-1",
        type=EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED,
        occurred_at=t0,
        actor_id=None,
        scope=EventScope.PUBLIC,
        payload=ext_payload,
    )
    commit_authority_event(state, ext_event)
    world.checkpoint("social-accounts-extended")
    return store, service, world


def _commit_picshare_action(
    world,
    *,
    seq: int,
    character_id: str,
    action_id: ActionId,
    target_id: str,
    text: str,
    title: str = None,
    minutes: int = 5,
):
    """Commit a real Agency Picshare post/reply through AgencyEngine.propose + commit."""
    state = world.state
    at = state.world_state.clock + timedelta(minutes=minutes)
    state.scheduler.schedule(
        ScheduledActivation(
            activation_id=f"act-{character_id}-{seq}",
            kind=ActivationKind.CHARACTER_ACTIVATION,
            due_at=at,
            character_id=character_id,
        )
    )
    state.scheduler.advance_to(at)
    due = state.scheduler.pending_due()[-1]
    payload = {"text": text}
    if title is not None:
        payload["title"] = title
    proposal = ActionProposal(
        proposal_id=f"prop-{character_id}-{seq}",
        character_id=character_id,
        action_id=action_id,
        target_id=target_id,
        payload=payload,
    )
    world._test_policy.queue.append(proposal)
    engine: AgencyEngine = state.agency_engine
    plan = engine.propose(due)
    if not plan.would_act:
        raise AssertionError(f"Expected would_act plan, got {plan.to_dict()}")
    auditor = ScriptedAuditor(default_score=1.0)
    audit = auditor.audit(
        AuditRequest(
            character_id=character_id,
            proposal_id=proposal.proposal_id,
            payload=payload,
            action_id=action_id,
            target_id=target_id,
            now=at,
        )
    )
    rec = engine.commit(plan.with_audit(audit))
    if rec.outcome is not AgencyOutcome.ACTED:
        raise AssertionError(f"Expected ACTED, got {rec.outcome} {rec.detail}")
    return rec


class World3PicshareS3Tests(unittest.TestCase):
    # ── F1 + Acceptance ①/②/⑤: Real PersistentWorld end-to-end scan & dispatch ──
    def test_real_persistent_world_end_to_end_post_anon_reply_and_wp_dispatch(self):
        server = _S3FakeWordPress()
        client = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server
        )
        with tempfile.TemporaryDirectory() as d:
            _, _, world = _build_real_picshare_world(Path(d) / "worlds")
            try:
                _commit_picshare_action(
                    world,
                    seq=1,
                    character_id="mizuki",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_mizuki_main",
                    text="今日の新作リボン、やっと仕上がった！",
                    title="新作リボン",
                    minutes=5,
                )
                # Ena browses mizuki's post, replies via acct_ena_selfie, and posts anonymously via acct_ps_01.
                _advance(world.state, 5, "tick:ena:browse")
                _commit_picshare_browse(world.state, "ena")
                _commit_picshare_action(
                    world,
                    seq=2,
                    character_id="ena",
                    action_id=ActionId.PICSHARE_REPLY,
                    target_id=encode_reply_target("ps_00000001", "acct_ena_selfie"),
                    text="色合いめっちゃいいね",
                    minutes=2,
                )
                _commit_picshare_action(
                    world,
                    seq=3,
                    character_id="ena",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_ps_01",
                    text="ラフ描き直し中",
                    title="ラフ",
                    minutes=200,
                )
                world.checkpoint("after-picshare-post-and-reply")
                handle = world.durable_snapshot_handle()
                self.assertIsNotNone(handle)

                outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
                slugs = outbox.enqueue_from_durable_world(world)
                self.assertEqual(len(slugs), 3)
                parent_slug, reply_slug, anon_slug = slugs

                events = world.state.events.events()
                # Dispatch parent first -> WP #1 (mzk category 10).
                wp1 = outbox.dispatch(parent_slug, client, handle=handle, events=events)
                self.assertEqual(wp1, 1)
                self.assertEqual(server.posts[0]["categories"], [10])
                self.assertEqual(server.posts[0]["meta"]["character_jp"], "暁山瑞希")
                self.assertEqual(server.posts[0]["meta"]["pns_account_handle"], "Amia")

                # Dispatch reply -> WP #2 (ena category 11, pns_in_reply_to == parent_slug).
                wp2 = outbox.dispatch(reply_slug, client, handle=handle, events=events)
                self.assertEqual(wp2, 2)
                self.assertEqual(server.posts[1]["categories"], [11])
                self.assertEqual(server.posts[1]["meta"]["character_jp"], "東雲絵名")
                self.assertEqual(server.posts[1]["meta"]["pns_account_handle"], "enanan_daily")
                self.assertEqual(server.posts[1]["meta"]["pns_in_reply_to"], parent_slug)

                # Dispatch pseudonymous post -> WP #3 (picshare-anon category 30, zero real name!).
                wp3 = outbox.dispatch(anon_slug, client, handle=handle, events=events)
                self.assertEqual(wp3, 3)
                self.assertEqual(server.posts[2]["categories"], [30])
                self.assertEqual(server.posts[2]["meta"]["character_jp"], "haiiro_note")
                self.assertEqual(server.posts[2]["meta"]["pns_account_handle"], "haiiro_note")
                dumped = json.dumps(server.posts[2], ensure_ascii=False)
                self.assertNotIn("東雲", dumped)
                self.assertNotIn("絵名", dumped)
                outbox.close()
            finally:
                world.close()

    # ── F2: Public enqueue() cannot bypass durable source or spoof pseudonymous accounts ──
    def test_public_enqueue_rejects_picshare_and_spoofed_envelopes(self):
        # Missing action_id/target_id with interaction_type='picshare_post' rejected at construction.
        with self.assertRaises(SubmissionError):
            PendingPost(
                world_id="yoake-mae",
                source_id="prop-1",
                session_id="sess-1",
                character_id="ena",
                title="空",
                content="今日の空",
                drift_score=1.0,
                router_confidence=0.9,
                interaction_type="picshare_post",
            )
        # Forged reply with unrelated in_reply_to rejected at construction (F6).
        with self.assertRaises(SubmissionError):
            PendingPost(
                world_id="yoake-mae",
                source_id="prop-2",
                session_id="sess-1",
                character_id="mizuki",
                title="返信",
                content="わかる",
                drift_score=1.0,
                router_confidence=0.9,
                post_id="ps_00000002",
                source_event_id="evt-2",
                action_id="picshare.reply",
                target_id=encode_reply_target("ps_00000001", "acct_mizuki_main"),
                account_id="acct_mizuki_main",
                account_handle="Amia",
                in_reply_to="unrelated",
                interaction_type="picshare_reply",
            )
        # Even a well-formed Picshare PendingPost CANNOT bypass durable snapshot via public enqueue().
        p_spoof = PendingPost(
            world_id="yoake-mae",
            source_id="prop-spoof",
            session_id="sess-1",
            character_id="ena",
            title="空",
            content="今日の空",
            drift_score=1.0,
            router_confidence=0.9,
            post_id="ps_00000001",
            source_event_id="missing-event",
            action_id="picshare.post",
            target_id="acct_ps_01",
            account_id="acct_ps_01",
            account_handle="haiiro_note",
            identity_link="public_self",
            interaction_type="picshare_post",
        )
        audit = GenerationAudit(
            proposal_id="prop-spoof",
            character_id="ena",
            payload={"text": "今日の空", "title": "空"},
            drift_score=1.0,
            threshold=5.0,
            audited_at=datetime(2026, 12, 2, 12, 0),
            confidence=0.9,
            action_id="picshare.post",
            target_id="acct_ps_01",
        )
        with tempfile.TemporaryDirectory() as d:
            outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
            with self.assertRaises(SubmissionError):
                outbox.enqueue(p_spoof, audit)
            outbox.close()

    # ── Acceptance ①: Audit cross-account / cross-parent binding ──
    def test_audit_rejects_cross_account_cross_parent_and_missing_binding(self):
        proposal_selfie = ActionProposal(
            proposal_id="prop-cross-1",
            character_id="ena",
            action_id=ActionId.PICSHARE_POST,
            target_id="acct_ena_selfie",
            payload={"text": "今日の空きれい"},
        )
        proposal_anon = ActionProposal(
            proposal_id="prop-cross-1",
            character_id="ena",
            action_id=ActionId.PICSHARE_POST,
            target_id="acct_ps_01",
            payload={"text": "今日の空きれい"},
        )
        audit_selfie = GenerationAudit(
            proposal_id="prop-cross-1",
            character_id="ena",
            payload={"text": "今日の空きれい"},
            drift_score=1.0,
            threshold=5.0,
            audited_at=datetime(2026, 12, 2, 12, 0),
            action_id="picshare.post",
            target_id="acct_ena_selfie",
        )
        audit_selfie.require_binding(proposal_selfie)
        with self.assertRaises(AuthoredTextError):
            audit_selfie.require_binding(proposal_anon)

        legacy_audit = GenerationAudit(
            proposal_id="prop-cross-1",
            character_id="ena",
            payload={"text": "今日の空きれい"},
            drift_score=1.0,
            threshold=5.0,
            audited_at=datetime(2026, 12, 2, 12, 0),
        )
        with self.assertRaises(AuthoredTextError):
            legacy_audit.require_binding(proposal_selfie)

        reply_p1 = ActionProposal(
            proposal_id="prop-reply-1",
            character_id="mizuki",
            action_id=ActionId.PICSHARE_REPLY,
            target_id=encode_reply_target("ps_00000001", "acct_mizuki_main"),
            payload={"text": "わかる〜！"},
        )
        reply_p2 = ActionProposal(
            proposal_id="prop-reply-1",
            character_id="mizuki",
            action_id=ActionId.PICSHARE_REPLY,
            target_id=encode_reply_target("ps_00000002", "acct_mizuki_main"),
            payload={"text": "わかる〜！"},
        )
        auditor = ScriptedAuditor(default_score=1.0)
        reply_audit = auditor.audit(
            AuditRequest(
                character_id="mizuki",
                proposal_id="prop-reply-1",
                payload={"text": "わかる〜！"},
                action_id=ActionId.PICSHARE_REPLY,
                target_id=reply_p1.target_id,
                now=datetime(2026, 12, 2, 12, 5),
            )
        )
        reply_audit.require_binding(reply_p1)
        with self.assertRaises(AuthoredTextError):
            reply_audit.require_binding(reply_p2)

    # ── F4 + Acceptance ②: directory_synced=False & unverified history segments ──
    def test_unsynced_history_segment_persists_across_subsequent_checkpoints(self):
        with tempfile.TemporaryDirectory() as d:
            store, _, world = _build_real_picshare_world(Path(d) / "worlds")
            try:
                # Commit one Picshare post so we have events to seal.
                _commit_picshare_action(
                    world,
                    seq=1,
                    character_id="mizuki",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_mizuki_main",
                    text="テスト投稿",
                    minutes=5,
                )
                # Force segment sealing with segment_size=1 and _sync_history -> False.
                with patch("pns.runtime.persistence.archive.SEGMENT_MAX_EVENTS", 1), patch.object(
                    store, "_sync_history", return_value=False
                ):
                    world.checkpoint("seal-unsynced")
                    self.assertGreater(len(world._segments), 0)
                    self.assertIsNone(world.durable_snapshot_handle())

                    # Second checkpoint with NO new events: _sync_history still False -> MUST remain None!
                    world.checkpoint("no-new-events-still-unsynced")
                    self.assertIsNone(world.durable_snapshot_handle())

                    outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
                    with self.assertRaises(DeliveryError):
                        outbox.enqueue_from_durable_world(world)
                    outbox.close()

                # Third checkpoint when _sync_history succeeds -> durable handle now issued!
                with patch.object(store, "_sync_history", return_value=True):
                    world.checkpoint("history-sync-recovered")
                    self.assertIsNotNone(world.durable_snapshot_handle())
            finally:
                world.close()

    # ── F3 + Acceptance ③: Atomic restore/prefix gate & rollback fork isolation ──
    def test_rollback_divergence_restore_gate_and_epoch_isolated_fork(self):
        server = _S3FakeWordPress()
        client = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server
        )
        with tempfile.TemporaryDirectory() as d:
            # Build world A (r11) with 2 posts, and a forked world B (r10 -> fork).
            _, _, world_r11 = _build_real_picshare_world(Path(d) / "w11")
            _, _, world_r10 = _build_real_picshare_world(Path(d) / "w10")
            try:
                _commit_picshare_action(
                    world_r11,
                    seq=1,
                    character_id="mizuki",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_mizuki_main",
                    text="r11-first",
                    minutes=5,
                )
                _commit_picshare_action(
                    world_r11,
                    seq=2,
                    character_id="mizuki",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_mizuki_main",
                    text="r11-second",
                    minutes=200,
                )
                world_r11.checkpoint("r11")
                h_r11 = world_r11.durable_snapshot_handle()
                ev_r11 = world_r11.state.events.events()

                h_r10 = world_r10.durable_snapshot_handle()
                ev_r10 = world_r10.state.events.events()

                outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
                p1_slug, p2_slug = outbox.enqueue_from_durable_world(world_r11)

                # Dispatch p1 in epoch 0 -> WP #1.
                self.assertEqual(
                    outbox.dispatch(p1_slug, client, handle=h_r11, events=ev_r11), 1
                )

                # Empty events=[] with non-empty handle MUST be rejected (F3).
                with self.assertRaises(DeliveryError):
                    outbox.dispatch(p2_slug, client, handle=h_r11, events=[])

                # begin_restore blocks dispatch; end_restore requires handle+events and catches rollback.
                outbox.begin_restore("yoake-mae")
                with self.assertRaises(DeliveryError):
                    outbox.dispatch(p2_slug, client, handle=h_r11, events=ev_r11)
                with self.assertRaises(DeliveryError):
                    outbox.end_restore("yoake-mae", handle=h_r10, events=ev_r10)

                meta = outbox.get_world_meta("yoake-mae")
                self.assertEqual(meta["active_timeline_epoch"], 1)
                self.assertEqual(meta["outbox_paused"], "history_diverged")
                self.assertFalse(meta["restoring"])

                # Old epoch sent row preserved; old unsent row superseded.
                r1 = outbox.db.execute(
                    "SELECT state, wp_post_id, epoch_status FROM pending_posts WHERE slug=?",
                    (p1_slug,),
                ).fetchone()
                self.assertEqual(r1, ("sent", 1, "superseded_by_rollback"))
                r2 = outbox.db.execute(
                    "SELECT state, epoch_status FROM pending_posts WHERE slug=?",
                    (p2_slug,),
                ).fetchone()
                self.assertEqual(r2, ("superseded_by_rollback", "superseded_by_rollback"))

                # Commit a forked post on world_r10 with the SAME post_id ps_00000001.
                _commit_picshare_action(
                    world_r10,
                    seq=1,
                    character_id="mizuki",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_mizuki_main",
                    text="r11-forked-text",
                    minutes=5,
                )
                world_r10.checkpoint("fork-r12")
                h_fork = world_r10.durable_snapshot_handle()
                ev_fork = world_r10.state.events.events()

                # Maintainer resumes divergence -> epoch 1 post gets distinct slug and WP #2.
                outbox.resume_after_divergence(
                    "yoake-mae",
                    resolution="Reviewed rollback; old WP #1 left for manual trash",
                    handle=h_fork,
                    events=ev_fork,
                )
                fork_slugs = outbox.enqueue_from_durable_world(world_r10)
                self.assertEqual(len(fork_slugs), 1)
                self.assertNotEqual(fork_slugs[0], p1_slug)
                self.assertEqual(
                    outbox.dispatch(fork_slugs[0], client, handle=h_fork, events=ev_fork),
                    2,
                )
                self.assertEqual(len(server.posts), 2)
                outbox.close()
            finally:
                world_r11.close()
                world_r10.close()

    # ── F3 + F5 + Acceptance ④: Expired lease CAS, F10 dual gate, release_for_retry during restore/rollback ──
    def test_expired_lease_cas_and_f10_dual_gate_and_release_during_restore(self):
        server = _S3FakeWordPress(atomic_idempotency=True)
        client = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server
        )
        p = _legacy_blog_post()
        a = _legacy_blog_audit(p)

        with tempfile.TemporaryDirectory() as d:
            outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
            outbox.enqueue(p, a)

            # Clock starts at 100, TTL=2, advances to 103 during POST -> CAS rejects expired lease!
            now_box = [100.0]

            def advance_clock_on_post():
                now_box[0] = 103.0

            server.on_post = advance_clock_on_post
            with self.assertRaises(DeliveryError):
                outbox.dispatch(p.slug, client, clock=lambda: now_box[0], lease_ttl=2.0)

            state = outbox.db.execute(
                "SELECT state FROM pending_posts WHERE slug=?", (p.slug,)
            ).fetchone()[0]
            self.assertEqual(state, "in_flight")
            self.assertTrue(
                any(e["event"] == "late_receipt_ignored" for e in outbox.delivery_audit_entries(p.slug))
            )
            outbox.close()

        # F10 dual gate + restore blocking release_for_retry + epoch cut during reconcile (F5).
        server2 = _S3FakeWordPress(atomic_idempotency=True)
        server2.reject = 503
        client2 = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server2
        )
        with tempfile.TemporaryDirectory() as d:
            _, _, world = _build_real_picshare_world(Path(d) / "w")
            try:
                _commit_picshare_action(
                    world,
                    seq=1,
                    character_id="mizuki",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_mizuki_main",
                    text="uncertain-test",
                    minutes=5,
                )
                world.checkpoint("p1")
                h = world.durable_snapshot_handle()
                evs = world.state.events.events()
                outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
                slug = outbox.enqueue_from_durable_world(world)[0]

                with self.assertRaises(DeliveryUncertain):
                    outbox.dispatch(slug, client2, handle=h, events=evs)

                server2.reject = None
                # Env var unset -> F10 blocks release even with remote atomic_idempotency=True.
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop(ATOMIC_IDEMPOTENCY_VERIFIED_ENV, None)
                    with self.assertRaises(DeliveryUncertain):
                        outbox.release_for_retry(
                            slug, client2, resolution="absent", handle=h, events=evs
                        )

                # Missing handle on gated Picshare row MUST be rejected (F3).
                with patch.dict(os.environ, {ATOMIC_IDEMPOTENCY_VERIFIED_ENV: "true"}):
                    with self.assertRaises(DeliveryError):
                        outbox.release_for_retry(slug, client2, resolution="missing handle")

                # During restoring=True -> release_for_retry MUST fail even with F10 both true (F3).
                outbox.begin_restore("yoake-mae")
                with patch.dict(os.environ, {ATOMIC_IDEMPOTENCY_VERIFIED_ENV: "true"}):
                    with self.assertRaises(DeliveryError):
                        outbox.release_for_retry(
                            slug, client2, resolution="absent", handle=h, events=evs
                        )
                outbox.end_restore("yoake-mae", handle=h, events=evs)

                # Epoch cut mid-reconcile in release_for_retry MUST NOT return stale WP ID (F5).
                server2.posts.append(
                    {
                        **PendingPost(**json.loads(outbox.db.execute("SELECT envelope FROM pending_posts WHERE slug=?", (slug,)).fetchone()[0])["post"]).payload(10),
                        "id": 84,
                        "title": {"raw": "uncertain-test"},
                        "content": {"raw": "uncertain-test"},
                    }
                )

                def cut_epoch():
                    with outbox._write_tx():
                        outbox._trigger_divergence_locked("yoake-mae", "mid-reconcile cut")

                server2.on_reconcile = cut_epoch
                with self.assertRaises(DeliveryError):
                    outbox.release_for_retry(
                        slug, client2, resolution="reconcile check", handle=h, events=evs
                    )
                self.assertTrue(
                    any(e["event"] == "late_reconcile_ignored" for e in outbox.delivery_audit_entries(slug))
                )
                outbox.close()
            finally:
                world.close()

    # ── R2 Regressions: F2 (blog+picshare audit & swapped social_accounts), F3 (old r11 replay), F5 (ABA), F6 (late parent veto), F7 (non-string meta) ──
    def test_r2_residuals_all_closed(self):
        # F2a: Real Picshare audit CANNOT be paired with legacy blog_post enqueue().
        blog = _legacy_blog_post(
            source_id="prop-anon-1",
            character_id="ena",
            title="ラフ",
            content="ラフ描き直し中",
        )
        picshare_audit = GenerationAudit(
            proposal_id="prop-anon-1",
            character_id="ena",
            payload={"text": "ラフ描き直し中", "title": "ラフ"},
            drift_score=1.5,
            threshold=5.0,
            audited_at=datetime(2026, 12, 2, 12, 0),
            confidence=0.92,
            action_id="picshare.post",
            target_id="acct_ps_01",
        )
        with tempfile.TemporaryDirectory() as d:
            outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
            with self.assertRaises(SubmissionError):
                outbox.enqueue(blog, picshare_audit)
            outbox.close()

        # F7: Non-string numeric meta (e.g. 123) rejected even when local expects "123".
        server_f7 = _S3FakeWordPress()
        client_f7 = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server_f7
        )
        p_f7 = _legacy_blog_post()
        server_f7.tamper_create = lambda item: {
            **item,
            "meta": {**item["meta"], "pns_in_reply_to": 123},
        }
        with self.assertRaises(DeliveryUncertain):
            client_f7.submit_once(p_f7)

        # F2b + F3 + F5 (ABA) + F6 (late parent trash after epoch cut) on real PersistentWorld.
        server = _S3FakeWordPress(atomic_idempotency=True)
        client = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server
        )
        with tempfile.TemporaryDirectory() as d:
            _, _, world = _build_real_picshare_world(Path(d) / "w1")
            _, _, world_short = _build_real_picshare_world(Path(d) / "w0")
            try:
                _commit_picshare_action(
                    world,
                    seq=1,
                    character_id="ena",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_ps_01",
                    text="匿名投稿テスト",
                    title="匿名",
                    minutes=5,
                )
                world.checkpoint("anon-post")
                h1 = world.durable_snapshot_handle()
                ev1 = world.state.events.events()

                # F2b: Tampering in-memory social_accounts to public_self MUST NOT leak real name!
                world.state.world_state.social_accounts["acct_ps_01"] = SocialAccount(
                    account_id="acct_ps_01",
                    display_handle="haiiro_note",
                    identity_link="public_self",
                    visibility="public",
                )
                outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
                slug = outbox.enqueue_from_durable_snapshot(world.state, h1)[0]
                wp_id = outbox.dispatch(slug, client, handle=h1, events=ev1)
                self.assertEqual(wp_id, 1)
                self.assertEqual(server.posts[0]["categories"], [30])
                self.assertEqual(server.posts[0]["meta"]["character_jp"], "haiiro_note")

                # F3: After rollback to world_short and resume on epoch 1, re-submitting old rolled-back h1 MUST fail!
                h0 = world_short.durable_snapshot_handle()
                ev0 = world_short.state.events.events()
                with self.assertRaises(DeliveryError):
                    outbox.sync_durable_handle(h0, events=ev0)
                outbox.resume_after_divergence(
                    "yoake-mae", resolution="rollback verified", handle=h0, events=ev0
                )
                with self.assertRaises(DeliveryError):
                    outbox.enqueue_from_durable_snapshot(world.state, h1)

                # F5 (ABA): Connection B completes uncertain->queued->in_flight->uncertain while A is reconciling.
                outbox_b = PendingPostOutbox(Path(d) / "outbox.sqlite3")
                p_aba = _legacy_blog_post(world_id="aba-world", source_id="aba-1")
                outbox.enqueue(p_aba, _legacy_blog_audit(p_aba))
                server.reject = 503
                with self.assertRaises(DeliveryUncertain):
                    outbox.dispatch(p_aba.slug, client)
                server.reject = None

                aba_ran = [False]

                def run_b_aba_cycle():
                    if aba_ran[0]:
                        return
                    aba_ran[0] = True
                    with patch.dict(os.environ, {ATOMIC_IDEMPOTENCY_VERIFIED_ENV: "true"}):
                        outbox_b.release_for_retry(
                            p_aba.slug, client, resolution="B released first"
                        )
                    server.reject = 503
                    try:
                        outbox_b.dispatch(p_aba.slug, client)
                    except DeliveryUncertain:
                        pass
                    finally:
                        server.reject = None

                server.on_reconcile = run_b_aba_cycle
                with patch.dict(os.environ, {ATOMIC_IDEMPOTENCY_VERIFIED_ENV: "true"}):
                    with self.assertRaises(DeliveryError):
                        outbox.release_for_retry(
                            p_aba.slug, client, resolution="A stale release"
                        )
                row_aba = outbox.db.execute(
                    "SELECT state, resolution FROM pending_posts WHERE slug=?",
                    (p_aba.slug,),
                ).fetchone()
                self.assertEqual(row_aba[0], "uncertain")
                self.assertEqual(row_aba[1], "B released first")
                self.assertTrue(
                    any(e["event"] == "late_release_ignored" for e in outbox.delivery_audit_entries(p_aba.slug))
                )
                outbox_b.close()
                outbox.close()
            finally:
                world.close()
                world_short.close()

    # ── R3 Regressions: intermediate rolled-back prefix rejected, resume requires events, same-epoch advance doesn't false-diverge ──
    def test_r3_intermediate_rollback_prefix_and_same_epoch_release(self):
        server = _S3FakeWordPress(atomic_idempotency=True)
        client = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server
        )
        with tempfile.TemporaryDirectory() as d:
            _, _, world = _build_real_picshare_world(Path(d) / "w")
            _, _, world_base = _build_real_picshare_world(Path(d) / "w_base")
            try:
                # Checkpoint 1 (base), then 3 (post 1), then 5 (post 2).
                h_base = world_base.durable_snapshot_handle()
                ev_base = world_base.state.events.events()

                _commit_picshare_action(
                    world,
                    seq=1,
                    character_id="mizuki",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_mizuki_main",
                    text="mid-post-1",
                    minutes=5,
                )
                world.checkpoint("mid-3")
                h_mid = world.durable_snapshot_handle()
                ev_mid = list(world.state.events.events())

                _commit_picshare_action(
                    world,
                    seq=2,
                    character_id="mizuki",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_mizuki_main",
                    text="end-post-2",
                    minutes=200,
                )
                world.checkpoint("end-5")
                h_end = world.durable_snapshot_handle()
                ev_end = list(world.state.events.events())

                outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
                outbox.sync_durable_handle(h_end, events=ev_end)

                # Roll back from 5 to base (1).
                with self.assertRaises(DeliveryError):
                    outbox.sync_durable_handle(h_base, events=ev_base)

                # resume_after_divergence without events MUST fail (F3).
                with self.assertRaises(DeliveryError):
                    outbox.resume_after_divergence(
                        "yoake-mae", resolution="missing events", handle=h_end
                    )

                # Resume properly at h_base with ev_base.
                outbox.resume_after_divergence(
                    "yoake-mae",
                    resolution="resumed at base",
                    handle=h_base,
                    events=ev_base,
                )
                # Intermediate rolled-back snapshot h_mid MUST be rejected!
                with self.assertRaises(DeliveryError):
                    outbox.sync_durable_handle(h_mid, events=ev_mid)

                # Same-epoch advance during release_for_retry MUST NOT falsely trigger history_diverged (F5).
                _commit_picshare_action(
                    world_base,
                    seq=1,
                    character_id="mizuki",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_mizuki_main",
                    text="epoch1-post-1",
                    minutes=5,
                )
                world_base.checkpoint("e1-p1")
                h_e1_1 = world_base.durable_snapshot_handle()
                ev_e1_1 = list(world_base.state.events.events())
                slug_e1 = outbox.enqueue_from_durable_world(world_base)[0]

                server.reject = 503
                with self.assertRaises(DeliveryUncertain):
                    outbox.dispatch(slug_e1, client, handle=h_e1_1, events=ev_e1_1)
                server.reject = None

                # While A is reconciling in release_for_retry with h_e1_1, B appends a new event in same epoch 1!
                advanced = [False]

                def advance_same_epoch():
                    if advanced[0]:
                        return
                    advanced[0] = True
                    _commit_picshare_action(
                        world_base,
                        seq=2,
                        character_id="mizuki",
                        action_id=ActionId.PICSHARE_POST,
                        target_id="acct_mizuki_main",
                        text="epoch1-post-2",
                        minutes=200,
                    )
                    world_base.checkpoint("e1-p2")
                    outbox.sync_durable_handle(
                        world_base.durable_snapshot_handle(),
                        events=world_base.state.events.events(),
                    )

                server.on_reconcile = advance_same_epoch
                with patch.dict(os.environ, {ATOMIC_IDEMPOTENCY_VERIFIED_ENV: "true"}):
                    self.assertIsNone(
                        outbox.release_for_retry(
                            slug_e1,
                            client,
                            resolution="same-epoch advance ok",
                            handle=h_e1_1,
                            events=ev_e1_1,
                        )
                    )
                meta = outbox.get_world_meta("yoake-mae")
                self.assertEqual(meta["active_timeline_epoch"], 1)
                self.assertIsNone(meta["outbox_paused"])
                outbox.close()
            finally:
                world.close()
                world_base.close()

    # ── R4 Regressions: F3a upgraded DB backfill & F3b pure clock-tick anchor doesn't block fork ──
    def test_r4_upgrade_backfill_and_pure_clock_tick_anchor(self):
        with tempfile.TemporaryDirectory() as d:
            _, _, world = _build_real_picshare_world(Path(d) / "w")
            _, _, world_fork = _build_real_picshare_world(Path(d) / "w_fork")
            try:
                h_base = world_fork.durable_snapshot_handle()
                ev_base = list(world_fork.state.events.events())

                # Step 1: pure clock tick checkpoint at seq=2 (F3b).
                _advance(world.state, 5, "tick:pure-clock")
                world.checkpoint("tick-only-2")
                h_tick2 = world.durable_snapshot_handle()
                ev_tick2 = list(world.state.events.events())

                # Step 2: post A at seq=4.
                _commit_picshare_action(
                    world,
                    seq=1,
                    character_id="mizuki",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_mizuki_main",
                    text="old-branch-post",
                    minutes=5,
                )
                world.checkpoint("post-a-4")
                h_post_a = world.durable_snapshot_handle()
                ev_post_a = list(world.state.events.events())

                # Step 3: post B at seq=6.
                _commit_picshare_action(
                    world,
                    seq=2,
                    character_id="mizuki",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_mizuki_main",
                    text="old-branch-post-2",
                    minutes=200,
                )
                world.checkpoint("post-b-6")
                h_post_b = world.durable_snapshot_handle()
                ev_post_b = list(world.state.events.events())

                outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
                # Anchor pure clock-tick checkpoint first, then post_b.
                outbox.sync_durable_handle(h_tick2, events=ev_tick2)
                outbox.sync_durable_handle(h_post_b, events=ev_post_b)

                # Simulate upgraded DB (F3a + F3b): inject a stale pure-tick row at seq=2
                # in epoch 0 (as cf01df9 would have written) while prefixes_tracked=0,
                # then re-sync same anchor h_post_b.
                with outbox._write_tx():
                    outbox.db.execute("DELETE FROM epoch_prefixes")
                    outbox.db.execute(
                        "UPDATE outbox_meta SET prefixes_tracked=0 WHERE world_id=?",
                        ("yoake-mae",),
                    )
                    outbox.db.execute(
                        "INSERT INTO epoch_prefixes(world_id, timeline_epoch, prefix_seq, prefix_digest) "
                        "VALUES(?, 0, ?, ?)",
                        ("yoake-mae", h_tick2.event_count, h_tick2.prefix_digest),
                    )
                outbox.sync_durable_handle(h_post_b, events=ev_post_b)

                # Rollback to base (1) and resume.
                with self.assertRaises(DeliveryError):
                    outbox.sync_durable_handle(h_base, events=ev_base)
                outbox.resume_after_divergence(
                    "yoake-mae", resolution="rollback ok", handle=h_base, events=ev_base
                )

                # F3a: intermediate post_a (from before upgrade backfill) MUST be rejected!
                with self.assertRaises(DeliveryError):
                    outbox.sync_durable_handle(h_post_a, events=ev_post_a)

                # F3b: new fork replays the EXACT same pure clock tick (seq=2) and creates a new post!
                _advance(world_fork.state, 5, "tick:pure-clock")
                _commit_picshare_action(
                    world_fork,
                    seq=1,
                    character_id="mizuki",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_mizuki_main",
                    text="brand-new-forked-post",
                    minutes=5,
                )
                world_fork.checkpoint("new-fork-post")
                slugs = outbox.enqueue_from_durable_world(world_fork)
                self.assertEqual(len(slugs), 1)

                # F3b fallback: 0 -> 1(tick) -> 0 -> resume -> 1(tick) MUST succeed!
                tick_ev = Event(
                    event_id="tick:only:1",
                    type=EventType.WORLD_TIME_ADVANCED,
                    occurred_at=datetime(2026, 12, 2, 12, 5),
                    actor_id=None,
                    scope=EventScope.PUBLIC,
                    payload={"minutes": 5},
                )
                h0 = DurableSnapshotHandle(
                    world_id="tick-world",
                    session_id="s-tick",
                    revision=1,
                    event_count=0,
                    prefix_digest=compute_event_prefix_digest([], 0),
                    saved_at="2026-12-02T12:00:00",
                )
                h1_tick = DurableSnapshotHandle(
                    world_id="tick-world",
                    session_id="s-tick",
                    revision=2,
                    event_count=1,
                    prefix_digest=compute_event_prefix_digest([tick_ev], 1),
                    saved_at="2026-12-02T12:05:00",
                )
                outbox.sync_durable_handle(h0, events=[])
                outbox.sync_durable_handle(h1_tick, events=[tick_ev])
                with self.assertRaises(DeliveryError):
                    outbox.sync_durable_handle(h0, events=[])
                outbox.resume_after_divergence(
                    "tick-world", resolution="tick rollback ok", handle=h0, events=[]
                )
                outbox.sync_durable_handle(h1_tick, events=[tick_ev])
                outbox.close()
            finally:
                world.close()
                world_fork.close()

    # ── F6 + F7 + Acceptance ⑤: Unconditional verifier & concurrent parent veto ──
    def test_unconditional_meta_verifier_and_concurrent_parent_veto(self):
        server = _S3FakeWordPress()
        client = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server
        )
        p = _legacy_blog_post()

        # Inject unexpected pns_in_reply_to on top-level post -> rejected on create AND reconcile (F7).
        server.tamper_create = lambda item: {
            **item,
            "meta": {**item["meta"], "pns_in_reply_to": "wrong-parent"},
        }
        with self.assertRaises(DeliveryUncertain):
            client.submit_once(p)

        server.tamper_create = None
        server.tamper_reconcile = lambda item: {
            **item,
            "meta": {**item["meta"], "pns_account_handle": "spoofed"},
        }
        with self.assertRaises(DeliveryError):
            client.reconcile_status(p)

        # Interleaved concurrent parent veto (F6): reply A reads remote pending,
        # then before A claims, reply B observes remote trash and marks parent vetoed_in_wp.
        server2 = _S3FakeWordPress()
        client2 = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server2
        )
        with tempfile.TemporaryDirectory() as d:
            _, _, world = _build_real_picshare_world(Path(d) / "w")
            try:
                _commit_picshare_action(
                    world,
                    seq=1,
                    character_id="mizuki",
                    action_id=ActionId.PICSHARE_POST,
                    target_id="acct_mizuki_main",
                    text="親投稿",
                    minutes=5,
                )
                _advance(world.state, 5, "tick:ena:browse2")
                _commit_picshare_browse(world.state, "ena")
                _commit_picshare_action(
                    world,
                    seq=2,
                    character_id="ena",
                    action_id=ActionId.PICSHARE_REPLY,
                    target_id=encode_reply_target("ps_00000001", "acct_ena_selfie"),
                    text="返信A",
                    minutes=2,
                )
                world.checkpoint("parent-and-reply")
                h = world.durable_snapshot_handle()
                evs = world.state.events.events()

                outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
                parent_slug, reply_slug = outbox.enqueue_from_durable_world(world)
                self.assertEqual(outbox.dispatch(parent_slug, client2, handle=h, events=evs), 1)

                # When reply checks remote status (sees pending), simulate another worker
                # marking parent vetoed_in_wp before reply reaches Phase 2 claim!
                def veto_parent_in_db(_pid):
                    with outbox._write_tx():
                        outbox.db.execute(
                            "UPDATE pending_posts SET state='vetoed_in_wp' WHERE slug=?",
                            (parent_slug,),
                        )

                server2.on_get_status = veto_parent_in_db
                with self.assertRaises(DeliveryError):
                    outbox.dispatch(reply_slug, client2, handle=h, events=evs)
                r_state = outbox.db.execute(
                    "SELECT state FROM pending_posts WHERE slug=?", (reply_slug,)
                ).fetchone()[0]
                self.assertEqual(r_state, "blocked_parent_vetoed")
                self.assertEqual(len(server2.posts), 1)
                outbox.close()
            finally:
                world.close()


if __name__ == "__main__":
    unittest.main()
