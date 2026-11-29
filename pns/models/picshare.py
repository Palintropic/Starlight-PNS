# pns/models/picshare.py — Picshare 纯文字异步动态的领域模型与确定性时间线
#
# 本模块只包含纯数据模型、编解码与确定性计算，不依赖 runtime。
# 所有不变量与 WORLD_3_PICSHARE_ST1_DESIGN.md（v6）一一对应：
#
#   1. 公开帖子 ID 严格为 8 位不透明序号 `ps_00000001` .. `ps_99999999`，
#      不编码 actor_id、时间戳或内部 event_id。
#   2. 匿名账号（pseudonymous）全链路不泄漏实名或 actor_id；浏览快照与
#      互动摘要严格走白名单投影。
#   3. 终身总赞数 like_count（展示与排序）与 24h 窗内可通知赞数
#      notifiable_like_count（作者通知）严格分离；已入池未交付互动跨 24h 窗
#      持续保留直到送达，仅对已交付去重表在严格超过 48 模拟小时后修剪。
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import re
from typing import Dict, Iterable, List, Mapping, Optional, Set, Tuple


class PicshareError(ValueError):
    """Picshare 模型、编解码或状态不合法。"""


MAX_PICSHARE_POST_SEQ = 99_999_999
PICSHARE_POST_ID_RE = re.compile(r"^ps_[0-9]{8}$")
SOCIAL_ACCOUNT_ID_RE = re.compile(r"^[a-z0-9_]+$")
PICSHARE_REPLY_PAIR_RE = re.compile(r"^(ps_[0-9]{8})@([a-z0-9_]+)$")

PICSHARE_IDENTITY_LINKS = frozenset({"public_self", "pseudonymous", "unit_official"})
PICSHARE_VISIBILITIES = frozenset({"public"})

DEFAULT_BROWSE_COOLDOWN = timedelta(minutes=60)
DEFAULT_POST_COOLDOWN = timedelta(minutes=120)
DEFAULT_REPLY_COOLDOWN = timedelta(minutes=30)

PICSHARE_MAIN_FEED_WINDOW = timedelta(hours=24)
PICSHARE_INTERACTION_WINDOW = timedelta(hours=24)
# 严格超过 48 模拟小时才修剪（now - seen_at > 48h）；<= 48h 含边界保留。
PICSHARE_SEEN_RETENTION = timedelta(hours=48)

PICSHARE_FEED_PRIORITY_LIMIT = 3
PICSHARE_FEED_DISCOVERY_LIMIT = 2
PICSHARE_OWN_UPDATES_REPLIES_LIMIT = 3

SEEN_POST_SNAPSHOT_KEYS = frozenset(
    {
        "post_id",
        "post_seq",
        "account_id",
        "display_handle",
        "text",
        "posted_at",
        "reply_to_post_id",
        "like_count",
        "reply_count",
    }
)
OWN_UPDATE_KEYS = frozenset({"post_id", "new_likes", "new_replies"})
OWN_REPLY_SNAPSHOT_KEYS = frozenset(
    {
        "post_id",
        "post_seq",
        "account_id",
        "display_handle",
        "text",
        "posted_at",
    }
)


def validate_social_account_id(account_id: str) -> str:
    if not isinstance(account_id, str) or not SOCIAL_ACCOUNT_ID_RE.fullmatch(account_id):
        raise PicshareError(
            f"account_id 必须匹配 ^[a-z0-9_]+$（不含 '@'），收到 {account_id!r}"
        )
    return account_id


def validate_picshare_post_id(post_id: str) -> str:
    if not isinstance(post_id, str) or not PICSHARE_POST_ID_RE.fullmatch(post_id):
        raise PicshareError(
            f"post_id 必须匹配 ^ps_[0-9]{{8}}$，收到 {post_id!r}"
        )
    seq = int(post_id[3:])
    if seq < 1 or seq > MAX_PICSHARE_POST_SEQ:
        raise PicshareError(f"post_id 序号超出范围 [1, {MAX_PICSHARE_POST_SEQ}]: {post_id!r}")
    return post_id


