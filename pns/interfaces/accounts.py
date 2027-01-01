# pns/interfaces/accounts.py — 人类账户与主体（AUTH-1）
#
# 这一层只回答一件事：**这台服务器上有哪些人，他们各自有多大权限。**
# 它不知道 HTTP、不知道 Cookie、不知道世界；反过来，世界也永远不知道它。
#
# 四条边界，每一条都对应一种具体的坏法：
#
#   * **人不是角色。** Dashboard 账户和世界里的角色是两种实体。用户名叫
#     "mizuki" 不会让谁变成 25 时的那个 mizuki——`kind` 是 `human`，而角色
#     根本不在这张表里。端点用的服务账户（桌面 Accord 客户端这类）走
#     `service`，用同一套 principal_id / scopes / 审计词汇，但同样不是人、
#     也不是角色；它没有密码，只有一把建号时生成的 bearer token。
#   * **权威是 principal_id，不是用户名。** 用户名可以改、可以复用显示形式；
#     一次授权、一条审计记录指向的永远是那个不变的不透明 ID。
#   * **明文密码在这个模块里活不过一次函数调用。** 只存 Argon2id 哈希，
#     不记日志、不进审计、不进任何返回值。审计里连"尝试用的用户名"都不记
#     ——把密码打进用户名框是每天都在发生的事，记下来就等于把它写进磁盘。
#   * **权威变更是事务性的。** "最后一个管理员"这条不变量在 `BEGIN IMMEDIATE`
#     拿到写锁之后才求值、并在同一个事务里落地。两个并发的"降级最后一个管理员"
#     不可能都通过——它们被 SQLite 的写锁串行化，第二个看到的是第一个的结果。
#
# 存储刻意用 SQLite 而不是 JSON 文件：需要的是"读-改-写"之间没有缝，而不是
# 一次原子替换。journal_mode 保持 DELETE（不开 WAL）——账户库跟着 P12 的
# 数据卷一起备份，WAL 会让"拷走这一个文件"不再等于"拷走这个库"。
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import unicodedata
import uuid
from dataclasses import dataclass, replace, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from argon2 import PasswordHasher, extract_parameters
from argon2.exceptions import (
    InvalidHashError,
    VerificationError,
    VerifyMismatchError,
)

# ── 角色与权限 ──────────────────────────────────────────────────────────
#
# 角色是**权限的捆绑**，不是散落在各条路由里的 if。路由问的永远是"有没有这个
# scope"，不是"是不是管理员"——所以新增一个角色不需要回去改每一条路由。
SCOPE_READ = "read"
SCOPE_OPERATE = "operate"
SCOPE_ACCOUNTS = "accounts:manage"

ALL_SCOPES = frozenset({SCOPE_READ, SCOPE_OPERATE, SCOPE_ACCOUNTS})

ROLE_ADMIN = "admin"
ROLE_OPERATOR = "operator"
ROLE_OBSERVER = "observer"
ROLES: Tuple[str, ...] = (ROLE_ADMIN, ROLE_OPERATOR, ROLE_OBSERVER)

ROLE_SCOPES: Dict[str, frozenset] = {
    ROLE_ADMIN: frozenset({SCOPE_READ, SCOPE_OPERATE, SCOPE_ACCOUNTS}),
    ROLE_OPERATOR: frozenset({SCOPE_READ, SCOPE_OPERATE}),
    ROLE_OBSERVER: frozenset({SCOPE_READ}),
}

KIND_HUMAN = "human"
KIND_SERVICE = "service"
KINDS: Tuple[str, ...] = (KIND_HUMAN, KIND_SERVICE)

# 服务账户的 token。前缀让它在日志、配置文件和密钥扫描里一眼认得出来，也让
# 鉴权层不必对每一个 bearer 都去查一次库。随机部分 32 字节——这是一把在线猜
# 不出来的钥匙，所以库里存一次 SHA-256 就够了，不需要 Argon2：后者每次请求
# 跑一遍会把 Accord 的复核和每一次 GET 都拖慢几十毫秒，而它防的离线猜测对
# 256 位的随机串本来就不成立。
#
# 摘要存在 `password_hash` 列里（`sha256$<hex>`），**不加新列**：加列要推进
# SCHEMA_VERSION，而旧进程读到新版本会拒绝打开账户库——生产的回滚只换镜像，
# 回滚之后服务器就起不来了。旧进程的登录、改密、重置、改权威、列表和管理员
# 计数都只看 `kind='human'`，看不见 service 行；看得见它的只有三处：`count()`
# 和 bootstrap 把它算成"库不是空的"（所以一个只有服务账户的库不会再自动
# bootstrap，开发模式也会因此要求凭据），`find_by_username()` 会按名字找到它
# （离线脚本的 set-role / reset-password 对它会报错，不会改到它）。
SERVICE_TOKEN_PREFIX = "pns_svc_"
SERVICE_TOKEN_BYTES = 32
_SERVICE_DIGEST_PREFIX = "sha256$"
# 服务账户只有这一种角色。它的 token 要明文存在桌面上，所以它能做的事必须
# 是"泄露了也只是被人看到"那一档。
SERVICE_ROLE = ROLE_OBSERVER

