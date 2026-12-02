import dataclasses
import io
import json
import os
import tempfile
import unittest
from datetime import datetime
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
)
from pns.models.action import ActionId, ActionProposal, encode_reply_target
from pns.models.authored import AuthoredTextError, GenerationAudit
from pns.models.event import Event, EventScope, EventType
from pns.models.session import SessionState
from pns.models.time_events import TimeEventPolicy
from pns.models.world_state import WorldState
from pns.runtime.autonomy.audit import AuditRequest, ScriptedAuditor
from pns.runtime.autonomy.generation import AuthoredLinePolicy, ScriptedLineGenerator
from pns.runtime.memory.recall import MemoryRecall
from pns.runtime.persistence.lifecycle import (
    DurableSnapshotHandle,
    RuntimeAdapters,
    WorldLifecycleService,
    compute_event_prefix_digest,
)
from pns.runtime.persistence.store import FileWorldStore, SaveResult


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

        # Single post status GET: /wp-json/wp/v2/posts/<id>
        if request.get_method() == "GET" and parsed.path.startswith("/wp-json/wp/v2/posts/"):
            pid = int(parsed.path.rsplit("/", 1)[-1])
            for p in self.posts:
                if p["id"] == pid:
                    return _Response(p)
            raise HTTPError(request.full_url, 404, "not found", {}, None)

        if request.get_method() == "GET":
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


def _picshare_post(**overrides) -> PendingPost:
    data = dict(
        world_id="yoake-mae",
        source_id="prop-1",
        session_id="sess-1",
        character_id="mizuki",
        title="今日の新作リボン",
        content="今日の新作リボン、やっと仕上がった！",
        drift_score=1.5,
        router_confidence=0.92,
        timeline_epoch=0,
        post_id="ps_00000001",
        source_event_id="evt-100",
        action_id="picshare.post",
        target_id="acct_mizuki_main",
        account_id="acct_mizuki_main",
        account_handle="Amia",
        identity_link="public_self",
        interaction_type="picshare_post",
    )
    data.update(overrides)
    return PendingPost(**data)


def _picshare_audit(post: PendingPost, **overrides) -> GenerationAudit:
    payload = {"text": post.content}
    if post.action_id == "picshare.post":
        payload["title"] = post.title
    data = dict(
        proposal_id=post.source_id,
        character_id=post.character_id,
        payload=payload,
        drift_score=post.drift_score,
        threshold=5.0,
        audited_at=datetime(2026, 12, 2, 12, 0),
        confidence=post.router_confidence,
        action_id=post.action_id,
        target_id=post.target_id,
    )
    data.update(overrides)
    return GenerationAudit(**data)


def _dummy_event(eid: str, text: str) -> Event:
    return Event(
        event_id=eid,
        type=EventType.PICSHARE_POSTED,
        occurred_at=datetime(2026, 12, 2, 12, 0),
        actor_id="mizuki",
        scope=EventScope.PUBLIC,
        payload={"post_id": "ps_00000001", "account_id": "acct_mizuki_main", "text": text},
    )


