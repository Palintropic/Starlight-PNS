"""Sekai Times pending-post transport and WORLD-3 S3 outbound bridge."""

from dataclasses import dataclass
import base64
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pns.models.action import decode_reply_target
from pns.models.authored import GenerationAudit
from pns.models.durable_snapshot import (
    DurableSnapshotHandle,
    compute_event_prefix_digest,
)
from pns.models.event import EventType

# Sent on every request. Cloudflare in front of the site rejects urllib's default
# agent (error 1010); this one names the client honestly and does not pose as a browser.
USER_AGENT = "StarlightPNS/1.0 (+https://25nightcord.com; Sekai Times outbound)"

# Operational gate required in addition to remote `pns_atomic_idempotency: true`
# before `uncertain` rows may ever be released back to `queued` (WORLD-3 S3 §8.2 / F10).
ATOMIC_IDEMPOTENCY_VERIFIED_ENV = "PNS_SEKAI_TIMES_ATOMIC_IDEMPOTENCY_VERIFIED"

DEFAULT_LEASE_TTL_SECONDS = 60.0

CHARACTERS: Dict[str, Tuple[str, str]] = {
    # 25ji
    "kanade": ("kanade", "宵崎奏"),
    "mafuyu": ("mafuyu", "朝比奈まふゆ"),
    "ena": ("ena", "東雲絵名"),
    "mizuki": ("mzk", "暁山瑞希"),
    # MORE MORE JUMP!
    "minori": ("minori", "花里みのり"),
    "haruka": ("haruka", "桐谷遥"),
    "airi": ("airi", "桃井愛莉"),
    "shizuku": ("shizuku", "日野森雫"),
    # Leo/need
    "ichika": ("ichika", "星乃一歌"),
    "saki": ("saki", "天馬咲希"),
    "honami": ("honami", "望月穂波"),
    "shiho": ("shiho", "日野森志歩"),
    # Vivid BAD SQUAD
    "kohane": ("kohane", "小豆沢こはね"),
    "an": ("an", "白石杏"),
    "akito": ("akito", "東雲彰人"),
    "toya": ("toya", "青柳冬弥"),
    # Wonderlands x Showtime
    "tsukasa": ("tsukasa", "天馬司"),
    "emu": ("emu", "鳳えむ"),
    "nene": ("nene", "草薙寧々"),
    "rui": ("rui", "神代類"),
}

UNIT_CATEGORIES: Dict[str, Tuple[str, str]] = {
    "25ji": ("25ji", "25時、ナイトコードで。"),
    "mmj": ("mmj", "MORE MORE JUMP!"),
    "leoneed": ("leoneed", "Leo/need"),
    "vbs": ("vbs", "Vivid BAD SQUAD"),
    "wxs": ("wxs", "ワンダーランズ×ショウタイム"),
}

PSEUDONYMOUS_CATEGORY: Tuple[str, str] = ("picshare-anon", "Picshare 匿名")

VALID_IDENTITY_LINKS = ("public_self", "pseudonymous", "unit_official")
VALID_INTERACTION_TYPES = ("blog_post", "picshare_post", "picshare_reply")
RECONCILE_STATUSES = ("pending", "publish", "draft", "trash")


class SubmissionError(ValueError):
    """The proposed post does not meet the outbound contract."""


class DeliveryError(RuntimeError):
    """A safe, redacted WordPress read or contract error."""


class DeliveryRejected(DeliveryError):
    """WordPress returned a client error to a write; reconciliation is still required."""