# 用户名是**登录标识**，不是密码。它的规则只服务一件事：两个看起来一样的
# 名字不能同时存在。
USERNAME_MIN_CHARS = 3
USERNAME_MAX_CHARS = 64
USERNAME_EXTRA_CHARS = "._-"

# 密码长度下限。Argon2id 让离线猜测昂贵，长度让在线猜测没有意义；两道闸缺一
# 不可，所以这里不接受"短但很复杂"的那种自我安慰。
MIN_PASSWORD_CHARS = 12
MAX_PASSWORD_CHARS = 512

# 这个库的 schema 版本。**读到比自己新的版本就拒绝打开**：一个旧进程按自己
# 的理解去写一个新 schema，比起不起得来危险得多（升级/回滚见部署文档）。
SCHEMA_VERSION = 1

# 登录失败的类别。它们只进审计，**不进响应**——响应里"未知用户"和"密码不对"
# 必须是同一句话，否则登录框就成了一台用户名枚举机。
LOGIN_UNKNOWN = "unknown_user"
LOGIN_BAD_PASSWORD = "bad_password"
LOGIN_DISABLED = "disabled"
LOGIN_MALFORMED = "malformed_request"
LOGIN_SUCCESS = "success"


class AccountError(RuntimeError):
    """账户操作不成立。`category` 是给 API 用的稳定类别。"""

    category = "account_error"


class AccountConflict(AccountError):
    category = "account_conflict"


class SsoStale(AccountConflict):
    category = "sso_stale"


class LastAdminError(AccountError):
    category = "last_admin"


class SsoManagedError(AccountError):
    category = "sso_managed"


class AccountDisabled(AccountError):
    category = "account_disabled"


class InvalidUsername(AccountError):
    category = "invalid_username"


class StaleCredential(AccountConflict):
    category = "stale_credential"


class InvalidPassword(AccountError):
    category = "invalid_password"


class WrongCurrentPassword(InvalidPassword):
    """改密码时旧密码不对。跟"新密码不合规"分开，节流只数这一种。"""


class AccountStoreError(AccountError):
    """这个账户库本身打不开或者不该被这个版本打开。"""

    category = "account_store_unavailable"