def format_picshare_post_id(post_seq: int) -> str:
    if isinstance(post_seq, bool) or not isinstance(post_seq, int):
        raise PicshareError(f"post_seq 必须是整数，收到 {post_seq!r}")
    if post_seq < 1 or post_seq > MAX_PICSHARE_POST_SEQ:
        raise PicshareError(
            f"post_seq 必须在 [1, {MAX_PICSHARE_POST_SEQ}] 范围内，收到 {post_seq}"
        )
    return f"ps_{post_seq:08d}"


def encode_reply_target(post_id: str, account_id: str) -> str:
    """单一来源的回复目标编码：ps_00000001@acct_mizuki_main。"""
    validate_picshare_post_id(post_id)
    validate_social_account_id(account_id)
    return f"{post_id}@{account_id}"


def decode_reply_target(target_id: str) -> Tuple[str, str]:
    """单一来源的回复目标解码：返回 (reply_to_post_id, account_id)。"""
    if not isinstance(target_id, str):
        raise PicshareError(f"回复目标必须是字符串，收到 {target_id!r}")
    match = PICSHARE_REPLY_PAIR_RE.fullmatch(target_id)
    if match is None:
        raise PicshareError(
            f"回复目标必须匹配 ^ps_[0-9]{{8}}@[a-z0-9_]+$，收到 {target_id!r}"
        )
    post_id, account_id = match.group(1), match.group(2)
    validate_picshare_post_id(post_id)
    validate_social_account_id(account_id)
    return post_id, account_id


@dataclass(frozen=True)
class SocialAccount:
    """世界内静态注册的 Picshare 账号。"""

    account_id: str
    display_handle: str
    identity_link: str
    visibility: str = "public"
    unit_id: Optional[str] = None

    def __post_init__(self) -> None:
        validate_social_account_id(self.account_id)
        if not isinstance(self.display_handle, str) or not self.display_handle.strip():
            raise PicshareError("display_handle 必须是非空字符串")
        if self.identity_link not in PICSHARE_IDENTITY_LINKS:
            raise PicshareError(
                f"identity_link 必须是 {sorted(PICSHARE_IDENTITY_LINKS)} 之一，"
                f"收到 {self.identity_link!r}"
            )
        if self.visibility not in PICSHARE_VISIBILITIES:
            raise PicshareError(
                f"visibility 第一版固定为 'public'，收到 {self.visibility!r}"
            )
        if self.identity_link == "unit_official":
            if not isinstance(self.unit_id, str) or not self.unit_id.strip():
                raise PicshareError("unit_official 账号必须声明非空 unit_id")
        else:
            if self.unit_id is not None:
                raise PicshareError(
                    f"{self.identity_link} 账号不该声明 unit_id: {self.unit_id!r}"
                )

    def to_dict(self) -> Dict:
        return {
            "account_id": self.account_id,
            "display_handle": self.display_handle,
            "identity_link": self.identity_link,
            "visibility": self.visibility,
            "unit_id": self.unit_id,
        }

    @classmethod
    def from_dict(cls, payload: Mapping) -> "SocialAccount":
        if not isinstance(payload, Mapping):
            raise PicshareError("SocialAccount 必须是字典")
        for required in ("account_id", "display_handle", "identity_link"):
            if required not in payload:
                raise PicshareError(f"SocialAccount 缺少必填字段: {required}")
        return cls(
            account_id=payload["account_id"],
            display_handle=payload["display_handle"],
            identity_link=payload["identity_link"],
            visibility=payload.get("visibility", "public"),
            unit_id=payload.get("unit_id"),
        )