class DeliveryUncertain(RuntimeError):
    """The write may have landed. A retry must reconcile before another POST."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


@dataclass(frozen=True)
class ReconcileResult:
    wp_post_id: int
    status: str


def _extract_raw_wp_field(value) -> Optional[str]:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        raw = value.get("raw")
        if isinstance(raw, str):
            return raw
    return None


def _atomic_idempotency_verified_by_ops() -> bool:
    return os.environ.get(ATOMIC_IDEMPOTENCY_VERIFIED_ENV, "").strip().lower() == "true"


@dataclass(frozen=True)
class PendingPost:
    world_id: str
    source_id: str
    session_id: str
    character_id: str
    title: str
    content: str
    drift_score: float
    router_confidence: float
    # WORLD-3 S3 extensions (all optional with backward-compatible defaults).
    timeline_epoch: int = 0
    post_id: Optional[str] = None
    source_event_id: Optional[str] = None
    action_id: Optional[str] = None
    target_id: Optional[str] = None
    account_id: Optional[str] = None
    account_handle: Optional[str] = None
    identity_link: str = "public_self"
    unit_id: Optional[str] = None
    in_reply_to: Optional[str] = None
    interaction_type: str = "blog_post"

    def __post_init__(self):
        for name in ("world_id", "source_id", "session_id", "title", "content"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise SubmissionError(f"{name} 必须是非空字符串")
        if self.identity_link not in VALID_IDENTITY_LINKS:
            raise SubmissionError(f"不支持的 identity_link: {self.identity_link!r}")
        if self.interaction_type not in VALID_INTERACTION_TYPES:
            raise SubmissionError(f"不支持的 interaction_type: {self.interaction_type!r}")
        if isinstance(self.timeline_epoch, bool) or not isinstance(
            self.timeline_epoch, int
        ) or self.timeline_epoch < 0:
            raise SubmissionError("timeline_epoch 必须是非负整数")
        if self.identity_link == "public_self":
            if self.character_id not in CHARACTERS:
                raise SubmissionError("角色尚未映射到 Sekai Times 分类")
        elif self.identity_link == "unit_official":
            if self.unit_id not in UNIT_CATEGORIES:
                raise SubmissionError("团体号必须映射到已知 Sekai Times 团体分类")
            if self.character_id not in CHARACTERS:
                raise SubmissionError("角色尚未映射到 Sekai Times 分类")
        elif self.identity_link == "pseudonymous":
            if not isinstance(self.account_handle, str) or not self.account_handle.strip():
                raise SubmissionError("匿名号投稿必须提供非空 account_handle")
            if self.character_id not in CHARACTERS:
                raise SubmissionError("角色尚未映射到 Sekai Times 分类")
        if self.action_id is not None and self.action_id not in (
            "picshare.post",
            "picshare.reply",
        ):
            raise SubmissionError(f"不支持的出站 action_id: {self.action_id!r}")
        if self.action_id in ("picshare.post", "picshare.reply"):
            if not isinstance(self.target_id, str) or not self.target_id.strip():
                raise SubmissionError("Picshare 正文动作投稿必须提供 target_id")
            if not isinstance(self.post_id, str) or not self.post_id.strip():
                raise SubmissionError("Picshare 投稿必须提供 post_id")
            if not isinstance(self.source_event_id, str) or not self.source_event_id.strip():
                raise SubmissionError("Picshare 投稿必须分开保存 source_event_id")
        for opt_name in ("post_id", "source_event_id", "target_id", "account_id", "account_handle", "in_reply_to"):
            val = getattr(self, opt_name)
            if val is not None and (not isinstance(val, str) or not val.strip()):
                raise SubmissionError(f"{opt_name} 若提供则必须是非空字符串")
        for name, maximum in (("drift_score", 10), ("router_confidence", 1)):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SubmissionError(f"{name} 必须是数字")
            if not math.isfinite(value) or not 0 <= value <= maximum:
                raise SubmissionError(f"{name} 超出范围")

    @property
    def source_key(self) -> str:
        """Canonical source key. Includes timeline_epoch for Picshare / epoch-scoped posts."""
        if self.post_id is None and self.timeline_epoch == 0:
            return f"{self.world_id}\0{self.source_id}"
        return f"{self.world_id}:e{self.timeline_epoch}:{self.post_id or self.source_id}"

    @property
    def slug(self) -> str:
        digest = hashlib.sha256(self.source_key.encode("utf-8")).hexdigest()[:32]
        return f"pns-{digest}"

    @property
    def category_contract(self) -> Tuple[str, str]:
        if self.identity_link == "pseudonymous":
            return PSEUDONYMOUS_CATEGORY
        if self.identity_link == "unit_official":
            return UNIT_CATEGORIES[self.unit_id]
        return CHARACTERS[self.character_id]

    @property
    def expected_character_jp(self) -> str:
        if self.identity_link == "pseudonymous":
            # Off-site anonymity invariant (WORLD-3 §8.2): never leak real name.
            return self.account_handle
        if self.identity_link == "unit_official":
            return self.account_handle or UNIT_CATEGORIES[self.unit_id][1]
        return CHARACTERS[self.character_id][1]

    def to_envelope_dict(self) -> Dict:
        data = {
            "world_id": self.world_id,
            "source_id": self.source_id,
            "session_id": self.session_id,
            "character_id": self.character_id,
            "title": self.title,
            "content": self.content,
            "drift_score": self.drift_score,
            "router_confidence": self.router_confidence,
        }
        # Only serialize S3 optional fields when non-default so legacy envelopes remain stable.
        if self.timeline_epoch != 0:
            data["timeline_epoch"] = self.timeline_epoch
        for key in (
            "post_id",
            "source_event_id",
            "action_id",
            "target_id",
            "account_id",
            "account_handle",
            "unit_id",
            "in_reply_to",
        ):
            val = getattr(self, key)
            if val is not None:
                data[key] = val
        if self.identity_link != "public_self":
            data["identity_link"] = self.identity_link
        if self.interaction_type != "blog_post":
            data["interaction_type"] = self.interaction_type
        return data

    def payload(self, category_id: int) -> Dict:
        meta = {
            "character_jp": self.expected_character_jp,
            "drift_score": self.drift_score,
            "session_id": self.session_id,
            "pns_submission_id": self.slug,
            "router_confidence": self.router_confidence,
            "interaction_type": self.interaction_type,
        }
        if self.account_handle is not None:
            meta["pns_account_handle"] = self.account_handle
        if self.in_reply_to is not None:
            meta["pns_in_reply_to"] = self.in_reply_to
        return {
            "title": self.title,
            "content": self.content,
            "slug": self.slug,
            "status": "pending",
            "categories": [category_id],
            "meta": meta,
        }


def _verify_wp_post_matches(
    wp_item: Mapping,
    post: PendingPost,
    expected_category_id: int,
    *,
    error_cls=DeliveryError,
) -> int:
    """Single full-field verifier shared by create_pending() and reconcile() (WORLD-3 S3 §8.2)."""
    if not isinstance(wp_item, Mapping):
        raise error_cls("Sekai Times 响应格式不合法")
    meta = wp_item.get("meta") or {}
    if not isinstance(meta, Mapping):
        raise error_cls("Sekai Times 投稿元数据格式不合法")
    if meta.get("pns_submission_id") != post.slug:
        raise error_cls("Sekai Times 投稿 pns_submission_id 不匹配")
    if meta.get("session_id") != post.session_id:
        raise error_cls("Sekai Times 投稿 session_id 不匹配")
    if meta.get("interaction_type") != post.interaction_type:
        raise error_cls("Sekai Times 投稿 interaction_type 不匹配")
    if meta.get("character_jp") != post.expected_character_jp:
        raise error_cls("Sekai Times 投稿 character_jp 不匹配")
    categories = wp_item.get("categories")
    if not isinstance(categories, list) or set(categories) != {expected_category_id} or len(categories) != 1:
        raise error_cls("Sekai Times 投稿分类集合不匹配")
    if post.account_handle is not None and meta.get("pns_account_handle") != post.account_handle:
        raise error_cls("Sekai Times 投稿 pns_account_handle 不匹配")
    if post.in_reply_to is not None and meta.get("pns_in_reply_to") != post.in_reply_to:
        raise error_cls("Sekai Times 投稿 pns_in_reply_to 不匹配")
    raw_title = _extract_raw_wp_field(wp_item.get("title"))
    raw_content = _extract_raw_wp_field(wp_item.get("content"))
    if raw_title != post.title or raw_content != post.content:
        raise error_cls("Sekai Times 投稿标题或正文与本地原文不匹配")
    post_id = wp_item.get("id")
    if isinstance(post_id, bool) or not isinstance(post_id, int) or post_id <= 0:
        raise error_cls("Sekai Times 投稿 ID 不合法")
    return post_id


class WordPressPendingPosts:
    @classmethod
    def from_env(cls):
        return cls(
            os.environ.get("PNS_SEKAI_TIMES_URL", ""),
            os.environ.get("PNS_SEKAI_TIMES_USERNAME", ""),
            os.environ.get("PNS_SEKAI_TIMES_APPLICATION_PASSWORD", ""),
        )

    def __init__(self, base_url, username, application_password, *, opener=None):
        parsed = urlparse(base_url)
        local_http = parsed.scheme == "http" and parsed.hostname in {
            "localhost",
            "127.0.0.1",
            "::1",
        }
        if parsed.scheme != "https" and not local_http:
            raise SubmissionError("WordPress 地址必须使用 HTTPS（本地回环测试除外）")
        if (
            not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise SubmissionError("WordPress 地址必须是站点根地址")
        if not username or not application_password:
            raise SubmissionError("缺少 WordPress Application Password 配置")
        self.base_url = base_url.rstrip("/")
        self.opener = opener if opener is not None else build_opener(_NoRedirect()).open
        token = base64.b64encode(
            f"{username}:{application_password}".encode("utf-8")
        ).decode("ascii")
        self._authorization = f"Basic {token}"
        self._contract_verified = False
        self.atomic_idempotency_declared = False

    def _request(self, method, path, body=None, *, expected=None):
        url = self.base_url + "/wp-json/" + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body else None
        request = Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": self._authorization,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with self.opener(request, timeout=10) as response:
                result = json.load(response)
                status = response.status
        except HTTPError as exc:
            exc.close()
            if method == "POST" and (300 <= exc.code < 400 or exc.code >= 500):
                raise DeliveryUncertain("WordPress 写入结果不确定") from None
            if method == "POST":
                raise DeliveryRejected(f"WordPress 返回 HTTP {exc.code}") from None
            raise DeliveryError(f"WordPress 返回 HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError, ValueError):
            if method == "POST":
                raise DeliveryUncertain("WordPress 写入结果不确定") from None
            raise DeliveryError("无法读取 WordPress 对账数据") from None
        if not 200 <= status < 300:
            raise DeliveryError(f"WordPress 返回 HTTP {status}")
        if expected is not None and not isinstance(result, expected):
            raise DeliveryError("WordPress 对账响应格式不合法")
        if method == "POST" and not isinstance(result, dict):
            raise DeliveryUncertain("WordPress 创建结果需要人工对账")
        return result

    def verify_contract(self):
        if self._contract_verified:
            return
        index = self._request("GET", "", expected=dict)
        route = (index.get("routes") or {}).get("/wp/v2/posts") or {}
        endpoints = route.get("endpoints") or []
        writers = [item for item in endpoints if "POST" in item.get("methods", [])]
        if len(writers) != 1:
            raise DeliveryError("Sekai Times 没有唯一的文章写入契约")
        meta = (writers[0].get("args") or {}).get("meta") or {}
        properties = meta.get("properties") or {}
        if "pns_submission_id" not in properties:
            raise DeliveryError("Sekai Times 尚未部署 pns_submission_id，拒绝写入")
        self.atomic_idempotency_declared = bool(
            index.get("pns_atomic_idempotency") is True
            or route.get("pns_atomic_idempotency") is True
            or writers[0].get("pns_atomic_idempotency") is True
        )
        self._contract_verified = True

    def _category(self, post: PendingPost) -> int:
        slug, expected_name = post.category_contract
        categories = self._request(
            "GET", "wp/v2/categories?" + urlencode({"slug": slug}), expected=list
        )
        exact = [c for c in categories if c.get("slug") == slug]
        if len(exact) != 1 or exact[0].get("name") != expected_name:
            raise DeliveryError("Sekai Times 角色分类与本地契约不一致")
        term_id = exact[0].get("id")
        if isinstance(term_id, bool) or not isinstance(term_id, int) or term_id <= 0:
            raise DeliveryError("Sekai Times 角色分类 ID 不合法")
        return term_id

    def reconcile_status(self, post: PendingPost) -> Optional[ReconcileResult]:
        """Reconcile across pending, publish, draft, and trash with full-field verification."""
        self.verify_contract()
        found = []
        for status in RECONCILE_STATUSES:
            offset = 0
            while True:
                query = urlencode(
                    {
                        "context": "edit",
                        "status": status,
                        "per_page": 100,
                        "offset": offset,
                        "orderby": "id",
                        "order": "asc",
                    }
                )
                page = self._request("GET", "wp/v2/posts?" + query, expected=list)
                found.extend(page)
                if len(page) < 100:
                    break
                offset += 100
        exact = [
            item
            for item in found
            if (item.get("meta") or {}).get("pns_submission_id") == post.slug
        ]
        if not exact:
            return None
        if len(exact) != 1:
            raise DeliveryError("Sekai Times 投稿来源标记重复")
        item = exact[0]
        expected_category_id = self._category(post)
        post_id = _verify_wp_post_matches(
            item, post, expected_category_id, error_cls=DeliveryError
        )
        status = item.get("status")
        if status not in RECONCILE_STATUSES:
            raise DeliveryError(f"Sekai Times 投稿状态不合法: {status!r}")
        return ReconcileResult(wp_post_id=post_id, status=status)

    def reconcile(self, post: PendingPost) -> Optional[int]:
        result = self.reconcile_status(post)
        return result.wp_post_id if result is not None else None

    def get_post_status(self, wp_post_id: int) -> Optional[str]:
        """Lightweight remote status re-check for a parent post before dispatching a reply."""
        if isinstance(wp_post_id, bool) or not isinstance(wp_post_id, int) or wp_post_id <= 0:
            raise DeliveryError("父帖 wp_post_id 不合法")
        self.verify_contract()
        item = self._request(
            "GET",
            f"wp/v2/posts/{wp_post_id}?" + urlencode({"context": "edit"}),
            expected=dict,
        )
        status = item.get("status")
        if status not in RECONCILE_STATUSES:
            raise DeliveryError(f"父帖状态不合法: {status!r}")
        return status

    def submit_once(self, post: PendingPost) -> int:
        existing = self.reconcile_status(post)
        if existing is not None:
            if existing.status == "trash":
                raise DeliveryError("该投稿已在 WordPress 被移入回收站（vetoed_in_wp）")
            return existing.wp_post_id
        category_id = self._category(post)
        return self.create_pending(post, category_id)

    def create_pending(self, post: PendingPost, category_id: int) -> int:
        """Call only after reconciliation and category validation."""
        created = self._request(
            "POST", "wp/v2/posts", post.payload(category_id), expected=dict
        )
        if created.get("status") != "pending":
            raise DeliveryUncertain("WordPress 创建结果需要人工对账")
        return _verify_wp_post_matches(
            created, post, category_id, error_cls=DeliveryUncertain
        )


class PendingPostOutbox:
    """Durable outbox with atomic epoch/prefix divergence gate and conditional CAS leases."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._gate_lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS pending_posts ("
            "slug TEXT PRIMARY KEY, envelope TEXT NOT NULL, state TEXT NOT NULL, "
            "wp_post_id INTEGER, resolution TEXT, "
            "world_id TEXT, timeline_epoch INTEGER NOT NULL DEFAULT 0, "
            "post_id TEXT, parent_slug TEXT, "
            "epoch_status TEXT NOT NULL DEFAULT 'active', "
            "lease_id TEXT, lease_expires_at REAL)"
        )
        columns = {
            row[1] for row in self.db.execute("PRAGMA table_info(pending_posts)")
        }
        migrations = [
            ("resolution", "ALTER TABLE pending_posts ADD COLUMN resolution TEXT"),
            ("world_id", "ALTER TABLE pending_posts ADD COLUMN world_id TEXT"),
            (
                "timeline_epoch",
                "ALTER TABLE pending_posts ADD COLUMN timeline_epoch INTEGER NOT NULL DEFAULT 0",
            ),
            ("post_id", "ALTER TABLE pending_posts ADD COLUMN post_id TEXT"),
            ("parent_slug", "ALTER TABLE pending_posts ADD COLUMN parent_slug TEXT"),
            (
                "epoch_status",
                "ALTER TABLE pending_posts ADD COLUMN epoch_status TEXT NOT NULL DEFAULT 'active'",
            ),
            ("lease_id", "ALTER TABLE pending_posts ADD COLUMN lease_id TEXT"),
            (
                "lease_expires_at",
                "ALTER TABLE pending_posts ADD COLUMN lease_expires_at REAL",
            ),
        ]
        for col_name, ddl in migrations:
            if col_name not in columns:
                self.db.execute(ddl)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS outbox_meta ("
            "world_id TEXT PRIMARY KEY, "
            "active_timeline_epoch INTEGER NOT NULL DEFAULT 0, "
            "prefix_seq INTEGER NOT NULL DEFAULT 0, "
            "prefix_digest TEXT NOT NULL DEFAULT '', "
            "outbox_paused TEXT, "
            "restoring INTEGER NOT NULL DEFAULT 0)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS delivery_audit_log ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "recorded_at REAL NOT NULL, "
            "slug TEXT NOT NULL, "
            "timeline_epoch INTEGER NOT NULL, "
            "lease_id TEXT, "
            "event TEXT NOT NULL, "
            "detail TEXT)"
        )
        self.db.commit()

    def close(self):
        with self._gate_lock:
            self.db.close()

    # ── Meta / Epoch / Divergence Atomic Gate ───────────────────────────
    def get_world_meta(self, world_id: str) -> Optional[Dict]:
        with self._gate_lock:
            row = self.db.execute(
                "SELECT world_id, active_timeline_epoch, prefix_seq, prefix_digest, "
                "outbox_paused, restoring FROM outbox_meta WHERE world_id=?",
                (world_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "world_id": row[0],
                "active_timeline_epoch": row[1],
                "prefix_seq": row[2],
                "prefix_digest": row[3],
                "outbox_paused": row[4],
                "restoring": bool(row[5]),
            }

    def delivery_audit_entries(self, slug: Optional[str] = None) -> List[Dict]:
        with self._gate_lock:
            if slug is None:
                rows = self.db.execute(
                    "SELECT recorded_at, slug, timeline_epoch, lease_id, event, detail "
                    "FROM delivery_audit_log ORDER BY id ASC"
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT recorded_at, slug, timeline_epoch, lease_id, event, detail "
                    "FROM delivery_audit_log WHERE slug=? ORDER BY id ASC",
                    (slug,),
                ).fetchall()
            return [
                {
                    "recorded_at": r[0],
                    "slug": r[1],
                    "timeline_epoch": r[2],
                    "lease_id": r[3],
                    "event": r[4],
                    "detail": r[5],
                }
                for r in rows
            ]

    def _log_audit_locked(
        self,
        slug: str,
        timeline_epoch: int,
        lease_id: Optional[str],
        event: str,
        detail: str,
        *,
        now: Optional[float] = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        self.db.execute(
            "INSERT INTO delivery_audit_log(recorded_at, slug, timeline_epoch, lease_id, event, detail) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (ts, slug, timeline_epoch, lease_id, event, detail),
        )

    @staticmethod
    def _require_durable_handle(handle: DurableSnapshotHandle) -> None:
        if not isinstance(handle, DurableSnapshotHandle):
            raise DeliveryError("出站需要有效的 DurableSnapshotHandle")
        if not (handle.durable is True and handle.directory_synced is True and handle.history_synced is True):
            raise DeliveryError("快照未满足 durable=True 且 directory_synced=True，禁止出站")

    def _trigger_divergence_locked(
        self, world_id: str, reason: str, *, now: Optional[float] = None
    ) -> int:
        """Increment active_timeline_epoch, pause outbox, and supersede old-epoch rows."""
        row = self.db.execute(
            "SELECT active_timeline_epoch FROM outbox_meta WHERE world_id=?",
            (world_id,),
        ).fetchone()
        old_epoch = row[0] if row is not None else 0
        new_epoch = old_epoch + 1
        self.db.execute(
            "UPDATE outbox_meta SET active_timeline_epoch=?, outbox_paused='history_diverged' "
            "WHERE world_id=?",
            (new_epoch, world_id),
        )
        # Keep old `sent` rows intact in operational history, marked superseded_by_rollback.
        self.db.execute(
            "UPDATE pending_posts SET epoch_status='superseded_by_rollback' "
            "WHERE world_id=? AND timeline_epoch <= ?",
            (world_id, old_epoch),
        )
        # Mark all unsent old-epoch rows superseded_by_rollback so they can never be dispatched.
        self.db.execute(
            "UPDATE pending_posts SET state='superseded_by_rollback', lease_id=NULL, lease_expires_at=NULL "
            "WHERE world_id=? AND timeline_epoch <= ? AND state NOT IN ('sent', 'vetoed_in_wp', 'blocked_parent_vetoed')",
            (world_id, old_epoch),
        )
        self._log_audit_locked(
            f"world:{world_id}",
            new_epoch,
            None,
            "history_diverged",
            reason,
            now=now,
        )
        return new_epoch

    def begin_restore(self, world_id: str) -> None:
        """Mark world as restoring under the atomic delivery gate (blocks concurrent dispatch)."""
        with self._gate_lock:
            with self.db:
                self.db.execute(
                    "INSERT OR IGNORE INTO outbox_meta(world_id, active_timeline_epoch, prefix_seq, prefix_digest, outbox_paused, restoring) "
                    "VALUES(?, 0, 0, '', NULL, 1)",
                    (world_id,),
                )
                self.db.execute(
                    "UPDATE outbox_meta SET restoring=1 WHERE world_id=?",
                    (world_id,),
                )

    def end_restore(
        self,
        world_id: str,
        *,
        handle: Optional[DurableSnapshotHandle] = None,
        events: Optional[Sequence] = None,
    ) -> Dict:
        """Finish restore under the atomic gate, checking prefix continuity if handle provided."""
        with self._gate_lock:
            with self.db:
                self.db.execute(
                    "UPDATE outbox_meta SET restoring=0 WHERE world_id=?",
                    (world_id,),
                )
            if handle is not None:
                self._sync_handle_locked(handle, events=events)
            return self.get_world_meta(world_id)

    def _verify_and_sync_prefix_locked(
        self,
        handle: DurableSnapshotHandle,
        events: Optional[Sequence] = None,
        *,
        allow_advance: bool = True,
    ) -> Tuple[int, Optional[str]]:
        """Verify prefix consistency against outbox_meta; trigger divergence pause on mismatch."""
        self._require_durable_handle(handle)
        world_id = handle.world_id
        row = self.db.execute(
            "SELECT active_timeline_epoch, prefix_seq, prefix_digest, outbox_paused, restoring "
            "FROM outbox_meta WHERE world_id=?",
            (world_id,),
        ).fetchone()
        if row is None:
            self.db.execute(
                "INSERT INTO outbox_meta(world_id, active_timeline_epoch, prefix_seq, prefix_digest, outbox_paused, restoring) "
                "VALUES(?, 0, ?, ?, NULL, 0)",
                (world_id, handle.event_count, handle.prefix_digest),
            )
            return 0, None
        active_epoch, prefix_seq, prefix_digest, outbox_paused, restoring = row
        if restoring:
            raise DeliveryError("世界正在恢复中，禁止出站")
        if outbox_paused:
            raise DeliveryError(f"出站队列已暂停（{outbox_paused}），需维护者审阅后显式解冻")
        # Check rollback / prefix truncation.
        if handle.event_count < prefix_seq:
            self._trigger_divergence_locked(
                world_id,
                f"event_count regressed ({handle.event_count} < {prefix_seq})",
            )
            return active_epoch, "history_diverged"
        if prefix_seq > 0 and prefix_digest:
            if handle.event_count == prefix_seq:
                if handle.prefix_digest != prefix_digest:
                    self._trigger_divergence_locked(
                        world_id,
                        f"prefix_digest mismatch at seq={prefix_seq}",
                    )
                    return active_epoch, "history_diverged"
            else:
                if events is None:
                    raise DeliveryError("验证前进后的前缀一致性需要完整事件列表")
                if len(events) < handle.event_count:
                    raise DeliveryError("提供的事件列表短于耐久句柄 event_count")
                if compute_event_prefix_digest(events, handle.event_count) != handle.prefix_digest:
                    raise DeliveryError("耐久句柄 prefix_digest 与事件列表不匹配")
                actual_old_digest = compute_event_prefix_digest(events, prefix_seq)
                if actual_old_digest != prefix_digest:
                    self._trigger_divergence_locked(
                        world_id,
                        f"prefix_digest diverged at seq={prefix_seq}",
                    )
                    return active_epoch, "history_diverged"
        if allow_advance and handle.event_count >= prefix_seq:
            self.db.execute(
                "UPDATE outbox_meta SET prefix_seq=?, prefix_digest=? WHERE world_id=?",
                (handle.event_count, handle.prefix_digest, world_id),
            )
        return active_epoch, outbox_paused

    def _sync_handle_locked(
        self, handle: DurableSnapshotHandle, *, events: Optional[Sequence] = None
    ) -> int:
        with self.db:
            epoch, paused = self._verify_and_sync_prefix_locked(
                handle, events=events, allow_advance=True
            )
        if paused:
            raise DeliveryError(f"世界事件历史发生回滚分叉，出站已自动暂停（{paused}）")
        return epoch

    def sync_durable_handle(
        self, handle: DurableSnapshotHandle, *, events: Optional[Sequence] = None
    ) -> Dict:
        """Synchronize outbox prefix anchor with a verified durable handle under the atomic gate."""
        with self._gate_lock:
            self._sync_handle_locked(handle, events=events)
            return self.get_world_meta(handle.world_id)

    def resume_after_divergence(
        self,
        world_id: str,
        *,
        resolution: str,
        handle: DurableSnapshotHandle,
    ) -> Dict:
        """Explicitly unpause outbox after maintainer reviews divergence and re-anchor to new epoch."""
        if not isinstance(resolution, str) or not resolution.strip():
            raise SubmissionError("解冻分叉暂停必须记录非空 resolution")
        self._require_durable_handle(handle)
        if handle.world_id != world_id:
            raise SubmissionError("耐久句柄 world_id 不匹配")
        with self._gate_lock:
            with self.db:
                row = self.db.execute(
                    "SELECT active_timeline_epoch, outbox_paused, restoring "
                    "FROM outbox_meta WHERE world_id=?",
                    (world_id,),
                ).fetchone()
                if row is None:
                    raise SubmissionError("出站队列尚未登记该世界")
                active_epoch, outbox_paused, restoring = row
                if restoring:
                    raise DeliveryError("世界正在恢复中，无法解冻")
                if not outbox_paused:
                    raise SubmissionError("出站队列当前未处于暂停状态")
                self.db.execute(
                    "UPDATE outbox_meta SET outbox_paused=NULL, prefix_seq=?, prefix_digest=? "
                    "WHERE world_id=?",
                    (handle.event_count, handle.prefix_digest, world_id),
                )
                self._log_audit_locked(
                    f"world:{world_id}",
                    active_epoch,
                    None,
                    "divergence_resumed",
                    resolution.strip(),
                )
            return self.get_world_meta(world_id)

    # ── Enqueue ─────────────────────────────────────────────────────────
    def enqueue(
        self,
        post: PendingPost,
        audit: GenerationAudit,
        *,
        parent_slug: Optional[str] = None,
    ) -> str:
        self._require_audit(post, audit)
        envelope = json.dumps(
            {"post": post.to_envelope_dict(), "audit": audit.to_dict()},
            ensure_ascii=False,
            sort_keys=True,
        )
        with self._gate_lock:
            with self.db:
                meta_row = self.db.execute(
                    "SELECT active_timeline_epoch, outbox_paused, restoring "
                    "FROM outbox_meta WHERE world_id=?",
                    (post.world_id,),
                ).fetchone()
                if meta_row is not None:
                    active_epoch, outbox_paused, restoring = meta_row
                    if restoring:
                        raise DeliveryError("世界正在恢复中，禁止入队")
                    if outbox_paused:
                        raise DeliveryError(f"出站队列已暂停（{outbox_paused}），禁止入队")
                    if post.timeline_epoch != active_epoch:
                        raise SubmissionError(
                            f"投稿 timeline_epoch ({post.timeline_epoch}) 与当前纪元 ({active_epoch}) 不一致"
                        )
                self.db.execute(
                    "INSERT OR IGNORE INTO pending_posts("
                    "slug, envelope, state, world_id, timeline_epoch, post_id, parent_slug, epoch_status"
                    ") VALUES(?, ?, 'queued', ?, ?, ?, ?, 'active')",
                    (
                        post.slug,
                        envelope,
                        post.world_id,
                        post.timeline_epoch,
                        post.post_id,
                        parent_slug,
                    ),
                )
                row = self.db.execute(
                    "SELECT envelope FROM pending_posts WHERE slug=?", (post.slug,)
                ).fetchone()
                if row[0] != envelope:
                    raise SubmissionError("同一投稿来源不能替换正文或元数据")
        return post.slug

    def enqueue_from_durable_world(self, world) -> List[str]:
        """Scan a verified durable PersistentWorld snapshot and enqueue public Picshare posts/replies."""
        handle = world.durable_snapshot_handle()
        if handle is None:
            raise DeliveryError("世界当前没有可验证的耐久快照句柄（durable/directory_synced 未齐），禁止出站")
        state = world.state
        all_events = state.events.events()
        if len(all_events) < handle.event_count:
            raise DeliveryError("世界事件数量小于耐久句柄 event_count")
        durable_events = all_events[: handle.event_count]
        if compute_event_prefix_digest(durable_events, handle.event_count) != handle.prefix_digest:
            raise DeliveryError("耐久快照事件前缀摘要校验失败")

        # Index accepted ACTED records by resulting event_id for audit lookup.
        acted_by_event_id = {}
        for rec in state.agency_log.records():
            if rec.event_id is not None and rec.audit is not None:
                acted_by_event_id[rec.event_id] = rec

        accounts = state.world_state.social_accounts if state.world_state is not None else {}

        with self._gate_lock:
            active_epoch = self._sync_handle_locked(handle, events=durable_events)
            # Build post_id -> slug map within active_epoch for reply parent linkage.
            post_slug_by_id: Dict[str, str] = {}
            enqueued: List[str] = []
            for event in durable_events:
                if event.type not in (EventType.PICSHARE_POSTED, EventType.PICSHARE_REPLIED):
                    continue
                rec = acted_by_event_id.get(event.event_id)
                if rec is None or rec.audit is None:
                    raise SubmissionError(
                        f"Picshare 事件 '{event.event_id}' 缺少持久化 ACTED 审计凭据"
                    )
                audit = rec.audit
                account_id = event.payload["account_id"]
                account = accounts.get(account_id)
                if account is None:
                    raise SubmissionError(f"Picshare 账号 '{account_id}' 不存在")
                post_id = event.payload["post_id"]
                text = event.payload["text"]
                title = event.payload.get("title") or text[:40]
                is_reply = event.type is EventType.PICSHARE_REPLIED
                parent_post_id = event.payload.get("reply_to_post_id") if is_reply else None
                parent_slug = post_slug_by_id.get(parent_post_id) if parent_post_id else None
                if is_reply and parent_slug is None:
                    # Parent may already exist in outbox for this epoch.
                    prow = self.db.execute(
                        "SELECT slug FROM pending_posts WHERE world_id=? AND timeline_epoch=? AND post_id=?",
                        (handle.world_id, active_epoch, parent_post_id),
                    ).fetchone()
                    if prow is not None:
                        parent_slug = prow[0]
                post = PendingPost(
                    world_id=handle.world_id,
                    source_id=rec.proposal_id,
                    session_id=handle.session_id,
                    character_id=event.actor_id,
                    title=title,
                    content=text,
                    drift_score=audit.drift_score,
                    router_confidence=audit.confidence,
                    timeline_epoch=active_epoch,
                    post_id=post_id,
                    source_event_id=event.event_id,
                    action_id=rec.action_id.value,
                    target_id=rec.target_id,
                    account_id=account.account_id,
                    account_handle=account.display_handle,
                    identity_link=account.identity_link,
                    unit_id=account.unit_id,
                    in_reply_to=parent_slug or parent_post_id,
                    interaction_type="picshare_reply" if is_reply else "picshare_post",
                )
                slug = self.enqueue(post, audit, parent_slug=parent_slug)
                post_slug_by_id[post_id] = slug
                enqueued.append(slug)
            return enqueued

    @staticmethod
    def _require_audit(post: PendingPost, audit: GenerationAudit) -> None:
        if not isinstance(audit, GenerationAudit) or not audit.accepted:
            raise SubmissionError("投稿缺少已接受的 Router 审核凭据")
        if (
            audit.proposal_id != post.source_id
            or audit.character_id != post.character_id
            or audit.drift_score != post.drift_score
            or audit.confidence != post.router_confidence
        ):
            raise SubmissionError("Router 审核凭据与投稿来源或分数不匹配")
        audit_payload = dict(audit.payload)
        if post.action_id in ("picshare.post", "picshare.reply"):
            if audit.action_id != post.action_id or audit.target_id != post.target_id:
                raise SubmissionError("Router 审核凭据与 Picshare 动作或目标不匹配")
            if audit_payload.get("text") != post.content:
                raise SubmissionError("Router 审核凭据正文与投稿内容不匹配")
            if "title" in audit_payload and audit_payload["title"] != post.title:
                raise SubmissionError("Router 审核凭据标题与投稿标题不匹配")
            if post.action_id == "picshare.reply":
                reply_to_post_id, acct_id = decode_reply_target(post.target_id)
                if post.account_id is not None and post.account_id != acct_id:
                    raise SubmissionError("回复目标账号与投稿 account_id 不匹配")
                if not reply_to_post_id:
                    raise SubmissionError("回复目标缺少父帖 ID")
            elif post.action_id == "picshare.post":
                if post.account_id is not None and post.account_id != post.target_id:
                    raise SubmissionError("发帖目标账号与投稿 account_id 不匹配")
        else:
            if audit_payload != {"text": post.content, "title": post.title}:
                raise SubmissionError("Router 审核凭据与投稿来源或正文不匹配")

    # ── Dispatch with Atomic Gate, Parent Check & Conditional CAS Lease ─
    def dispatch(
        self,
        slug: str,
        client: WordPressPendingPosts,
        *,
        handle: Optional[DurableSnapshotHandle] = None,
        events: Optional[Sequence] = None,
        now: Optional[float] = None,
        lease_ttl: float = DEFAULT_LEASE_TTL_SECONDS,
    ) -> Optional[int]:
        ts = time.time() if now is None else float(now)

        # Phase 1: Gate & read check (before network write).
        with self._gate_lock:
            row = self.db.execute(
                "SELECT envelope, state, wp_post_id, world_id, timeline_epoch, "
                "parent_slug, epoch_status, lease_id, lease_expires_at "
                "FROM pending_posts WHERE slug=?",
                (slug,),
            ).fetchone()
            if row is None:
                raise SubmissionError("出站队列里没有这份投稿")
            (
                envelope,
                state,
                wp_post_id,
                world_id,
                row_epoch,
                parent_slug,
                epoch_status,
                lease_id,
                lease_expires_at,
            ) = row

            if state == "sent":
                return wp_post_id
            if state == "vetoed_in_wp":
                raise DeliveryError("这份投稿已在 WordPress 被否决（vetoed_in_wp）")
            if state == "blocked_parent_vetoed":
                raise DeliveryError("父帖已被否决，子回复永久拦截（blocked_parent_vetoed）")
            if state == "superseded_by_rollback" or epoch_status == "superseded_by_rollback":
                raise DeliveryError("这份投稿所属时间线纪元已被回滚取代（superseded_by_rollback）")
            if state == "blocked":
                raise DeliveryError("这份投稿已经被 WordPress 明确拒绝")

            decoded = json.loads(envelope)
            post = PendingPost(**decoded["post"])
            audit = GenerationAudit.from_dict(decoded["audit"])
            self._require_audit(post, audit)
            target_world_id = world_id or post.world_id

            # If world is tracked in outbox_meta or handle is passed, enforce full durable gate.
            meta_row = self.db.execute(
                "SELECT active_timeline_epoch, outbox_paused, restoring "
                "FROM outbox_meta WHERE world_id=?",
                (target_world_id,),
            ).fetchone()
            if meta_row is not None or handle is not None:
                if handle is None:
                    raise DeliveryError("受纪元门控保护的世界出站必须提供 DurableSnapshotHandle")
                if handle.world_id != target_world_id:
                    raise DeliveryError("耐久句柄 world_id 与投稿不匹配")
                with self.db:
                    active_epoch, paused = self._verify_and_sync_prefix_locked(
                        handle, events=events, allow_advance=False
                    )
                if paused:
                    raise DeliveryError(f"世界事件历史发生回滚分叉，出站已自动暂停（{paused}）")
                if row_epoch != active_epoch:
                    raise DeliveryError(
                        f"投稿纪元 ({row_epoch}) 落后于当前纪元 ({active_epoch})，拒绝投递"
                    )

            # Check active lease if in_flight.
            if state == "in_flight":
                if lease_expires_at is not None and lease_expires_at > ts:
                    raise DeliveryUncertain("另一投递者持有有效租约；请等待或先对账")
                # Lease expired -> transition to uncertain before reconciling.
                with self.db:
                    self.db.execute(
                        "UPDATE pending_posts SET state='uncertain', lease_id=NULL, lease_expires_at=NULL "
                        "WHERE slug=? AND state='in_flight' AND lease_id=? AND timeline_epoch=?",
                        (slug, lease_id, row_epoch),
                    )
                state = "uncertain"

            # Parent post check for replies (WORLD-3 S3 §8.2).
            parent_remote_check_id = None
            if parent_slug is not None:
                prow = self.db.execute(
                    "SELECT state, wp_post_id, timeline_epoch FROM pending_posts WHERE slug=?",
                    (parent_slug,),
                ).fetchone()
                if prow is None:
                    return None
                p_state, p_wp_id, p_epoch = prow
                if p_state == "vetoed_in_wp":
                    with self.db:
                        self.db.execute(
                            "UPDATE pending_posts SET state='blocked_parent_vetoed' "
                            "WHERE slug=? AND state='queued' AND timeline_epoch=?",
                            (slug, row_epoch),
                        )
                    raise DeliveryError("父帖已被否决，子回复永久拦截（blocked_parent_vetoed）")
                if p_state != "sent" or p_wp_id is None:
                    # Parent is queued/in_flight/uncertain/blocked -> keep reply queued.
                    return None
                parent_remote_check_id = (p_wp_id, p_epoch)

        # Lightweight remote parent status re-check outside lock.
        if parent_remote_check_id is not None:
            p_wp_id, p_epoch = parent_remote_check_id
            remote_parent_status = client.get_post_status(p_wp_id)
            if remote_parent_status == "trash":
                with self._gate_lock:
                    with self.db:
                        self.db.execute(
                            "UPDATE pending_posts SET state='vetoed_in_wp' "
                            "WHERE slug=? AND timeline_epoch=?",
                            (parent_slug, p_epoch),
                        )
                        self.db.execute(
                            "UPDATE pending_posts SET state='blocked_parent_vetoed' "
                            "WHERE slug=? AND state='queued' AND timeline_epoch=?",
                            (slug, row_epoch),
                        )
                raise DeliveryError("父帖在 WordPress 已被移入回收站，子回复永久拦截（blocked_parent_vetoed）")
            if remote_parent_status not in ("pending", "publish"):
                # e.g., parent reverted to draft -> keep reply queued and wait.
                return None

        # Reconcile uncertain row (never auto-POST).
        if state == "uncertain":
            found = client.reconcile_status(post)
            if found is None:
                raise DeliveryUncertain("尚未找到可能已提交的文章；不会自动重发")
            err_msg = None
            with self._gate_lock:
                with self.db:
                    if found.status == "trash":
                        updated = self.db.execute(
                            "UPDATE pending_posts SET state='vetoed_in_wp', wp_post_id=? "
                            "WHERE slug=? AND state='uncertain' AND timeline_epoch=? AND epoch_status='active'",
                            (found.wp_post_id, slug, row_epoch),
                        ).rowcount
                        if updated == 0:
                            self._log_audit_locked(
                                slug,
                                row_epoch,
                                None,
                                "late_reconcile_ignored",
                                f"status=trash wp_post_id={found.wp_post_id}",
                                now=ts,
                            )
                        err_msg = "投稿在 WordPress 已被移入回收站（vetoed_in_wp）"
                    else:
                        updated = self.db.execute(
                            "UPDATE pending_posts SET state='sent', wp_post_id=? "
                            "WHERE slug=? AND state='uncertain' AND timeline_epoch=? AND epoch_status='active'",
                            (found.wp_post_id, slug, row_epoch),
                        ).rowcount
                        if updated == 0:
                            self._log_audit_locked(
                                slug,
                                row_epoch,
                                None,
                                "late_reconcile_ignored",
                                f"status={found.status} wp_post_id={found.wp_post_id}",
                                now=ts,
                            )
                            err_msg = "投稿纪元或状态已变更，晚到对账回执仅记审计"
            if err_msg is not None:
                raise DeliveryError(err_msg)
            return found.wp_post_id

        # Queued path: reconcile before write boundary.
        found = client.reconcile_status(post)
        if found is not None:
            err_msg = None
            with self._gate_lock:
                with self.db:
                    if found.status == "trash":
                        self.db.execute(
                            "UPDATE pending_posts SET state='vetoed_in_wp', wp_post_id=? "
                            "WHERE slug=? AND state='queued' AND timeline_epoch=? AND epoch_status='active'",
                            (found.wp_post_id, slug, row_epoch),
                        )
                        err_msg = "投稿在 WordPress 已被移入回收站（vetoed_in_wp）"
                    else:
                        updated = self.db.execute(
                            "UPDATE pending_posts SET state='sent', wp_post_id=? "
                            "WHERE slug=? AND state='queued' AND timeline_epoch=? AND epoch_status='active'",
                            (found.wp_post_id, slug, row_epoch),
                        ).rowcount
                        if updated == 0:
                            self._log_audit_locked(
                                slug,
                                row_epoch,
                                None,
                                "late_reconcile_ignored",
                                f"status={found.status} wp_post_id={found.wp_post_id}",
                                now=ts,
                            )
                            err_msg = "投稿纪元或状态已变更，晚到对账回执仅记审计"
            if err_msg is not None:
                raise DeliveryError(err_msg)
            return found.wp_post_id

        category_id = client._category(post)

        # Phase 2: Atomic claim under gate with lease_id + lease_expires_at (re-verify gate!).
        new_lease_id = uuid.uuid4().hex
        new_lease_expires = ts + float(lease_ttl)
        gate_err = None
        claimed = 0
        with self._gate_lock:
            with self.db:
                if meta_row is not None or handle is not None:
                    active_epoch, paused = self._verify_and_sync_prefix_locked(
                        handle, events=events, allow_advance=False
                    )
                    if paused:
                        gate_err = f"世界事件历史发生回滚分叉，出站已自动暂停（{paused}）"
                    elif row_epoch != active_epoch:
                        gate_err = "领取前检测到纪元分叉，拒绝投递"
                if gate_err is None:
                    claimed = self.db.execute(
                        "UPDATE pending_posts SET state='in_flight', lease_id=?, lease_expires_at=? "
                        "WHERE slug=? AND state='queued' AND timeline_epoch=? AND epoch_status='active'",
                        (new_lease_id, new_lease_expires, slug, row_epoch),
                    ).rowcount
        if gate_err is not None:
            raise DeliveryError(gate_err)
        if claimed != 1:
            raise DeliveryUncertain("另一投递者已领取这份投稿；请先对账")

        # Phase 3: Network POST outside lock, followed by conditional CAS state transitions.
        try:
            created_id = client.create_pending(post, category_id)
        except DeliveryRejected:
            rec = client.reconcile_status(post)
            reject_outcome = None
            with self._gate_lock:
                with self.db:
                    if rec is None:
                        updated = self.db.execute(
                            "UPDATE pending_posts SET state='blocked', lease_id=NULL, lease_expires_at=NULL "
                            "WHERE slug=? AND lease_id=? AND state='in_flight' AND timeline_epoch=?",
                            (slug, new_lease_id, row_epoch),
                        ).rowcount
                        if updated == 0:
                            self._log_audit_locked(
                                slug,
                                row_epoch,
                                new_lease_id,
                                "late_reject_ignored",
                                "CAS rejected blocked transition",
                                now=ts,
                            )
                        reject_outcome = "reraise"
                    elif rec.status == "trash":
                        updated = self.db.execute(
                            "UPDATE pending_posts SET state='vetoed_in_wp', wp_post_id=?, lease_id=NULL, lease_expires_at=NULL "
                            "WHERE slug=? AND lease_id=? AND state='in_flight' AND timeline_epoch=?",
                            (rec.wp_post_id, slug, new_lease_id, row_epoch),
                        ).rowcount
                        if updated == 0:
                            self._log_audit_locked(
                                slug,
                                row_epoch,
                                new_lease_id,
                                "late_veto_ignored",
                                f"wp_post_id={rec.wp_post_id}",
                                now=ts,
                            )
                        reject_outcome = "vetoed"
                    else:
                        updated = self.db.execute(
                            "UPDATE pending_posts SET state='sent', wp_post_id=?, lease_id=NULL, lease_expires_at=NULL "
                            "WHERE slug=? AND lease_id=? AND state='in_flight' AND timeline_epoch=?",
                            (rec.wp_post_id, slug, new_lease_id, row_epoch),
                        ).rowcount
                        if updated == 0:
                            self._log_audit_locked(
                                slug,
                                row_epoch,
                                new_lease_id,
                                "late_receipt_ignored",
                                f"reconciled wp_post_id={rec.wp_post_id}",
                                now=ts,
                            )
                            reject_outcome = "late"
            if reject_outcome == "reraise":
                raise
            if reject_outcome == "vetoed":
                raise DeliveryError("投稿在 WordPress 已被移入回收站（vetoed_in_wp）")
            if reject_outcome == "late":
                raise DeliveryError("旧纪元/失效租约的晚到回执仅落审计表")
            return rec.wp_post_id
        except DeliveryUncertain:
            with self._gate_lock:
                with self.db:
                    updated = self.db.execute(
                        "UPDATE pending_posts SET state='uncertain', lease_id=NULL, lease_expires_at=NULL "
                        "WHERE slug=? AND lease_id=? AND state='in_flight' AND timeline_epoch=?",
                        (slug, new_lease_id, row_epoch),
                    ).rowcount
                    if updated == 0:
                        self._log_audit_locked(
                            slug,
                            row_epoch,
                            new_lease_id,
                            "late_uncertain_ignored",
                            "CAS rejected uncertain transition",
                            now=ts,
                        )
            raise

        # Successful POST -> conditional CAS commit to `sent`.
        late_commit = False
        with self._gate_lock:
            with self.db:
                updated = self.db.execute(
                    "UPDATE pending_posts SET state='sent', wp_post_id=?, lease_id=NULL, lease_expires_at=NULL "
                    "WHERE slug=? AND lease_id=? AND state='in_flight' AND timeline_epoch=?",
                    (created_id, slug, new_lease_id, row_epoch),
                ).rowcount
                if updated == 0:
                    self._log_audit_locked(
                        slug,
                        row_epoch,
                        new_lease_id,
                        "late_receipt_ignored",
                        f"created wp_post_id={created_id}",
                        now=ts,
                    )
                    late_commit = True
        if late_commit:
            raise DeliveryError("旧纪元/失效租约的晚到成功回执仅落审计表，未覆盖新状态")
        return created_id

    def release_for_retry(
        self,
        slug: str,
        client: WordPressPendingPosts,
        *,
        resolution: str,
        now: Optional[float] = None,
    ) -> Optional[int]:
        """Requeue an unresolved write only after lease expiry, reconciliation, and F10 dual gate."""
        if not isinstance(resolution, str) or not resolution.strip():
            raise SubmissionError("人工重试必须记录非空 resolution")
        ts = time.time() if now is None else float(now)

        with self._gate_lock:
            row = self.db.execute(
                "SELECT envelope, state, timeline_epoch, epoch_status, lease_id, lease_expires_at "
                "FROM pending_posts WHERE slug=?",
                (slug,),
            ).fetchone()
            if row is None:
                raise SubmissionError("出站队列里没有这份投稿")
            envelope, state, row_epoch, epoch_status, lease_id, lease_expires_at = row
            if epoch_status == "superseded_by_rollback" or state == "superseded_by_rollback":
                raise SubmissionError("已被回滚取代的旧纪元投稿禁止解除重试")
            if state == "in_flight":
                if lease_expires_at is not None and lease_expires_at > ts:
                    raise DeliveryUncertain("租约仍有效，禁止提前解除重试")
                with self.db:
                    self.db.execute(
                        "UPDATE pending_posts SET state='uncertain', lease_id=NULL, lease_expires_at=NULL "
                        "WHERE slug=? AND lease_id=? AND state='in_flight' AND timeline_epoch=?",
                        (slug, lease_id, row_epoch),
                    )
                state = "uncertain"
            if state not in ("blocked", "uncertain"):
                raise SubmissionError("只有 blocked 或 uncertain 投稿能人工解除")
            decoded = json.loads(envelope)
            post = PendingPost(**decoded["post"])

        found = client.reconcile_status(post)
        vetoed = False
        with self._gate_lock:
            with self.db:
                if found is not None:
                    if found.status == "trash":
                        self.db.execute(
                            "UPDATE pending_posts SET state='vetoed_in_wp', wp_post_id=?, resolution=? "
                            "WHERE slug=? AND state=? AND timeline_epoch=? AND epoch_status='active'",
                            (found.wp_post_id, resolution.strip(), slug, state, row_epoch),
                        )
                        vetoed = True
                    else:
                        self.db.execute(
                            "UPDATE pending_posts SET state='sent', wp_post_id=?, resolution=? "
                            "WHERE slug=? AND state=? AND timeline_epoch=? AND epoch_status='active'",
                            (found.wp_post_id, resolution.strip(), slug, state, row_epoch),
                        )
                        return found.wp_post_id
        if vetoed:
            raise DeliveryError("投稿在 WordPress 已被移入回收站（vetoed_in_wp）")

        with self._gate_lock:
            # F10 dual gate for releasing `uncertain` back to `queued` (WORLD-3 S3 §8.2):
            # Requires BOTH remote `pns_atomic_idempotency: true` AND ops verification env var.
            if state == "uncertain":
                if not (
                    getattr(client, "atomic_idempotency_declared", False) is True
                    and _atomic_idempotency_verified_by_ops()
                ):
                    raise DeliveryUncertain(
                        "禁止释放 uncertain 回队：必须同时满足站端声明 pns_atomic_idempotency=true "
                        f"且运维开关 {ATOMIC_IDEMPOTENCY_VERIFIED_ENV}=true"
                    )
            with self.db:
                updated = self.db.execute(
                    "UPDATE pending_posts SET state='queued', resolution=? "
                    "WHERE slug=? AND state=? AND timeline_epoch=? AND epoch_status='active'",
                    (resolution.strip(), slug, state, row_epoch),
                ).rowcount
            if updated != 1:
                raise DeliveryError("投稿状态或纪元已变化，未能解除重试")
        return None