@dataclass(frozen=True)
class Principal:
    """一个持久主体。**没有密码字段，也永远不会有。**"""

    principal_id: str
    username: str
    kind: str
    role: str
    enabled: bool
    security_revision: int
    created_at: str = ""
    updated_at: str = ""

    @property
    def scopes(self) -> frozenset:
        return ROLE_SCOPES[self.role]

    def public_dict(self) -> Dict[str, Any]:
        """能给浏览器看的那一份。哈希、security_revision 都不在里面：
        前者是凭据材料，后者是服务端的会话判据，浏览器拿它没有用处。"""
        return {
            "principal_id": self.principal_id,
            "username": self.username,
            "kind": self.kind,
            "role": self.role,
            "scopes": sorted(self.scopes),
            "enabled": self.enabled,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class IssuedToken:
    """一个服务账户和它**刚生成**的 token。

    这是 token 明文唯一一次存在于服务端的地方：调用方把它交给管理员看一眼，
    然后这个对象就该被丢掉。库里只有摘要，之后谁也取不回这串字符。
    """

    principal: Principal
    # repr 里不带它：一行顺手的 logging / 断言失败信息就能把它写进磁盘。
    token: str = field(repr=False)


@dataclass(frozen=True)
class LoginOutcome:
    """一次登录尝试的结果。

    `reason` 是给**审计**的类别，不是给响应的。调用方必须把所有失败翻译成
    同一句话——这个类型把"我知道失败原因"和"我要把它说出去"分开，正是为了
    让后者成为一次显式的错误决定，而不是顺手。
    """

    principal: Optional[Principal]
    reason: str

    @property
    def ok(self) -> bool:
        return self.principal is not None


def canonical_username(value: object) -> Tuple[str, str]:
    """把一个用户名规范化成 (显示形式, 唯一键)。

    唯一键是**唯一**的判重规则：NFKC 折叠掉全角/兼容形式，casefold 折叠掉
    大小写。字符集限制在 ASCII 是这条规则的一部分而不是额外的洁癖——
    西里尔字母 "а" 是 alnum、casefold 之后仍然是它自己，于是 "аdmin" 会成为
    一个和 "admin" 并存、但在任何界面上都看不出区别的账户。
    """
    if not isinstance(value, str):
        raise InvalidUsername("用户名必须是字符串")
    display = unicodedata.normalize("NFKC", value).strip()
    if not USERNAME_MIN_CHARS <= len(display) <= USERNAME_MAX_CHARS:
        raise InvalidUsername(
            f"用户名长度必须是 {USERNAME_MIN_CHARS}–{USERNAME_MAX_CHARS} 个字符"
        )
    if not display.isascii():
        raise InvalidUsername("用户名只能用 ASCII 字母、数字和 . _ -")
    if not all(ch.isalnum() or ch in USERNAME_EXTRA_CHARS for ch in display):
        raise InvalidUsername("用户名只能包含字母、数字和 . _ -")
    if not display[0].isalnum():
        raise InvalidUsername("用户名必须以字母或数字开头")
    return display, display.casefold()


def _new_service_token() -> str:
    return SERVICE_TOKEN_PREFIX + secrets.token_urlsafe(SERVICE_TOKEN_BYTES)


def service_token_digest(token: str) -> str:
    """库里存的那一份。只给形状对的 token 用——调用方先查前缀。"""
    return _SERVICE_DIGEST_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


def looks_like_service_token(candidate: object) -> bool:
    """形状像不像一把服务 token。**不说明它有效**，只决定值不值得查库。"""
    return (
        isinstance(candidate, str)
        and candidate.startswith(SERVICE_TOKEN_PREFIX)
        and len(candidate) <= 128
        and candidate.isascii()
    )


def _validate_argon2id(encoded: object) -> str:
    """这串东西是不是一个 Argon2id 哈希。**不接受"能解析就行"。**

    只检查能解析的话，一个 `$argon2i$...` 会被收下——它是合法的 Argon2 编码，
    但不是这个板子承诺存的那一种。bootstrap 是唯一一条由操作者手写哈希进来的
    路径，正是最该严的地方。
    """
    if not isinstance(encoded, str) or not encoded.startswith("$argon2id$"):
        raise InvalidPassword("bootstrap 密码必须是 Argon2id 哈希（$argon2id$ 开头）")
    try:
        extract_parameters(encoded)
    except Exception as exc:  # argon2 用 InvalidHashError，但别的解析错也算
        raise InvalidPassword("bootstrap 密码不是一个可解析的 Argon2id 哈希") from exc
    return encoded


_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS principals (
    principal_id      TEXT PRIMARY KEY,
    username          TEXT NOT NULL,
    canonical_username TEXT NOT NULL UNIQUE,
    kind              TEXT NOT NULL CHECK(kind IN ('human','service')),
    role              TEXT NOT NULL CHECK(role IN ('admin','operator','observer')),
    enabled           INTEGER NOT NULL CHECK(enabled IN (0,1)),
    password_hash     TEXT,
    security_revision INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
-- 审计里的 actor 刻意**没有**外键约束：break-glass bearer 是一个不在这张表里
-- 的主体，而"谁做的"这件事不该因为他不是一条账户记录就记不下来。
CREATE TABLE IF NOT EXISTS auth_audit (
    sequence           INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at        TEXT NOT NULL,
    actor_principal_id TEXT,
    target_principal_id TEXT,
    action             TEXT NOT NULL,
    result             TEXT NOT NULL,
    detail_json        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_auth_audit_time ON auth_audit(occurred_at);
CREATE TABLE IF NOT EXISTS sso_identities (
    issuer TEXT NOT NULL,
    subject TEXT NOT NULL,
    principal_id TEXT NOT NULL UNIQUE REFERENCES principals(principal_id),
    email TEXT,
    display_name TEXT,
    linked_at TEXT NOT NULL,
    last_login_at TEXT NOT NULL,
    issued_at REAL,
    PRIMARY KEY (issuer, subject)
);
CREATE TABLE IF NOT EXISTS linked_logins (
    sso_id TEXT PRIMARY KEY REFERENCES principals(principal_id),
    local_id TEXT NOT NULL UNIQUE REFERENCES principals(principal_id)
);
"""


class AccountStore:
    """一个小而事务化的身份库。

    进程内用一把可重入锁串行化这条共享连接；跨进程靠 `BEGIN IMMEDIATE` 的写锁。
    两者缺一不可：前者让同一个进程里的线程池不会撞在一条 sqlite3 连接上，后者
    让"最后一个管理员"这类不变量在**任何**写者面前都只被求值一次。
    """

    def __init__(
        self,
        path: str | Path,
        *,
        hasher: Optional[PasswordHasher] = None,
        timeout: float = 10.0,
    ) -> None:
        self.path = str(path)
        self._memory = self.path == ":memory:"
        if not self._memory:
            target = Path(self.path)
            target.parent.mkdir(parents=True, exist_ok=True)
            # **先用 0600 把文件创出来，再连**。反过来的话，从 sqlite3 建出
            # 文件到 chmod 生效之间有一个窗口，而那个窗口里已经可以写进哈希了。
            # SQLite 会把回滚日志的权限对齐到主库文件，所以这一次 chmod 也管住
            # 了 `-journal`。
            if not target.exists():
                fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                os.close(fd)
            else:
                target.chmod(0o600)
        self._db = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None, timeout=timeout
        )
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._hasher = hasher or PasswordHasher()
        # 未知用户也要付一次 Argon2 的钱，否则"这个用户名存不存在"可以用秒表
        # 问出来。这份影子哈希在构造时算一次——放到第一次未知用户登录时再算，
        # 那一次的耗时形状恰好又不一样。
        self._dummy_hash = self._hasher.hash(secrets.token_urlsafe(24))
        try:
            self._initialize()
        except Exception:
            self._db.close()
            raise

    # ── 生命周期 ────────────────────────────────────────────────────────
    def _initialize(self) -> None:
        with self._lock:
            # PRAGMA 要在任何事务之外执行才生效；executescript 会先提交，所以
            # 这两条刻意单独走。
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA journal_mode=DELETE")
            self._db.executescript(_SCHEMA)
            self._db.execute("BEGIN IMMEDIATE")
            try:
                columns = {r["name"] for r in self._db.execute("PRAGMA table_info(sso_identities)")}
                if "issued_at" not in columns:
                    self._db.execute("ALTER TABLE sso_identities ADD COLUMN issued_at REAL")
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            row = self._db.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO schema_meta(key,value) VALUES('schema_version',?)",
                    (str(SCHEMA_VERSION),),
                )
                return
            try:
                found = int(row["value"])
            except (TypeError, ValueError) as exc:
                raise AccountStoreError(
                    f"账户库 {self.path} 的 schema 版本读不出来，拒绝按猜测打开"
                ) from exc
            if found > SCHEMA_VERSION:
                raise AccountStoreError(
                    f"账户库 {self.path} 的 schema 版本是 {found}，"
                    f"本进程只认到 {SCHEMA_VERSION}；请回滚代码或按部署文档升级"
                )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _principal(row: sqlite3.Row) -> Principal:
        return Principal(
            principal_id=row["principal_id"],
            username=row["username"],
            kind=row["kind"],
            role=row["role"],
            enabled=bool(row["enabled"]),
            security_revision=int(row["security_revision"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # ── 密码 ────────────────────────────────────────────────────────────
    def hash_password(self, password: object) -> str:
        """校验密码策略并返回 Argon2id 哈希。**明文到此为止。**

        刻意不 strip、不 NFKC：那是在悄悄改掉一个秘密，然后让用户在别的客户端
        上登不进来。
        """
        if not isinstance(password, str):
            raise InvalidPassword("密码必须是字符串")
        if not MIN_PASSWORD_CHARS <= len(password) <= MAX_PASSWORD_CHARS:
            raise InvalidPassword(
                f"密码长度必须是 {MIN_PASSWORD_CHARS}–{MAX_PASSWORD_CHARS} 个字符"
            )
        if not password.strip():
            raise InvalidPassword("密码不能全是空白字符")
        return self._hasher.hash(password)

    def _verify(self, encoded: Optional[str], password: object) -> bool:
        """定时形状尽量一致的口令校验。

        无论用户存不存在、有没有哈希，都真的跑一次 Argon2。返回值只有真/假，
        `VerifyMismatchError` 之外的解析错也是假——但**别的**异常照旧抛出去：
        一次说不清的失败该变成 500，而不是一次静悄悄的"密码不对"。
        """
        candidate = encoded if isinstance(encoded, str) and encoded else self._dummy_hash
        material = password if isinstance(password, str) else ""
        try:
            return bool(self._hasher.verify(candidate, material))
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    # ── 审计 ────────────────────────────────────────────────────────────
    def _audit(
        self,
        actor: Optional[str],
        target: Optional[str],
        action: str,
        result: str,
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        """写一条审计。**detail 由调用方逐字段构造，永远不放原始异常或凭据。**"""
        self._db.execute(
            "INSERT INTO auth_audit"
            "(occurred_at,actor_principal_id,target_principal_id,action,result,detail_json)"
            " VALUES(?,?,?,?,?,?)",
            (
                self._now(),
                actor,
                target,
                action,
                result,
                json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
            ),
        )

    def record_event(
        self,
        action: str,
        result: str,
        *,
        actor: Optional[str] = None,
        target: Optional[str] = None,
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        """给接口层用的审计入口（登出、跨主体事件等）。"""
        with self._lock:
            self._audit(actor, target, action, result, detail)

    def audit_records(self, limit: int = 200) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM auth_audit ORDER BY sequence DESC LIMIT ?",
                (max(1, min(int(limit), 1000)),),
            ).fetchall()
        records = []
        for row in rows:
            record = dict(row)
            raw = record.pop("detail_json", "{}")
            try:
                record["detail"] = json.loads(raw)
            except (TypeError, ValueError):  # pragma: no cover - 只有我们写它
                record["detail"] = {}
            records.append(record)
        return records

    # ── 读 ──────────────────────────────────────────────────────────────
    def get(self, principal_id: str) -> Principal:
        principal = self.find(principal_id)
        if principal is None:
            raise KeyError(principal_id)
        return principal

    def find(self, principal_id: object) -> Optional[Principal]:
        if not isinstance(principal_id, str) or not principal_id:
            return None
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM principals WHERE principal_id=?", (principal_id,)
            ).fetchone()
        return self._principal(row) if row is not None else None

    def find_by_username(self, username: object) -> Optional[Principal]:
        """按用户名找账户。**只给管理工具用，不是登录路径。**

        登录不走这里：那条路必须无论用户名存不存在都付一样的代价（见
        `authenticate`），而这个函数在用户名不合法时立刻返回。
        """
        try:
            _, canonical = canonical_username(username)
        except InvalidUsername:
            return None
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM principals WHERE canonical_username=?", (canonical,)
            ).fetchone()
        return self._principal(row) if row is not None else None

    def list_humans(self) -> List[Principal]:
        return self._list_kind(KIND_HUMAN)

    def list_services(self) -> List[Principal]:
        return self._list_kind(KIND_SERVICE)

    def _list_kind(self, kind: str) -> List[Principal]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM principals WHERE kind=? ORDER BY canonical_username",
                (kind,),
            ).fetchall()
        return [self._principal(row) for row in rows]

    def find_by_service_token(self, token: object) -> Optional[Principal]:
        """这把 token 属于哪个服务账户。**不看 enabled**，那是鉴权层的判断。

        按摘要查而不是按明文比：库里本来就没有明文。摘要是 256 位随机串的
        SHA-256，SQL 等值比较的时间差泄露不出任何能拿来逼近它的东西。
        """
        if not looks_like_service_token(token):
            return None
        digest = service_token_digest(token)
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM principals WHERE kind='service' AND password_hash=?",
                (digest,),
            ).fetchone()
        return self._principal(row) if row is not None else None

    def count(self) -> int:
        with self._lock:
            return int(
                self._db.execute("SELECT count(*) FROM principals").fetchone()[0]
            )

    def enabled_admin_count(self) -> int:
        with self._lock:
            return self._enabled_admins()

    def has_enabled_admin(self) -> bool:
        return self.enabled_admin_count() > 0

    def _enabled_admins(self) -> int:
        return int(
            self._db.execute(
                "SELECT count(*) FROM principals"
                " WHERE kind='human' AND role='admin' AND enabled=1"
                " AND password_hash IS NOT NULL"
                " AND principal_id NOT IN (SELECT principal_id FROM sso_identities)"
            ).fetchone()[0]
        )

    def sso_identity(self, principal_id: str) -> Optional[Dict[str, Any]]:
        """Display metadata only; issuer/subject never enter API responses."""
        with self._lock:
            row = self._db.execute(
                "SELECT s.email,s.display_name,s.last_login_at,p.username AS linked_to"
                " FROM sso_identities s LEFT JOIN linked_logins l ON l.sso_id=s.principal_id"
                " LEFT JOIN principals p ON p.principal_id=l.local_id WHERE s.principal_id=?", (principal_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def _require_local_password(self, principal_id: str) -> None:
        if self.sso_identity(principal_id) is not None:
            raise SsoManagedError("在 Palintropic 账户里管理角色和密码")

    def linked_username(self, local_id: str) -> Optional[str]:
        with self._lock:
            row = self._db.execute(
                "SELECT p.username FROM linked_logins l JOIN principals p"
                " ON p.principal_id=l.sso_id WHERE l.local_id=?", (local_id,),
            ).fetchone()
            return row["username"] if row else None

    def sso_owner(self, issuer: str, subject: str) -> Optional[Principal]:
        with self._lock:
            row = self._db.execute(
                "SELECT p.* FROM sso_identities s JOIN principals p"
                " ON s.principal_id=p.principal_id WHERE issuer=? AND subject=?",
                (issuer, subject),
            ).fetchone()
            return self._principal(row) if row else None

    def unlink_login(self, local: Principal) -> None:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT sso_id FROM linked_logins WHERE local_id=?", (local.principal_id,),
                ).fetchone()
                if not row or self.get(local.principal_id) != local or not local.enabled:
                    raise AccountConflict("账户绑定已变化")
                source = row["sso_id"]
                self._db.execute("DELETE FROM linked_logins WHERE local_id=?", (local.principal_id,))
                self._db.execute(
                    "UPDATE principals SET security_revision=security_revision+1, updated_at=?"
                    " WHERE principal_id IN (?,?)", (self._now(), source, local.principal_id),
                )
                # Restore the independent SSO account that was enabled before linking.
                self._db.execute("UPDATE principals SET enabled=1 WHERE principal_id=?", (source,))
                self._audit(local.principal_id, source, "sso.account_unlink", "success")
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def link_or_sync_sso(
        self, issuer: str, subject: str, role: str,
        *, issued_at: float, email: Optional[str] = None, display_name: Optional[str] = None,
        audit_login: bool = False, link_to: Optional[Principal] = None,
        expected_source: Optional[Principal] = None,
    ) -> Tuple[Principal, bool]:
        """Resolve and synchronize a verified identity in one write transaction.

        Local disable wins; SSO role synchronization never uses the local-admin
        floor. The returned revision belongs to this transaction, not a later read.
        When claiming a login, commit its audit with the account changes.
        """
        if role not in ROLES or not issuer or not subject:
            raise AccountError("Invalid verified SSO identity")
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT p.*,s.issued_at,l.local_id FROM sso_identities s JOIN principals p"
                    " ON p.principal_id=s.principal_id LEFT JOIN linked_logins l ON l.sso_id=p.principal_id"
                    " WHERE s.issuer=? AND s.subject=?", (issuer, subject),
                ).fetchone()
                first = row is None
                now = self._now()
                local_id = None if first else row["local_id"]
                existing = None if first else self._principal(row)
                if link_to is not None:
                    local = self.get(link_to.principal_id)
                    if (local != link_to or not local.enabled or local.kind != KIND_HUMAN
                            or self.sso_identity(local.principal_id) or local_id is not None
                            or self.linked_username(local.principal_id)
                            or expected_source != existing
                            or (row is not None and row["password_hash"] is not None)):
                        raise AccountConflict("账户或绑定已变化，请重新验证")
                if first:
                    # Kratos subjects are UUIDs. Reject incompatible identifiers
                    # rather than inventing another identity/name mapping.
                    compact = subject.replace("-", "")[:12]
                    if len(compact) != 12 or any(c not in "0123456789abcdefABCDEF" for c in compact):
                        raise AccountConflict("SSO subject 不能生成本地用户名")
                    username = "sso-" + compact.lower()
                    pid = str(uuid.uuid4())
                    self._db.execute(
                        "INSERT INTO principals VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (pid, username, username, KIND_HUMAN, role, 1, None, 1, now, now),
                    )
                    self._db.execute(
                        "INSERT INTO sso_identities "
                        "(issuer,subject,principal_id,email,display_name,linked_at,last_login_at,issued_at) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (issuer, subject, pid, email, display_name, now, now, issued_at),
                    )
                    self._audit(pid, pid, "sso.link", "success")
                else:
                    old = existing
                    pid = old.principal_id
                    if not old.enabled and local_id is None:
                        raise AccountDisabled("这个账户已被 PNS 停用")
                    # The floor is the raw high-water iat. Only a role change
                    # must be strictly newer than it: a same-role login changes
                    # no privilege, so an older or fast-clock token may proceed.
                    floor = row["issued_at"]
                    if floor is not None and role != old.role and issued_at <= floor:
                        raise SsoStale("SSO 授权早于已接受的登录")
                    high_water = issued_at if floor is None else max(floor, issued_at)
                    if old.role != role:
                        self._db.execute(
                            "UPDATE principals SET role=?,security_revision=security_revision+1,"
                            "updated_at=? WHERE principal_id=?", (role, now, pid),
                        )
                        self._audit(pid, pid, "sso.role_sync", "success",
                                    {"from": old.role, "to": role})
                    self._db.execute(
                        "UPDATE sso_identities SET email=?,display_name=?,last_login_at=?,issued_at=?"
                        " WHERE principal_id=?", (email, display_name, now, high_water, pid),
                    )
                if link_to is not None:
                    self._db.execute(
                        "INSERT INTO linked_logins(sso_id,local_id) VALUES(?,?)",
                        (pid, link_to.principal_id),
                    )
                    self._db.execute(
                        "UPDATE principals SET enabled=0, security_revision=security_revision+1,"
                        " updated_at=? WHERE principal_id=?", (now, pid),
                    )
                    self._audit(link_to.principal_id, pid, "sso.account_link", "success")
                    local_id = link_to.principal_id
                if local_id is not None:
                    local = self.get(local_id)
                    if not local.enabled:
                        raise AccountDisabled("本地账户已停用")
                    if link_to is not None or existing.role != role:
                        self._db.execute(
                            "UPDATE principals SET security_revision=security_revision+1,"
                            " updated_at=? WHERE principal_id=?", (now, local_id),
                        )
                        local = self.get(local_id)
                    result = replace(local, role=max((local.role, role), key=ROLES.index))
                else:
                    result = self.get(pid)
                if audit_login:
                    self._audit(result.principal_id, result.principal_id, "sso.login", "success",
                                {"role": result.role, "first_login": first})
                self._db.execute("COMMIT")
                return result, first
            except sqlite3.IntegrityError as exc:
                self._db.execute("ROLLBACK")
                raise AccountConflict("SSO 账户映射冲突") from exc
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    # ── 写 ──────────────────────────────────────────────────────────────
    def create_human(
        self,
        username: str,
        password: str,
        role: str,
        *,
        actor: Optional[str] = None,
    ) -> Principal:
        display, canonical = canonical_username(username)
        if role not in ROLES:
            raise AccountError(f"未知角色：{role!r}")
        password_hash = self.hash_password(password)
        principal_id = str(uuid.uuid4())
        now = self._now()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    "INSERT INTO principals VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        principal_id, display, canonical, KIND_HUMAN, role, 1,
                        password_hash, 1, now, now,
                    ),
                )
                self._audit(
                    actor, principal_id, "account.create", "success", {"role": role}
                )
                self._db.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                self._db.execute("ROLLBACK")
                raise AccountConflict("这个用户名已经被占用了") from exc
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return self.get(principal_id)

    def create_service(
        self, username: str, *, actor: Optional[str] = None
    ) -> IssuedToken:
        """建一个服务账户，同时生成它的第一把 token。角色固定是 observer。

        用户名和人类账户共用一个判重键：审计和界面上"accord-desktop"只能指一个
        主体，不管它是人还是程序。
        """
        display, canonical = canonical_username(username)
        token = _new_service_token()
        principal_id = str(uuid.uuid4())
        now = self._now()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    "INSERT INTO principals VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        principal_id, display, canonical, KIND_SERVICE, SERVICE_ROLE,
                        1, service_token_digest(token), 1, now, now,
                    ),
                )
                self._audit(
                    actor, principal_id, "service.create", "success",
                    {"role": SERVICE_ROLE},
                )
                self._db.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                self._db.execute("ROLLBACK")
                raise AccountConflict("这个用户名已经被占用了") from exc
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return IssuedToken(self.get(principal_id), token)

    def rotate_service_token(
        self, target: str, *, actor: Optional[str] = None
    ) -> IssuedToken:
        """给服务账户换一把新 token。**旧的那把在这个事务提交时就作废了**：
        库里只存一份摘要，被覆盖掉的那份再也对不上任何请求。

        停用状态不变——给一个停用的账户换钥匙是正常的"先换再启用"顺序。
        """
        token = _new_service_token()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                changed = self._db.execute(
                    "UPDATE principals SET password_hash=?,"
                    "security_revision=security_revision+1,updated_at=?"
                    " WHERE principal_id=? AND kind='service'",
                    (service_token_digest(token), self._now(), target),
                ).rowcount
                if not changed:
                    raise KeyError(target)
                self._audit(actor, target, "service.token_rotate", "success")
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return IssuedToken(self.get(target), token)

    def delete_service(self, target: str, *, actor: Optional[str] = None) -> Principal:
        """删掉一个服务账户。它的 token 在这个事务提交时就再也对不上任何请求。

        只有服务账户能删：人类账户是审计里"谁做的"的那个主体，还牵着"最后一个
        管理员"的不变量，它们只能停用。行删掉之后审计里的 ID 就翻不出名字了，
        所以删除这条审计自己带上用户名。
        """
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT * FROM principals WHERE principal_id=?", (target,)
                ).fetchone()
                if row is None:
                    raise KeyError(target)
                old = self._principal(row)
                if old.kind != KIND_SERVICE:
                    raise AccountError("只有服务账户能删除，人类账户请停用")
                self._db.execute(
                    "DELETE FROM principals WHERE principal_id=?", (target,)
                )
                self._audit(
                    actor, target, "service.delete", "success",
                    {"username": old.username},
                )
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return old

    def bootstrap_admin(
        self, username: str, password_hash: str
    ) -> Optional[Principal]:
        """在**空库**上创建第一个管理员。已有任何主体时什么都不做，返回 None。

        幂等性靠的不是"我记得已经做过"，而是"存在性检查和插入在同一个写事务
        里"：两个并发启动的进程不可能都插进去，第二个看到的是第一个的结果。
        """
        display, canonical = canonical_username(username)
        encoded = _validate_argon2id(password_hash)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if self._db.execute("SELECT 1 FROM principals LIMIT 1").fetchone():
                    self._db.execute("COMMIT")
                    return None
                principal_id = str(uuid.uuid4())
                now = self._now()
                self._db.execute(
                    "INSERT INTO principals VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        principal_id, display, canonical, KIND_HUMAN, ROLE_ADMIN, 1,
                        encoded, 1, now, now,
                    ),
                )
                self._audit(None, principal_id, "account.bootstrap", "success")
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return self.get(principal_id)

    def set_authority(
        self,
        target: str,
        *,
        role: Optional[str] = None,
        enabled: Optional[bool] = None,
        actor: Optional[str] = None,
    ) -> Principal:
        """改角色/启用状态。**总是推进 security_revision。**

        即使这次改动在数值上等于没改，也推进：会话是按 revision 判活的，而
        "这次改动没实际变化所以不必踢掉会话"是一个需要额外论证的优化，
        它换来的是一整类"以为已经撤销了"的漏网。
        """
        if role is not None and role not in ROLES:
            raise AccountError(f"未知角色：{role!r}")
        if role is None and enabled is None:
            raise AccountError("没有要修改的权威字段")
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT * FROM principals WHERE principal_id=?", (target,)
                ).fetchone()
                if row is None:
                    raise KeyError(target)
                if self._db.execute("SELECT 1 FROM linked_logins WHERE sso_id=?", (target,)).fetchone():
                    raise AccountConflict("这个身份已绑定，请在本地主账户上管理权限")
                old = self._principal(row)
                if old.kind == KIND_SERVICE:
                    # 服务账户只能停用 / 启用。它的角色是建号时就定死的 observer
                    # ——一把明文存在桌面上的钥匙不该有机会被"升级"成能操作世界的。
                    if role is not None and role != SERVICE_ROLE:
                        raise AccountError("服务账户只能是观察者")
                elif old.kind != KIND_HUMAN:
                    raise AccountError("这个主体不是人类账户")
                if role is not None:
                    self._require_local_password(target)
                new_role = old.role if role is None else role
                new_enabled = old.enabled if enabled is None else bool(enabled)
                losing_admin = old.role == ROLE_ADMIN and old.enabled and (
                    new_role != ROLE_ADMIN or not new_enabled
                )
                local_admin = (
                    old.kind == KIND_HUMAN and row["password_hash"] is not None
                    and self.sso_identity(target) is None
                )
                if losing_admin and local_admin and self._enabled_admins() <= 1:
                    raise LastAdminError(
                        "这是最后一个可用的本地管理员，不能停用或降级"
                        "——那会让这台服务器再也没人能管账户"
                    )
                self._db.execute(
                    "UPDATE principals SET role=?,enabled=?,"
                    "security_revision=security_revision+1,updated_at=?"
                    " WHERE principal_id=?",
                    (new_role, int(new_enabled), self._now(), target),
                )
                prefix = "service" if old.kind == KIND_SERVICE else "account"
                self._audit(
                    actor, target,
                    f"{prefix}.role" if role is not None else f"{prefix}.enabled",
                    "success",
                    {"role": new_role, "enabled": new_enabled},
                )
                self._db.execute("COMMIT")
            except LastAdminError:
                # 审计必须写在**回滚之后**：写在事务里的话，它会跟着那次被拒绝
                # 的改动一起消失，于是"有人试图移除最后一个管理员"这条信号就
                # 只存在于一次 409 响应里，没人回头看得到。
                self._db.execute("ROLLBACK")
                self._audit(
                    actor, target, "account.authority", "failure",
                    {"reason": "last_admin"},
                )
                raise
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return self.get(target)

    def set_password(
        self,
        target: str,
        password: str,
        *,
        actor: Optional[str] = None,
        action: str = "account.password_reset",
    ) -> Principal:
        """重置某个账户的密码。同样推进 security_revision（旧会话立刻作废）。"""
        password_hash = self.hash_password(password)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._require_local_password(target)
                changed = self._db.execute(
                    "UPDATE principals SET password_hash=?,"
                    "security_revision=security_revision+1,updated_at=?"
                    " WHERE principal_id=? AND kind='human'",
                    (password_hash, self._now(), target),
                ).rowcount
                if not changed:
                    raise KeyError(target)
                self._audit(actor, target, action, "success")
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return self.get(target)

    def change_own_password(
        self, target: str, current_password: object, new_password: object
    ) -> Principal:
        """本人改密码。先证明自己知道旧密码，再落新的。

        旧密码不对时**也**要写一条审计：一串失败的改密尝试是这台服务器上最像
        "有人拿着一张偷来的 Cookie"的信号。
        """
        self._require_local_password(target)
        principal = self.find(target)
        if principal is None or principal.kind != KIND_HUMAN:
            raise KeyError(target)
        with self._lock:
            row = self._db.execute(
                "SELECT password_hash FROM principals WHERE principal_id=?", (target,)
            ).fetchone()
        if not self._verify(row["password_hash"] if row else None, current_password):
            self.record_event(
                "auth.password_change", "failure",
                actor=target, target=target, detail={"reason": LOGIN_BAD_PASSWORD},
            )
            raise WrongCurrentPassword("当前密码不正确")
        # Argon2 verification and hashing stay outside the database lock.
        verified_hash = row["password_hash"]
        password_hash = self.hash_password(new_password)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._require_local_password(target)
                changed = self._db.execute(
                    "UPDATE principals SET password_hash=?,"
                    "security_revision=security_revision+1,updated_at=?"
                    " WHERE principal_id=? AND password_hash=?"
                    " AND kind='human' AND enabled=1",
                    (password_hash, self._now(), target, verified_hash),
                ).rowcount
                if not changed:
                    raise StaleCredential("账户凭据或状态已变化，请重新登录后再试")
                self._audit(target, target, "auth.password_change", "success")
                self._db.execute("COMMIT")
            except (StaleCredential, SsoManagedError) as error:
                self._db.execute("ROLLBACK")
                self._audit(target, target, "auth.password_change", "failure",
                            {"reason": error.category})
                raise
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return self.get(target)

    # ── 登录 ────────────────────────────────────────────────────────────
    def authenticate(self, username: object, password: object) -> LoginOutcome:
        """用户名 + 密码。**每一条路径都跑一次 Argon2。**

        包括用户名根本不合法的那一条：一个"格式不对所以立刻返回"的分支，会让
        "这个用户名存不存在"变成一次可以用秒表读出来的问答。
        """
        try:
            _, canonical = canonical_username(username)
            malformed = False
        except InvalidUsername:
            canonical, malformed = "", True
        with self._lock:
            row = (
                None
                if malformed
                else self._db.execute(
                    "SELECT * FROM principals WHERE canonical_username=? AND kind='human'"
                    " AND principal_id NOT IN (SELECT principal_id FROM sso_identities)",
                    (canonical,),
                ).fetchone()
            )
        valid = self._verify(row["password_hash"] if row is not None else None, password)
        principal = self._principal(row) if row is not None else None

        if malformed:
            reason = LOGIN_MALFORMED
        elif principal is None:
            reason = LOGIN_UNKNOWN
        elif not valid:
            reason = LOGIN_BAD_PASSWORD
        elif not principal.enabled:
            reason = LOGIN_DISABLED
        else:
            reason = LOGIN_SUCCESS

        granted = principal if reason == LOGIN_SUCCESS else None
        # 审计里**不写尝试用的用户名**：把密码打进用户名框每天都在发生，记下来
        # 就等于把一个明文密码写进了磁盘。存在的账户记 target，不存在的什么都
        # 不记——"有人试了一个不存在的名字"这件事本身由 result 和 reason 说清。
        self.record_event(
            "auth.login",
            "success" if granted else "failure",
            actor=granted.principal_id if granted else None,
            target=principal.principal_id if principal else None,
            detail={"reason": reason},
        )
        return LoginOutcome(principal=granted, reason=reason)


__all__ = [
    "ALL_SCOPES",
    "AccountConflict",
    "AccountDisabled",
    "SsoManagedError",
    "AccountError",
    "AccountStore",
    "AccountStoreError",
    "InvalidPassword",
    "InvalidUsername",
    "IssuedToken",
    "KINDS",
    "KIND_HUMAN",
    "KIND_SERVICE",
    "LastAdminError",
    "LoginOutcome",
    "LOGIN_BAD_PASSWORD",
    "LOGIN_DISABLED",
    "LOGIN_MALFORMED",
    "LOGIN_SUCCESS",
    "LOGIN_UNKNOWN",
    "MAX_PASSWORD_CHARS",
    "MIN_PASSWORD_CHARS",
    "Principal",
    "ROLES",
    "ROLE_ADMIN",
    "ROLE_OBSERVER",
    "ROLE_OPERATOR",
    "ROLE_SCOPES",
    "SCHEMA_VERSION",
    "SCOPE_ACCOUNTS",
    "SCOPE_OPERATE",
    "SCOPE_READ",
    "SERVICE_ROLE",
    "SERVICE_TOKEN_PREFIX",
    "canonical_username",
    "looks_like_service_token",
    "service_token_digest",
]