@dataclass(frozen=True)
class PicsharePost:
    """一条已提交的 Picshare 主帖或回复。

    author_character_id 与 source_event_id 仅用于系统侧因果/溯源，
    绝不进入任何公开快照、浏览观察或模型投影。
    """

    post_id: str
    post_seq: int
    account_id: str
    author_character_id: str
    source_event_id: str
    text: str
    created_at: datetime
    reply_to_post_id: Optional[str] = None
    title: Optional[str] = None
    like_count: int = 0
    notifiable_like_count: int = 0
    reply_count: int = 0

    def __post_init__(self) -> None:
        expected_id = format_picshare_post_id(self.post_seq)
        if self.post_id != expected_id:
            raise PicshareError(
                f"post_id {self.post_id!r} 与 post_seq {self.post_seq} 不一致（期望 {expected_id!r}）"
            )
        validate_social_account_id(self.account_id)
        if not isinstance(self.author_character_id, str) or not self.author_character_id:
            raise PicshareError("author_character_id 必须是非空字符串")
        if not isinstance(self.source_event_id, str) or not self.source_event_id:
            raise PicshareError("source_event_id 必须是非空字符串")
        if not isinstance(self.text, str) or not self.text.strip():
            raise PicshareError("text 必须是非空字符串")
        if not isinstance(self.created_at, datetime):
            raise PicshareError("created_at 必须是 datetime")
        if self.reply_to_post_id is not None:
            validate_picshare_post_id(self.reply_to_post_id)
            if self.reply_to_post_id == self.post_id:
                raise PicshareError("帖子不能回复自己")
        if self.title is not None and (not isinstance(self.title, str) or not self.title.strip()):
            raise PicshareError("title 若提供必须是非空字符串")
        for label, value in (
            ("like_count", self.like_count),
            ("notifiable_like_count", self.notifiable_like_count),
            ("reply_count", self.reply_count),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise PicshareError(f"{label} 必须是非负整数，收到 {value!r}")
        if self.notifiable_like_count > self.like_count:
            raise PicshareError(
                f"notifiable_like_count ({self.notifiable_like_count}) 不能大于 like_count ({self.like_count})"
            )

    def to_seen_snapshot(self, display_handle: str) -> Dict:
        """主时间线白名单快照：零 actor_id、零内部 event_id、零实名。"""
        return {
            "post_id": self.post_id,
            "post_seq": self.post_seq,
            "account_id": self.account_id,
            "display_handle": display_handle,
            "text": self.text,
            "posted_at": self.created_at.isoformat(),
            "reply_to_post_id": self.reply_to_post_id,
            "like_count": self.like_count,
            "reply_count": self.reply_count,
        }

    def to_own_reply_snapshot(self, display_handle: str) -> Dict:
        """own_updates 回复白名单快照：零 actor_id、零内部 event_id、零实名。"""
        return {
            "post_id": self.post_id,
            "post_seq": self.post_seq,
            "account_id": self.account_id,
            "display_handle": display_handle,
            "text": self.text,
            "posted_at": self.created_at.isoformat(),
        }

    def to_dict(self) -> Dict:
        return {
            "post_id": self.post_id,
            "post_seq": self.post_seq,
            "account_id": self.account_id,
            "author_character_id": self.author_character_id,
            "source_event_id": self.source_event_id,
            "text": self.text,
            "created_at": self.created_at.isoformat(),
            "reply_to_post_id": self.reply_to_post_id,
            "title": self.title,
            "like_count": self.like_count,
            "notifiable_like_count": self.notifiable_like_count,
            "reply_count": self.reply_count,
        }

    @classmethod
    def from_dict(cls, payload: Mapping) -> "PicsharePost":
        if not isinstance(payload, Mapping):
            raise PicshareError("PicsharePost 必须是字典")
        return cls(
            post_id=payload["post_id"],
            post_seq=payload["post_seq"],
            account_id=payload["account_id"],
            author_character_id=payload["author_character_id"],
            source_event_id=payload["source_event_id"],
            text=payload["text"],
            created_at=datetime.fromisoformat(payload["created_at"]),
            reply_to_post_id=payload.get("reply_to_post_id"),
            title=payload.get("title"),
            like_count=payload.get("like_count", 0),
            notifiable_like_count=payload.get("notifiable_like_count", 0),
            reply_count=payload.get("reply_count", 0),
        )


def strict_json_equal(left, right) -> bool:
    """严格 JSON 类型相等：拒绝 Python 中 True == 1、False == 0、0.0 == 0 的隐式等价。"""
    if type(left) is not type(right):
        return False
    if isinstance(left, Mapping):
        if len(left) != len(right) or set(left) != set(right):
            return False
        return all(strict_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, (list, tuple)):
        if len(left) != len(right):
            return False
        return all(strict_json_equal(a, b) for a, b in zip(left, right))
    return left == right


def _require_strict_int(value, label: str, *, error) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise error(f"{label} 必须是严格整数，收到 {type(value).__name__}: {value!r}")
    return value


def _require_strict_str(value, label: str, *, error) -> str:
    if not isinstance(value, str):
        raise error(f"{label} 必须是字符串，收到 {type(value).__name__}: {value!r}")
    return value


def validate_browse_payload_shape(seen_posts, own_updates, *, error=PicshareError) -> None:
    """强校验 picshare.browsed 的 payload 白名单、严格字段类型与非空约束。"""
    if not isinstance(seen_posts, (list, tuple)):
        raise error("picshare.browsed 的 payload.seen_posts 必须是列表")
    if not isinstance(own_updates, (list, tuple)):
        raise error("picshare.browsed 的 payload.own_updates 必须是列表")
    if not seen_posts and not own_updates:
        raise error("picshare.browsed 的 seen_posts 与 own_updates 不能同时为空")
    for idx, item in enumerate(seen_posts):
        if not isinstance(item, Mapping):
            raise error(f"seen_posts[{idx}] 必须是字典")
        if set(item) != SEEN_POST_SNAPSHOT_KEYS:
            raise error(
                f"seen_posts[{idx}] 键必须严格为 {sorted(SEEN_POST_SNAPSHOT_KEYS)}，"
                f"收到 {sorted(map(str, item))}"
            )
        _require_strict_str(item["post_id"], f"seen_posts[{idx}].post_id", error=error)
        _require_strict_int(item["post_seq"], f"seen_posts[{idx}].post_seq", error=error)
        _require_strict_str(item["account_id"], f"seen_posts[{idx}].account_id", error=error)
        _require_strict_str(item["display_handle"], f"seen_posts[{idx}].display_handle", error=error)
        _require_strict_str(item["text"], f"seen_posts[{idx}].text", error=error)
        _require_strict_str(item["posted_at"], f"seen_posts[{idx}].posted_at", error=error)
        if item["reply_to_post_id"] is not None:
            _require_strict_str(
                item["reply_to_post_id"], f"seen_posts[{idx}].reply_to_post_id", error=error
            )
        _require_strict_int(item["like_count"], f"seen_posts[{idx}].like_count", error=error)
        _require_strict_int(item["reply_count"], f"seen_posts[{idx}].reply_count", error=error)
    for idx, item in enumerate(own_updates):
        if not isinstance(item, Mapping):
            raise error(f"own_updates[{idx}] 必须是字典")
        if set(item) != OWN_UPDATE_KEYS:
            raise error(
                f"own_updates[{idx}] 键必须严格为 {sorted(OWN_UPDATE_KEYS)}，"
                f"收到 {sorted(map(str, item))}"
            )
        _require_strict_str(item["post_id"], f"own_updates[{idx}].post_id", error=error)
        new_likes = _require_strict_int(
            item["new_likes"], f"own_updates[{idx}].new_likes", error=error
        )
        if new_likes < 0:
            raise error(f"own_updates[{idx}].new_likes 必须是非负整数")
        replies = item["new_replies"]
        if not isinstance(replies, (list, tuple)):
            raise error(f"own_updates[{idx}].new_replies 必须是列表")
        if new_likes == 0 and not replies:
            raise error(f"own_updates[{idx}] 的 new_likes 与 new_replies 不能同时为空")
        for r_idx, reply in enumerate(replies):
            if not isinstance(reply, Mapping):
                raise error(f"own_updates[{idx}].new_replies[{r_idx}] 必须是字典")
            if set(reply) != OWN_REPLY_SNAPSHOT_KEYS:
                raise error(
                    f"own_updates[{idx}].new_replies[{r_idx}] 键必须严格为 "
                    f"{sorted(OWN_REPLY_SNAPSHOT_KEYS)}，收到 {sorted(map(str, reply))}"
                )
            _require_strict_str(
                reply["post_id"], f"own_updates[{idx}].new_replies[{r_idx}].post_id", error=error
            )
            _require_strict_int(
                reply["post_seq"], f"own_updates[{idx}].new_replies[{r_idx}].post_seq", error=error
            )
            _require_strict_str(
                reply["account_id"],
                f"own_updates[{idx}].new_replies[{r_idx}].account_id",
                error=error,
            )
            _require_strict_str(
                reply["display_handle"],
                f"own_updates[{idx}].new_replies[{r_idx}].display_handle",
                error=error,
            )
            _require_strict_str(
                reply["text"], f"own_updates[{idx}].new_replies[{r_idx}].text", error=error
            )
            _require_strict_str(
                reply["posted_at"],
                f"own_updates[{idx}].new_replies[{r_idx}].posted_at",
                error=error,
            )


@dataclass
class PicshareState:
    """WorldState 持有的 Picshare 可变权威状态。"""

    next_seq: int = 0
    posts: Dict[str, PicsharePost] = field(default_factory=dict)
    likes: Dict[str, Set[str]] = field(default_factory=dict)
    follows: Dict[str, Set[str]] = field(default_factory=dict)
    seen_post_ids: Dict[str, Dict[str, datetime]] = field(default_factory=dict)
    pending_own_replies: Dict[str, List[str]] = field(default_factory=dict)
    seen_own_reply_ids: Dict[str, Dict[str, datetime]] = field(default_factory=dict)
    last_seen_notifiable_like_count: Dict[str, Dict[str, int]] = field(default_factory=dict)
    last_browsed_at: Dict[str, datetime] = field(default_factory=dict)
    last_post_at: Dict[str, datetime] = field(default_factory=dict)
    last_reply_at: Dict[str, datetime] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.next_seq, bool) or not isinstance(self.next_seq, int):
            raise PicshareError("next_seq 必须是整数")
        if self.next_seq < 0 or self.next_seq > MAX_PICSHARE_POST_SEQ:
            raise PicshareError(
                f"next_seq 必须在 [0, {MAX_PICSHARE_POST_SEQ}] 范围内，收到 {self.next_seq}"
            )
        self.posts = {
            pid: (post if isinstance(post, PicsharePost) else PicsharePost.from_dict(post))
            for pid, post in self.posts.items()
        }
        self.likes = {pid: set(actors) for pid, actors in self.likes.items() if actors}
        self.follows = {
            cid: set(accounts) for cid, accounts in self.follows.items() if accounts
        }
        self.seen_post_ids = {
            cid: {
                pid: (ts if isinstance(ts, datetime) else datetime.fromisoformat(ts))
                for pid, ts in mapping.items()
            }
            for cid, mapping in self.seen_post_ids.items()
            if mapping
        }
        self.pending_own_replies = {
            cid: list(dict.fromkeys(pids))
            for cid, pids in self.pending_own_replies.items()
            if pids
        }
        self.seen_own_reply_ids = {
            cid: {
                pid: (ts if isinstance(ts, datetime) else datetime.fromisoformat(ts))
                for pid, ts in mapping.items()
            }
            for cid, mapping in self.seen_own_reply_ids.items()
            if mapping
        }
        self.last_seen_notifiable_like_count = {
            cid: {pid: int(count) for pid, count in mapping.items()}
            for cid, mapping in self.last_seen_notifiable_like_count.items()
            if mapping
        }
        self.last_browsed_at = {
            cid: (ts if isinstance(ts, datetime) else datetime.fromisoformat(ts))
            for cid, ts in self.last_browsed_at.items()
        }
        self.last_post_at = {
            cid: (ts if isinstance(ts, datetime) else datetime.fromisoformat(ts))
            for cid, ts in self.last_post_at.items()
        }
        self.last_reply_at = {
            cid: (ts if isinstance(ts, datetime) else datetime.fromisoformat(ts))
            for cid, ts in self.last_reply_at.items()
        }

    def is_empty(self) -> bool:
        return (
            self.next_seq == 0
            and not self.posts
            and not self.likes
            and not self.follows
            and not self.seen_post_ids
            and not self.pending_own_replies
            and not self.seen_own_reply_ids
            and not self.last_seen_notifiable_like_count
            and not self.last_browsed_at
            and not self.last_post_at
            and not self.last_reply_at
        )

    def own_post_ids(self, character_id: str) -> Set[str]:
        return {
            pid
            for pid, post in self.posts.items()
            if post.author_character_id == character_id
        }

    def interactable_post_ids(
        self, character_id: str, now: Optional[datetime] = None
    ) -> Set[str]:
        """单一来源的可互动帖子集合：seen_post_ids ∪ seen_own_reply_ids ∪ own_post_ids。

        提供 now 时，仅保留交付后 <= 48 模拟小时（含边界）的他人帖子与回复；
        自发帖通过 own_post_ids 长期保留。
        """
        eligible: Set[str] = self.own_post_ids(character_id)
        for table in (self.seen_post_ids, self.seen_own_reply_ids):
            for pid, seen_at in table.get(character_id, {}).items():
                if pid not in self.posts:
                    continue
                if now is not None and (now - seen_at) > PICSHARE_SEEN_RETENTION:
                    continue
                eligible.add(pid)
        return eligible

    def has_liked(self, character_id: str, post_id: str) -> bool:
        return character_id in self.likes.get(post_id, set())

    def compute_browse_payload(
        self,
        reader_id: str,
        now: datetime,
        accounts: Mapping[str, SocialAccount],
        *,
        max_priority: int = PICSHARE_FEED_PRIORITY_LIMIT,
        max_discovery: int = PICSHARE_FEED_DISCOVERY_LIMIT,
        max_own_replies_per_post: int = PICSHARE_OWN_UPDATES_REPLIES_LIMIT,
    ) -> Tuple[List[Dict], List[Dict]]:
        """纯函数：按当前状态确定性计算本次刷屏的 (seen_posts, own_updates)。"""
        effective_seen = {
            pid
            for pid, seen_at in self.seen_post_ids.get(reader_id, {}).items()
            if (now - seen_at) <= PICSHARE_SEEN_RETENTION
        }
        followed = self.follows.get(reader_id, set())

        priority_candidates: List[PicsharePost] = []
        discovery_candidates: List[PicsharePost] = []
        for post in self.posts.values():
            if post.reply_to_post_id is not None:
                continue
            if post.author_character_id == reader_id:
                continue
            if post.post_id in effective_seen:
                continue
            age = now - post.created_at
            if age < timedelta(0) or age > PICSHARE_MAIN_FEED_WINDOW:
                continue
            if post.account_id in followed:
                priority_candidates.append(post)
            else:
                discovery_candidates.append(post)

        priority_candidates.sort(key=lambda p: (-p.post_seq, p.post_id))
        discovery_candidates.sort(
            key=lambda p: (-(p.like_count + p.reply_count), -p.post_seq, p.post_id)
        )
        chosen = priority_candidates[:max_priority] + discovery_candidates[:max_discovery]
        seen_posts = [
            post.to_seen_snapshot(accounts[post.account_id].display_handle)
            for post in chosen
        ]

        # 本人帖子未交付互动：入池后不因父帖超过 24h 而过期。
        pending_by_parent: Dict[str, List[PicsharePost]] = {}
        for reply_id in self.pending_own_replies.get(reader_id, ()):
            reply = self.posts.get(reply_id)
            if reply is None or reply.reply_to_post_id is None:
                continue
            pending_by_parent.setdefault(reply.reply_to_post_id, []).append(reply)

        last_seen_likes = self.last_seen_notifiable_like_count.get(reader_id, {})
        own_posts = [
            post for post in self.posts.values() if post.author_character_id == reader_id
        ]
        own_posts.sort(key=lambda p: (-p.post_seq, p.post_id))

        own_updates: List[Dict] = []
        for post in own_posts:
            new_likes = max(
                0, post.notifiable_like_count - last_seen_likes.get(post.post_id, 0)
            )
            replies = pending_by_parent.get(post.post_id, [])
            replies.sort(key=lambda r: (-r.post_seq, r.post_id))
            delivered_replies = replies[:max_own_replies_per_post]
            if new_likes == 0 and not delivered_replies:
                continue
            own_updates.append(
                {
                    "post_id": post.post_id,
                    "new_likes": new_likes,
                    "new_replies": [
                        r.to_own_reply_snapshot(accounts[r.account_id].display_handle)
                        for r in delivered_replies
                    ],
                }
            )

        return seen_posts, own_updates

    def prune_expired_seen(self, reader_id: str, now: datetime) -> None:
        """只修剪严格超过 48 模拟小时的已交付去重表，绝不修剪未交付池。"""
        for table in (self.seen_post_ids, self.seen_own_reply_ids):
            mapping = table.get(reader_id)
            if not mapping:
                continue
            kept = {
                pid: seen_at
                for pid, seen_at in mapping.items()
                if (now - seen_at) <= PICSHARE_SEEN_RETENTION
            }
            if kept:
                table[reader_id] = kept
            else:
                table.pop(reader_id, None)

    def validate(
        self,
        accounts: Mapping[str, SocialAccount],
        known_characters: Iterable[str],
        clock: datetime,
    ) -> None:
        known = set(known_characters)
        if isinstance(self.next_seq, bool) or not isinstance(self.next_seq, int):
            raise PicshareError("next_seq 必须是整数")
        if self.next_seq < 0 or self.next_seq > MAX_PICSHARE_POST_SEQ:
            raise PicshareError(f"next_seq 超出范围: {self.next_seq}")

        for pid, post in self.posts.items():
            if pid != post.post_id:
                raise PicshareError(f"posts 键 {pid!r} 与 post.post_id {post.post_id!r} 不一致")
            if post.post_seq > self.next_seq:
                raise PicshareError(
                    f"帖子 '{pid}' 的 post_seq ({post.post_seq}) 大于 next_seq ({self.next_seq})"
                )
            if post.account_id not in accounts:
                raise PicshareError(f"帖子 '{pid}' 引用了未知账号: {post.account_id!r}")
            if post.author_character_id not in known:
                raise PicshareError(f"帖子 '{pid}' 引用了未知作者: {post.author_character_id!r}")
            if post.created_at > clock:
                raise PicshareError(f"帖子 '{pid}' 的创建时间晚于世界时钟")
            if post.reply_to_post_id is not None and post.reply_to_post_id not in self.posts:
                raise PicshareError(
                    f"回复 '{pid}' 引用了不存在的父帖: {post.reply_to_post_id!r}"
                )

        for pid, actors in self.likes.items():
            if pid not in self.posts:
                raise PicshareError(f"likes 引用了不存在的帖子: {pid!r}")
            for cid in actors:
                if cid not in known:
                    raise PicshareError(f"likes 引用了未知角色: {cid!r}")
            if len(actors) != self.posts[pid].like_count:
                raise PicshareError(
                    f"帖子 '{pid}' 的 like_count ({self.posts[pid].like_count}) 与 likes 集合大小 ({len(actors)}) 不一致"
                )
        for pid, post in self.posts.items():
            if post.like_count > 0 and pid not in self.likes:
                raise PicshareError(f"帖子 '{pid}' 的 like_count > 0 但 likes 为空")

        for cid, followed in self.follows.items():
            if cid not in known:
                raise PicshareError(f"follows 引用了未知角色: {cid!r}")
            for aid in followed:
                if aid not in accounts:
                    raise PicshareError(f"follows 引用了未知账号: {aid!r}")

        for table_name, table in (
            ("seen_post_ids", self.seen_post_ids),
            ("seen_own_reply_ids", self.seen_own_reply_ids),
        ):
            for cid, mapping in table.items():
                if cid not in known:
                    raise PicshareError(f"{table_name} 引用了未知角色: {cid!r}")
                for pid, seen_at in mapping.items():
                    if pid not in self.posts:
                        raise PicshareError(f"{table_name} 引用了不存在的帖子: {pid!r}")
                    if seen_at > clock:
                        raise PicshareError(f"{table_name}['{cid}']['{pid}'] 晚于世界时钟")

        for cid, reply_ids in self.pending_own_replies.items():
            if cid not in known:
                raise PicshareError(f"pending_own_replies 引用了未知角色: {cid!r}")
            for rid in reply_ids:
                if rid not in self.posts:
                    raise PicshareError(f"pending_own_replies 引用了不存在的回复: {rid!r}")

        for cid, mapping in self.last_seen_notifiable_like_count.items():
            if cid not in known:
                raise PicshareError(f"last_seen_notifiable_like_count 引用了未知角色: {cid!r}")
            for pid, count in mapping.items():
                if pid not in self.posts:
                    raise PicshareError(
                        f"last_seen_notifiable_like_count 引用了不存在的帖子: {pid!r}"
                    )
                if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                    raise PicshareError(
                        f"last_seen_notifiable_like_count['{cid}']['{pid}'] 必须是非负整数"
                    )
                if count > self.posts[pid].notifiable_like_count:
                    raise PicshareError(
                        f"last_seen_notifiable_like_count['{cid}']['{pid}'] ({count}) "
                        f"大于帖子 notifiable_like_count ({self.posts[pid].notifiable_like_count})"
                    )

        for label, table in (
            ("last_browsed_at", self.last_browsed_at),
            ("last_post_at", self.last_post_at),
            ("last_reply_at", self.last_reply_at),
        ):
            for cid, ts in table.items():
                if cid not in known:
                    raise PicshareError(f"{label} 引用了未知角色: {cid!r}")
                if ts > clock:
                    raise PicshareError(f"{label}['{cid}'] 晚于世界时钟")

    def snapshot(self) -> Dict:
        return deepcopy(self.to_dict())

    def restore(self, snap: Dict) -> None:
        restored = PicshareState.from_dict(snap)
        self.next_seq = restored.next_seq
        self.posts = restored.posts
        self.likes = restored.likes
        self.follows = restored.follows
        self.seen_post_ids = restored.seen_post_ids
        self.pending_own_replies = restored.pending_own_replies
        self.seen_own_reply_ids = restored.seen_own_reply_ids
        self.last_seen_notifiable_like_count = restored.last_seen_notifiable_like_count
        self.last_browsed_at = restored.last_browsed_at
        self.last_post_at = restored.last_post_at
        self.last_reply_at = restored.last_reply_at

    def to_dict(self) -> Dict:
        return {
            "next_seq": self.next_seq,
            "posts": {pid: self.posts[pid].to_dict() for pid in sorted(self.posts)},
            "likes": {pid: sorted(actors) for pid, actors in sorted(self.likes.items()) if actors},
            "follows": {
                cid: sorted(accounts) for cid, accounts in sorted(self.follows.items()) if accounts
            },
            "seen_post_ids": {
                cid: {pid: ts.isoformat() for pid, ts in sorted(mapping.items())}
                for cid, mapping in sorted(self.seen_post_ids.items())
                if mapping
            },
            "pending_own_replies": {
                cid: list(pids)
                for cid, pids in sorted(self.pending_own_replies.items())
                if pids
            },
            "seen_own_reply_ids": {
                cid: {pid: ts.isoformat() for pid, ts in sorted(mapping.items())}
                for cid, mapping in sorted(self.seen_own_reply_ids.items())
                if mapping
            },
            "last_seen_notifiable_like_count": {
                cid: {pid: count for pid, count in sorted(mapping.items())}
                for cid, mapping in sorted(self.last_seen_notifiable_like_count.items())
                if mapping
            },
            "last_browsed_at": {
                cid: ts.isoformat() for cid, ts in sorted(self.last_browsed_at.items())
            },
            "last_post_at": {
                cid: ts.isoformat() for cid, ts in sorted(self.last_post_at.items())
            },
            "last_reply_at": {
                cid: ts.isoformat() for cid, ts in sorted(self.last_reply_at.items())
            },
        }

    @classmethod
    def from_dict(cls, payload: Optional[Mapping]) -> "PicshareState":
        if payload is None or payload == {}:
            return cls()
        if not isinstance(payload, Mapping):
            raise PicshareError("PicshareState 必须是字典")
        return cls(
            next_seq=payload.get("next_seq", 0),
            posts=dict(payload.get("posts", {})),
            likes={pid: set(actors) for pid, actors in payload.get("likes", {}).items()},
            follows={
                cid: set(accounts) for cid, accounts in payload.get("follows", {}).items()
            },
            seen_post_ids={
                cid: dict(mapping)
                for cid, mapping in payload.get("seen_post_ids", {}).items()
            },
            pending_own_replies={
                cid: list(pids)
                for cid, pids in payload.get("pending_own_replies", {}).items()
            },
            seen_own_reply_ids={
                cid: dict(mapping)
                for cid, mapping in payload.get("seen_own_reply_ids", {}).items()
            },
            last_seen_notifiable_like_count={
                cid: dict(mapping)
                for cid, mapping in payload.get("last_seen_notifiable_like_count", {}).items()
            },
            last_browsed_at=dict(payload.get("last_browsed_at", {})),
            last_post_at=dict(payload.get("last_post_at", {})),
            last_reply_at=dict(payload.get("last_reply_at", {})),
        )