class World3PicshareS3Tests(unittest.TestCase):
    # ── Acceptance ①: Audit action/target cross-binding & audit-free LIKE ──
    def test_audit_rejects_cross_account_cross_parent_and_missing_binding(self):
        proposal_ena_selfie = ActionProposal(
            proposal_id="prop-cross-1",
            character_id="ena",
            action_id=ActionId.PICSHARE_POST,
            target_id="acct_ena_selfie",
            payload={"text": "今日の空きれい"},
        )
        proposal_ena_anon = ActionProposal(
            proposal_id="prop-cross-1",
            character_id="ena",
            action_id=ActionId.PICSHARE_POST,
            target_id="acct_ps_01",
            payload={"text": "今日の空きれい"},
        )
        # Audit bound to acct_ena_selfie MUST fail binding to acct_ps_01 with identical text.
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
        audit_selfie.require_binding(proposal_ena_selfie)
        with self.assertRaises(AuthoredTextError):
            audit_selfie.require_binding(proposal_ena_anon)

        # Missing action_id / target_id MUST fail for picshare.post.
        legacy_audit = GenerationAudit(
            proposal_id="prop-cross-1",
            character_id="ena",
            payload={"text": "今日の空きれい"},
            drift_score=1.0,
            threshold=5.0,
            audited_at=datetime(2026, 12, 2, 12, 0),
        )
        with self.assertRaises(AuthoredTextError):
            legacy_audit.require_binding(proposal_ena_selfie)

        # Cross-parent reply with identical text MUST fail.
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

        # Outbox enqueue also rejects cross-target / cross-action audits.
        with tempfile.TemporaryDirectory() as d:
            outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
            post_anon = _picshare_post(
                source_id="prop-cross-1",
                character_id="ena",
                title="空",
                content="今日の空きれい",
                target_id="acct_ps_01",
                account_id="acct_ps_01",
                account_handle="haiiro_note",
                identity_link="pseudonymous",
                drift_score=1.0,
                router_confidence=0.0,
            )
            with self.assertRaises(SubmissionError):
                outbox.enqueue(post_anon, audit_selfie)
            outbox.close()

    def test_categories_cover_20_residents_5_units_and_pseudonymous_isolation(self):
        self.assertEqual(len(CHARACTERS), 20)
        self.assertEqual(len(UNIT_CATEGORIES), 5)
        self.assertEqual(PSEUDONYMOUS_CATEGORY, ("picshare-anon", "Picshare 匿名"))

        anon_post = _picshare_post(
            character_id="ena",
            target_id="acct_ps_01",
            account_id="acct_ps_01",
            account_handle="haiiro_note",
            identity_link="pseudonymous",
        )
        server = _S3FakeWordPress()
        client = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server
        )
        wp_id = client.submit_once(anon_post)
        self.assertEqual(wp_id, 1)
        stored = server.posts[0]
        self.assertEqual(stored["categories"], [30])
        self.assertEqual(stored["meta"]["character_jp"], "haiiro_note")
        self.assertEqual(stored["meta"]["pns_account_handle"], "haiiro_note")
        self.assertNotIn("東雲", json.dumps(stored, ensure_ascii=False))
        self.assertNotIn("絵名", json.dumps(stored, ensure_ascii=False))

    # ── Acceptance ②: directory_synced=False never issues durable handle ──
    def test_directory_synced_false_blocks_durable_handle_and_outbound(self):
        with tempfile.TemporaryDirectory() as d:
            store = FileWorldStore(Path(d))
            service = WorldLifecycleService(store)
            world_state = WorldState(clock=datetime(2026, 12, 2, 12, 0))
            state = SessionState(
                session_id="sess-dur",
                scene="nightcord",
                characters=["mizuki"],
                world_state=world_state,
                time_events=TimeEventPolicy(epoch=world_state.clock),
            )
            adapters = RuntimeAdapters(
                auditor=ScriptedAuditor(default_score=1.0),
                policy_factory=lambda s: AuthoredLinePolicy(
                    ScriptedLineGenerator({"mizuki": "在的哦"}),
                    recall=MemoryRecall(s),
                ),
            )
            world = service.create("yoake-mae", state, adapters=adapters, start=False)
            try:
                handle = world.durable_snapshot_handle()
                self.assertIsNotNone(handle)
                self.assertTrue(handle.durable)
                self.assertTrue(handle.directory_synced)

                # Simulate directory_synced=False on next checkpoint.
                orig_save = store.save

                def unsynced_save(archive):
                    res = orig_save(archive)
                    return dataclasses.replace(res, directory_synced=False)

                with patch.object(store, "save", side_effect=unsynced_save):
                    world.checkpoint("unsynced-test")

                self.assertIsNone(world.durable_snapshot_handle())
                outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
                with self.assertRaises(DeliveryError):
                    outbox.enqueue_from_durable_world(world)
                outbox.close()
            finally:
                world.close()

    # ── Acceptance ③: Rollback divergence gate & epoch-isolated fork ──
    def test_rollback_divergence_blocks_old_envelope_and_isolates_new_epoch(self):
        ev_r10 = [_dummy_event("e1", "r10-base")]
        ev_r11 = ev_r10 + [_dummy_event("e2", "r11-first"), _dummy_event("e3", "r11-second")]
        ev_fork = ev_r10 + [_dummy_event("e2-fork", "r11-forked-text")]

        h_r11 = DurableSnapshotHandle(
            world_id="yoake-mae",
            session_id="sess-1",
            revision=11,
            event_count=len(ev_r11),
            prefix_digest=compute_event_prefix_digest(ev_r11),
            saved_at="2026-12-02T12:00:00",
        )
        h_r10 = DurableSnapshotHandle(
            world_id="yoake-mae",
            session_id="sess-1",
            revision=10,
            event_count=len(ev_r10),
            prefix_digest=compute_event_prefix_digest(ev_r10),
            saved_at="2026-12-02T11:50:00",
        )
        h_fork = DurableSnapshotHandle(
            world_id="yoake-mae",
            session_id="sess-1",
            revision=12,
            event_count=len(ev_fork),
            prefix_digest=compute_event_prefix_digest(ev_fork),
            saved_at="2026-12-02T12:10:00",
        )

        server = _S3FakeWordPress()
        client = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server
        )

        with tempfile.TemporaryDirectory() as d:
            outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
            outbox.sync_durable_handle(h_r11, events=ev_r11)

            p1 = _picshare_post(source_id="prop-1", post_id="ps_00000001", source_event_id="e2", content="r11-first")
            p2 = _picshare_post(source_id="prop-2", post_id="ps_00000002", source_event_id="e3", content="r11-second")
            outbox.enqueue(p1, _picshare_audit(p1))
            outbox.enqueue(p2, _picshare_audit(p2))

            # Dispatch p1 in epoch 0 -> sent (wp_post_id=1).
            self.assertEqual(outbox.dispatch(p1.slug, client, handle=h_r11, events=ev_r11), 1)

            # World rolls back to r10: worker attempting to dispatch old r11 p2 MUST be blocked.
            with self.assertRaises(DeliveryError):
                outbox.dispatch(p2.slug, client, handle=h_r10, events=ev_r10)

            meta = outbox.get_world_meta("yoake-mae")
            self.assertEqual(meta["active_timeline_epoch"], 1)
            self.assertEqual(meta["outbox_paused"], "history_diverged")

            # Old epoch sent row preserved in operational history, marked superseded_by_rollback.
            r1 = outbox.db.execute(
                "SELECT state, wp_post_id, epoch_status FROM pending_posts WHERE slug=?",
                (p1.slug,),
            ).fetchone()
            self.assertEqual(r1, ("sent", 1, "superseded_by_rollback"))

            # Old epoch unsent row marked superseded_by_rollback.
            r2 = outbox.db.execute(
                "SELECT state, epoch_status FROM pending_posts WHERE slug=?",
                (p2.slug,),
            ).fetchone()
            self.assertEqual(r2, ("superseded_by_rollback", "superseded_by_rollback"))

            # While paused, new enqueue is refused.
            p_fork = _picshare_post(
                source_id="prop-fork-1",
                post_id="ps_00000001",
                source_event_id="e2-fork",
                timeline_epoch=1,
                content="r11-forked-text",
            )
            with self.assertRaises(DeliveryError):
                outbox.enqueue(p_fork, _picshare_audit(p_fork))

            # Maintainer reviews divergence and explicitly resumes on epoch 1.
            outbox.resume_after_divergence(
                "yoake-mae",
                resolution="Reviewed rollback to r10; old WP #1 left for manual trash",
                handle=h_fork,
            )
            self.assertNotEqual(p_fork.slug, p1.slug)
            outbox.enqueue(p_fork, _picshare_audit(p_fork))
            wp_id_fork = outbox.dispatch(p_fork.slug, client, handle=h_fork, events=ev_fork)
            self.assertEqual(wp_id_fork, 2)
            self.assertEqual(len(server.posts), 2)
            outbox.close()

    # ── Acceptance ④: F10 dual idempotency gate & CAS late-receipt isolation ──
    def test_f10_dual_gate_blocks_uncertain_release_until_both_flags_true(self):
        server = _S3FakeWordPress(atomic_idempotency=True)
        server.reject = 503
        client = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server
        )
        p = _picshare_post()
        with tempfile.TemporaryDirectory() as d:
            outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
            outbox.enqueue(p, _picshare_audit(p))
            with self.assertRaises(DeliveryUncertain):
                outbox.dispatch(p.slug, client)

            server.reject = None
            # Remote declares pns_atomic_idempotency=True, but env var is NOT set -> MUST refuse.
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop(ATOMIC_IDEMPOTENCY_VERIFIED_ENV, None)
                with self.assertRaises(DeliveryUncertain):
                    outbox.release_for_retry(
                        p.slug, client, resolution="confirmed absent on WP"
                    )

            # Env var set to true, but remote does NOT declare atomic idempotency -> MUST refuse.
            server_no_atomic = _S3FakeWordPress(atomic_idempotency=False)
            client_no_atomic = WordPressPendingPosts(
                "http://127.0.0.1:8090", "pns_bot", "secret", opener=server_no_atomic
            )
            with patch.dict(os.environ, {ATOMIC_IDEMPOTENCY_VERIFIED_ENV: "true"}):
                with self.assertRaises(DeliveryUncertain):
                    outbox.release_for_retry(
                        p.slug, client_no_atomic, resolution="confirmed absent on WP"
                    )

            # BOTH remote pns_atomic_idempotency=True AND env var true -> release succeeds.
            with patch.dict(os.environ, {ATOMIC_IDEMPOTENCY_VERIFIED_ENV: "true"}):
                self.assertIsNone(
                    outbox.release_for_retry(
                        p.slug, client, resolution="S4 concurrent double-POST verified"
                    )
                )
            self.assertEqual(outbox.dispatch(p.slug, client), 1)
            outbox.close()

    def test_cas_blocks_late_receipt_after_rollback_during_in_flight(self):
        ev_r11 = [_dummy_event("e1", "base"), _dummy_event("e2", "in-flight")]
        ev_r10 = [_dummy_event("e1", "base")]
        h_r11 = DurableSnapshotHandle(
            world_id="yoake-mae",
            session_id="sess-1",
            revision=11,
            event_count=len(ev_r11),
            prefix_digest=compute_event_prefix_digest(ev_r11),
            saved_at="2026-12-02T12:00:00",
        )
        h_r10 = DurableSnapshotHandle(
            world_id="yoake-mae",
            session_id="sess-1",
            revision=10,
            event_count=len(ev_r10),
            prefix_digest=compute_event_prefix_digest(ev_r10),
            saved_at="2026-12-02T11:50:00",
        )

        server = _S3FakeWordPress()
        client = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server
        )
        p = _picshare_post(source_event_id="e2")

        with tempfile.TemporaryDirectory() as d:
            outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
            outbox.sync_durable_handle(h_r11, events=ev_r11)
            outbox.enqueue(p, _picshare_audit(p))

            # Trigger rollback divergence while POST is in flight.
            def trigger_rollback_mid_flight():
                with self.assertRaises(DeliveryError):
                    outbox.sync_durable_handle(h_r10, events=ev_r10)

            server.on_post = trigger_rollback_mid_flight
            with self.assertRaises(DeliveryError):
                outbox.dispatch(p.slug, client, handle=h_r11, events=ev_r11)

            # Row stays superseded_by_rollback (NOT overwritten to `sent`), and late receipt is audited.
            row = outbox.db.execute(
                "SELECT state, epoch_status FROM pending_posts WHERE slug=?", (p.slug,)
            ).fetchone()
            self.assertEqual(row, ("superseded_by_rollback", "superseded_by_rollback"))
            audits = outbox.delivery_audit_entries(p.slug)
            self.assertTrue(any(a["event"] == "late_receipt_ignored" for a in audits))
            outbox.close()

    # ── Acceptance ⑤: Shared full-field verifier & unified parent status rule ──
    def test_create_and_reconcile_share_full_field_verification(self):
        server = _S3FakeWordPress()
        client = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server
        )
        p = _picshare_post()

        # Tampered content on create_pending response MUST raise DeliveryUncertain.
        server.tamper_create = lambda item: {**item, "content": {"raw": "改ざんされた本文"}}
        with self.assertRaises(DeliveryUncertain):
            client.submit_once(p)

        # Tampered category on reconcile MUST raise DeliveryError.
        server.tamper_create = None
        server.tamper_reconcile = lambda item: {**item, "categories": [999]}
        with self.assertRaises(DeliveryError):
            client.reconcile_status(p)

    def test_parent_draft_holds_reply_and_parent_trash_blocks_reply_permanently(self):
        server = _S3FakeWordPress()
        client = WordPressPendingPosts(
            "http://127.0.0.1:8090", "pns_bot", "secret", opener=server
        )
        parent = _picshare_post(
            source_id="prop-parent",
            post_id="ps_00000001",
            source_event_id="evt-p1",
            content="親投稿です",
        )
        reply = _picshare_post(
            source_id="prop-reply",
            post_id="ps_00000002",
            source_event_id="evt-p2",
            action_id="picshare.reply",
            target_id=encode_reply_target("ps_00000001", "acct_mizuki_main"),
            content="返信です",
            in_reply_to=parent.slug,
            interaction_type="picshare_reply",
        )

        with tempfile.TemporaryDirectory() as d:
            outbox = PendingPostOutbox(Path(d) / "outbox.sqlite3")
            outbox.enqueue(parent, _picshare_audit(parent))
            outbox.enqueue(reply, _picshare_audit(reply), parent_slug=parent.slug)

            # Parent still queued -> reply stays queued, returns None.
            self.assertIsNone(outbox.dispatch(reply.slug, client))
            self.assertEqual(len(server.posts), 0)

            # Dispatch parent -> wp_post_id=1 (pending).
            self.assertEqual(outbox.dispatch(parent.slug, client), 1)

            # Editor moves parent to draft in WP -> reply MUST wait in queued.
            server.posts[0]["status"] = "draft"
            self.assertIsNone(outbox.dispatch(reply.slug, client))
            self.assertEqual(len(server.posts), 1)

            # Editor moves parent to trash in WP -> parent vetoed_in_wp, reply blocked_parent_vetoed.
            server.posts[0]["status"] = "trash"
            with self.assertRaises(DeliveryError):
                outbox.dispatch(reply.slug, client)
            p_state = outbox.db.execute(
                "SELECT state FROM pending_posts WHERE slug=?", (parent.slug,)
            ).fetchone()[0]
            r_state = outbox.db.execute(
                "SELECT state FROM pending_posts WHERE slug=?", (reply.slug,)
            ).fetchone()[0]
            self.assertEqual(p_state, "vetoed_in_wp")
            self.assertEqual(r_state, "blocked_parent_vetoed")
            self.assertEqual(len(server.posts), 1)
            outbox.close()


if __name__ == "__main__":
    unittest.main()
