# pns/runtime/siwc_profile.py — SIWC (Sign in with ChatGPT) profile storage, OIDC verification & refresh
#
# Authority for `data/settings/siwc_profiles.json` (version 1) and `data/settings/siwc_host.id`.
# Plaintext OAuth tokens live ONLY on disk in `siwc_profiles.json` (0600, atomic durable_write)
# and are wrapped in `Secret` / `SiwcSecret` in memory. Error messages, logs, and public
# projections never include raw tokens or raw OAuth responses.
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import hmac
import http.client
import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from pns.runtime.provider_settings import ProviderSettingsError, Secret
from pns.runtime.secret_values import register_values
from pns.runtime.settings_files import durable_unlink, durable_write

SIWC_PROFILES_FILE = "siwc_profiles.json"
SIWC_HOST_ID_FILE = "siwc_host.id"
SIWC_PROFILES_VERSION = 1
DEFAULT_PROFILE_ID = "default"

SIWC_ISSUER = "https://auth.openai.com"
SIWC_AUTHORIZE_URL = "https://auth.openai.com/api/accounts/authorize"
SIWC_TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
SIWC_JWKS_URL = "https://auth.openai.com/.well-known/jwks.json"
SIWC_RESOURCE = "https://api.openai.com/v1"

SIWC_DYNAMIC_CLIENT_ID = "dynamic_agent_client"
SIWC_AGENT_NAME_HINT = "Starlight-PNS"
SIWC_REQUIRED_DIRECT_SCOPE = "chatgpt.tokens.use.direct"
SIWC_DEFAULT_SCOPES = (
    "openid",
    "profile",
    "email",
    "offline_access",
    "resource.invoke",
    SIWC_REQUIRED_DIRECT_SCOPE,
)
SIWC_DEFAULT_MODEL = "gpt-5.6-luna"

REFRESH_SKEW_SECONDS = 60
MIN_EXPIRES_IN_SECONDS = REFRESH_SKEW_SECONDS + 60
MAX_EXPIRES_IN_SECONDS = 30 * 24 * 3600
REFRESH_BACKOFF_BASE_SECONDS = 15.0
REFRESH_BACKOFF_MAX_SECONDS = 300.0
ID_TOKEN_CLOCK_SKEW_SECONDS = 60
MAX_OAUTH_RESPONSE_BYTES = 1024 * 1024

# ASN.1 DER DigestInfo prefix for SHA-256 (RFC 8017 §9.2)
_SHA256_DIGEST_INFO_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")

# Process-local per-path locks: _PATH_LOCKS serializes in-flight refresh POSTs,
# _WRITE_LOCKS serializes disk mutations (refresh commit vs delete_profile).
_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: Dict[str, threading.Lock] = {}
_WRITE_LOCKS: Dict[str, threading.RLock] = {}
_LOGOUT_EPOCHS: Dict[str, int] = {}


class SiwcAuthError(ProviderSettingsError):
    """ID token verification or OAuth validation failed (fixed message, no token leakage)."""


class SiwcRefreshError(RuntimeError):
    """OAuth token refresh failed (fixed message, no raw token or response leakage)."""


def _path_key(settings_dir: Path) -> str:
    return str(Path(settings_dir).resolve())


def _lock_for(settings_dir: Path) -> threading.Lock:
    key = _path_key(settings_dir)
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


def _write_lock_for(settings_dir: Path) -> threading.RLock:
    key = _path_key(settings_dir)
    with _LOCKS_GUARD:
        lock = _WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _WRITE_LOCKS[key] = lock
        return lock


def _logout_epoch(settings_dir: Path) -> int:
    key = _path_key(settings_dir)
    with _LOCKS_GUARD:
        return _LOGOUT_EPOCHS.get(key, 0)


def _bump_logout_epoch(settings_dir: Path) -> int:
    key = _path_key(settings_dir)
    with _LOCKS_GUARD:
        val = _LOGOUT_EPOCHS.get(key, 0) + 1
        _LOGOUT_EPOCHS[key] = val
        return val


def _token_fingerprint(token: str) -> str:
    """Irreversible short fingerprint of a refresh token for binding persisted backoff."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _utc_now(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return _utc_now(dt).isoformat()


def _parse_utc(raw: str, *, field_name: str) -> datetime:
    if not isinstance(raw, str) or not raw:
        raise ProviderSettingsError(f"siwc_profiles.json 字段 {field_name} 不合法")
    text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        # astimezone() raises OverflowError for values that parse but fall outside the
        # datetime range once shifted to UTC (e.g. 0001-01-01T00:00:00+01:00).
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ProviderSettingsError(f"siwc_profiles.json 字段 {field_name} 时间格式不合法") from None


def mask_email(email: Optional[str]) -> Optional[str]:
    if not email or "@" not in email:
        return None
    local, domain = email.split("@", 1)
    if not local or not domain:
        return None
    return f"{local[0]}***@{domain}"


# ── Host ID ──────────────────────────────────────────────────────────────


def _is_valid_host_id(value: str) -> bool:
    if not value or "\n" in value or "\r" in value or not value.startswith("urn:uuid:"):
        return False
    raw_uuid = value[len("urn:uuid:"):]
    try:
        parsed = uuid.UUID(raw_uuid)
    except ValueError:
        return False
    return str(parsed) == raw_uuid.lower()


def ensure_host_id(settings_dir: Path) -> str:
    """Read or generate a stable ext_agent_host_id in `data/settings/siwc_host.id`."""
    settings_dir = Path(settings_dir)
    path = settings_dir / SIWC_HOST_ID_FILE
    if path.exists():
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            raise ProviderSettingsError("siwc_host.id 读不出来") from None
        if not _is_valid_host_id(text):
            raise ProviderSettingsError("siwc_host.id 内容不合法（应为单行 urn:uuid:...）")
        return text
    host_id = f"urn:uuid:{uuid.uuid4()}"
    durable_write(path, (host_id + "\n").encode("utf-8"), anchor=settings_dir.parent)
    return host_id


# ── Pure-Python RS256 JWS / OIDC ID Token Verification ───────────────────


def _b64url_decode(segment: str) -> bytes:
    if not isinstance(segment, str) or not segment:
        raise SiwcAuthError("ID token 格式不合法")
    padding = "=" * ((4 - len(segment) % 4) % 4)
    try:
        return base64.urlsafe_b64decode(segment + padding)
    except Exception:
        raise SiwcAuthError("ID token base64 解码失败") from None


def _verify_rs256_signature(signing_input: bytes, signature: bytes, jwk: Mapping[str, Any]) -> bool:
    """Verify RSASSA-PKCS1-v1_5 with SHA-256 using JWK (n, e) in pure Python."""
    if jwk.get("kty") != "RSA":
        return False
    n_raw = jwk.get("n")
    e_raw = jwk.get("e")
    if not isinstance(n_raw, str) or not isinstance(e_raw, str):
        return False
    n_bytes = _b64url_decode(n_raw)
    e_bytes = _b64url_decode(e_raw)
    n = int.from_bytes(n_bytes, "big")
    e = int.from_bytes(e_bytes, "big")
    k = (n.bit_length() + 7) // 8
    if k < 128 or len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    m = pow(s, e, n)
    em = m.to_bytes(k, "big")

    digest = hashlib.sha256(signing_input).digest()
    t = _SHA256_DIGEST_INFO_PREFIX + digest
    ps_len = k - len(t) - 3
    if ps_len < 8:
        return False
    expected_em = b"\x00\x01" + (b"\xff" * ps_len) + b"\x00" + t
    return hmac.compare_digest(em, expected_em)


def verify_id_token(
    id_token: str,
    *,
    expected_issuer: str,
    expected_audience: str,
    jwks: Mapping[str, Any],
    expected_nonce: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Verify OIDC ID token signature (RS256 via JWKS) and core claims."""
    if not isinstance(id_token, str):
        raise SiwcAuthError("缺少 ID token")
    parts = id_token.split(".")
    if len(parts) != 3:
        raise SiwcAuthError("ID token 结构不合法")
    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        raise SiwcAuthError("ID token JSON 解析失败") from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise SiwcAuthError("ID token 负载不是对象")
    if header.get("alg") != "RS256":
        raise SiwcAuthError("ID token 签名算法不受支持")

    keys = jwks.get("keys") if isinstance(jwks, Mapping) else None
    if not isinstance(keys, list) or not keys:
        raise SiwcAuthError("JWKS 为空或格式不合法")

    kid = header.get("kid")
    candidates = [
        k for k in keys
        if isinstance(k, Mapping)
        and k.get("kty") == "RSA"
        and (k.get("use") in (None, "sig"))
        and (kid is None or k.get("kid") == kid)
    ]
    if not candidates:
        raise SiwcAuthError("在 JWKS 中找不到匹配的签名公钥")

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = _b64url_decode(sig_b64)
    if not any(_verify_rs256_signature(signing_input, signature, jwk) for jwk in candidates):
        raise SiwcAuthError("ID token 签名校验失败")

    if claims.get("iss") != expected_issuer:
        raise SiwcAuthError("ID token issuer 不匹配")

    aud = claims.get("aud")
    azp = claims.get("azp")
    if isinstance(aud, str):
        aud_ok = aud == expected_audience
        if azp is not None and azp != expected_audience:
            aud_ok = False
    elif isinstance(aud, list) and all(isinstance(a, str) for a in aud):
        aud_ok = expected_audience in aud
        if len(aud) > 1:
            aud_ok = aud_ok and (azp == expected_audience)
        elif azp is not None and azp != expected_audience:
            aud_ok = False
    else:
        aud_ok = False
    if not aud_ok:
        raise SiwcAuthError("ID token audience 不匹配")

    exp = claims.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
        raise SiwcAuthError("ID token 缺少有效 exp")
    now_ts = _utc_now(now).timestamp()
    if exp <= now_ts - ID_TOKEN_CLOCK_SKEW_SECONDS:
        raise SiwcAuthError("ID token 已过期")

    if expected_nonce is not None:
        token_nonce = claims.get("nonce")
        if not isinstance(token_nonce, str) or not hmac.compare_digest(token_nonce, expected_nonce):
            raise SiwcAuthError("ID token nonce 不匹配")

    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise SiwcAuthError("ID token 缺少有效 sub")

    return claims


# ── Profile Data Model & Persistence ─────────────────────────────────────


@dataclass(frozen=True)
class SiwcProfile:
    profile_id: str
    email: Optional[str]
    issuer: str
    subject: str
    client_id: str
    ext_agent_host_id: str
    id_token: Secret
    access_token: Secret
    refresh_token: Secret
    token_type: str
    expires_at: str
    scopes: Tuple[str, ...]
    model: str
    saved_at: str
    refresh_backoff_until: Optional[str] = None
    refresh_backoff_failures: int = 0
    refresh_backoff_token_fp: Optional[str] = None

    @property
    def has_direct_scope(self) -> bool:
        return SIWC_REQUIRED_DIRECT_SCOPE in self.scopes

    @property
    def email_hint(self) -> Optional[str]:
        return mask_email(self.email)

    @property
    def subject_fingerprint(self) -> str:
        """Irreversible short fingerprint of (issuer, subject) for drift comparison."""
        raw = f"{self.issuer}\x00{self.subject}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def is_expired(
        self,
        *,
        now: Optional[datetime] = None,
        skew_seconds: int = 0,
    ) -> bool:
        exp = _parse_utc(self.expires_at, field_name="expires_at")
        cutoff = _utc_now(now) + timedelta(seconds=skew_seconds)
        return exp <= cutoff

    def needs_refresh(self, *, now: Optional[datetime] = None) -> bool:
        """Whether reveal() must redeem the refresh token before handing out the access token.

        With a refresh token, refresh REFRESH_SKEW_SECONDS early. Without one, an access
        token that has not actually expired is still used as-is: the public view and
        can_infer() call it available, so reveal() must not fail on it either.
        """
        if self.refresh_token:
            return self.is_expired(now=now, skew_seconds=REFRESH_SKEW_SECONDS)
        return self.is_expired(now=now)

    def can_infer(self, *, now: Optional[datetime] = None) -> bool:
        if not self.has_direct_scope:
            return False
        if not self.access_token and not self.refresh_token:
            return False
        if not self.is_expired(now=now):
            return bool(self.access_token)
        return bool(self.refresh_token)

    def public_dict(self, *, now: Optional[datetime] = None) -> Dict[str, Any]:
        scopes_ok = self.has_direct_scope
        expired = self.is_expired(now=now)
        has_refresh = bool(self.refresh_token)
        available = scopes_ok and ((not expired and bool(self.access_token)) or has_refresh)
        problem: Optional[str] = None
        if not scopes_ok:
            problem = "已登录但未授予 chatgpt.tokens.use.direct 权限"
        elif expired and not has_refresh:
            problem = "ChatGPT 套餐令牌已过期且无法刷新，请重新运行 scripts/siwc_connect.py"
        return {
            "connected": True,
            "available": available,
            "has_token": bool(self.access_token),
            "token_hint": None,
            "email_hint": self.email_hint,
            "subject_fingerprint": self.subject_fingerprint,
            "expires_at": self.expires_at,
            "scopes_ok": scopes_ok,
            "model": self.model,
            "problem": problem,
        }

    def to_file_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "email": self.email,
            "issuer": self.issuer,
            "subject": self.subject,
            "client_id": self.client_id,
            "ext_agent_host_id": self.ext_agent_host_id,
            "id_token": self.id_token.reveal(),
            "access_token": self.access_token.reveal(),
            "refresh_token": self.refresh_token.reveal(),
            "token_type": self.token_type,
            "expires_at": self.expires_at,
            "scopes": list(self.scopes),
            "model": self.model,
            "saved_at": self.saved_at,
        }
        if (
            self.refresh_backoff_until is not None
            or self.refresh_backoff_failures > 0
            or self.refresh_backoff_token_fp is not None
        ):
            payload["refresh_backoff_until"] = self.refresh_backoff_until
            payload["refresh_backoff_failures"] = self.refresh_backoff_failures
            payload["refresh_backoff_token_fp"] = self.refresh_backoff_token_fp
        return payload


@dataclass(frozen=True)
class SiwcProfilesDocument:
    version: int
    host_id: str
    profiles: Dict[str, SiwcProfile]


def _parse_profile(profile_id: str, raw: Any) -> SiwcProfile:
    if not isinstance(raw, dict):
        raise ProviderSettingsError("siwc_profiles.json 的 profile 必须是对象")
    for req in ("issuer", "subject", "client_id", "ext_agent_host_id", "access_token", "expires_at"):
        val = raw.get(req)
        if not isinstance(val, str) or not val:
            raise ProviderSettingsError(f"siwc_profiles.json 缺少字段 {req}")
    _parse_utc(raw["expires_at"], field_name="expires_at")
    saved_at = raw.get("saved_at")
    if not isinstance(saved_at, str) or not saved_at:
        raise ProviderSettingsError("siwc_profiles.json 缺少字段 saved_at")
    _parse_utc(saved_at, field_name="saved_at")

    email = raw.get("email")
    if email is not None and not isinstance(email, str):
        raise ProviderSettingsError("siwc_profiles.json 字段 email 不合法")

    id_token_raw = raw.get("id_token", "")
    refresh_raw = raw.get("refresh_token", "")
    if not isinstance(id_token_raw, str) or not isinstance(refresh_raw, str):
        raise ProviderSettingsError("siwc_profiles.json 令牌字段不合法")

    token_type = raw.get("token_type", "Bearer")
    if not isinstance(token_type, str) or not token_type:
        raise ProviderSettingsError("siwc_profiles.json 字段 token_type 不合法")

    scopes_raw = raw.get("scopes")
    if not isinstance(scopes_raw, list) or not all(isinstance(s, str) for s in scopes_raw):
        raise ProviderSettingsError("siwc_profiles.json 字段 scopes 不合法")

    model = raw.get("model") or SIWC_DEFAULT_MODEL
    if not isinstance(model, str) or not model.strip():
        raise ProviderSettingsError("siwc_profiles.json 字段 model 不合法")

    backoff_until = raw.get("refresh_backoff_until")
    if backoff_until is not None:
        _parse_utc(backoff_until, field_name="refresh_backoff_until")

    backoff_failures = raw.get("refresh_backoff_failures", 0)
    if isinstance(backoff_failures, bool) or not isinstance(backoff_failures, int) or backoff_failures < 0:
        raise ProviderSettingsError("siwc_profiles.json 字段 refresh_backoff_failures 不合法")

    backoff_token_fp = raw.get("refresh_backoff_token_fp")
    if backoff_token_fp is not None and (not isinstance(backoff_token_fp, str) or not backoff_token_fp):
        raise ProviderSettingsError("siwc_profiles.json 字段 refresh_backoff_token_fp 不合法")

    # Same contract as panel card keys: every token read from disk joins the process
    # log redactor before it can reach a client, an exception or a log line.
    register_values((raw["access_token"], refresh_raw, id_token_raw))

    return SiwcProfile(
        profile_id=profile_id,
        email=email,
        issuer=raw["issuer"],
        subject=raw["subject"],
        client_id=raw["client_id"],
        ext_agent_host_id=raw["ext_agent_host_id"],
        id_token=Secret(id_token_raw),
        access_token=Secret(raw["access_token"]),
        refresh_token=Secret(refresh_raw),
        token_type=token_type,
        expires_at=raw["expires_at"],
        scopes=tuple(scopes_raw),
        model=model.strip(),
        saved_at=saved_at,
        refresh_backoff_until=backoff_until,
        refresh_backoff_failures=backoff_failures,
        refresh_backoff_token_fp=backoff_token_fp,
    )


def read_profiles(settings_dir: Path) -> Optional[SiwcProfilesDocument]:
    """Read `siwc_profiles.json`. Returns None if absent; raises ProviderSettingsError if corrupted."""
    path = Path(settings_dir) / SIWC_PROFILES_FILE
    if not path.exists():
        return None
    try:
        raw_bytes = path.read_bytes()
        data = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        # ValueError covers JSONDecodeError, UnicodeDecodeError and integer literals past
        # the int-string conversion limit; RecursionError covers pathological nesting.
        raise ProviderSettingsError("siwc_profiles.json 读不出来或 JSON 已损坏") from None
    try:
        # json.loads accepts lone surrogate escapes ("\ud800"); they only fail later when a
        # response is encoded. Reject them here, keys and nested values included.
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    except (UnicodeEncodeError, ValueError, RecursionError):
        raise ProviderSettingsError("siwc_profiles.json 含有无法编码的字符") from None

    if not isinstance(data, dict):
        raise ProviderSettingsError("siwc_profiles.json 顶层必须是对象")
    version = data.get("version")
    if version != SIWC_PROFILES_VERSION:
        raise ProviderSettingsError("siwc_profiles.json 版本不受支持")
    host_id = data.get("host_id")
    if not isinstance(host_id, str) or not host_id:
        raise ProviderSettingsError("siwc_profiles.json 缺少字段 host_id")
    raw_profiles = data.get("profiles")
    if not isinstance(raw_profiles, dict):
        raise ProviderSettingsError("siwc_profiles.json 缺少字段 profiles")

    profiles: Dict[str, SiwcProfile] = {}
    for pid, praw in raw_profiles.items():
        if not isinstance(pid, str) or not pid:
            raise ProviderSettingsError("siwc_profiles.json 的 profile id 不合法")
        profiles[pid] = _parse_profile(pid, praw)

    return SiwcProfilesDocument(version=version, host_id=host_id, profiles=profiles)


def load_profile(
    settings_dir: Path,
    profile_id: str = DEFAULT_PROFILE_ID,
) -> Optional[SiwcProfile]:
    doc = read_profiles(settings_dir)
    if doc is None:
        return None
    return doc.profiles.get(profile_id)


def save_profile(
    settings_dir: Path,
    profile: SiwcProfile,
    *,
    host_id: str,
) -> None:
    """Atomically persist a SIWC profile. Refuses to overwrite corrupted file or mismatched sub."""
    settings_dir = Path(settings_dir)
    existing_doc = read_profiles(settings_dir)
    profiles: Dict[str, SiwcProfile] = {}
    if existing_doc is not None:
        profiles.update(existing_doc.profiles)
        old = profiles.get(profile.profile_id)
        if old is not None and old.subject != profile.subject:
            raise SiwcAuthError(
                "返回的账户身份（sub）与当前已连接的 SIWC 账户不一致，请先执行 logout 再重新连接"
            )
    profiles[profile.profile_id] = profile
    # Never write a file this module cannot read back: same checks as read_profiles().
    _parse_profile(profile.profile_id, profile.to_file_dict())
    payload_dict = {
        "version": SIWC_PROFILES_VERSION,
        "host_id": host_id,
        "profiles": {pid: p.to_file_dict() for pid, p in profiles.items()},
    }
    payload = (json.dumps(payload_dict, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    durable_write(
        settings_dir / SIWC_PROFILES_FILE,
        payload,
        anchor=settings_dir.parent,
    )


_FILE_MUTEX_HELD = threading.local()

# Upper bound on waiting for another process's cross-process lock. A holder is normally
# done well inside one token refresh (HTTP timeout 20 s); a holder stuck past this must
# not keep the caller (and the provider switch gate it may hold) waiting forever.
FILE_MUTEX_TIMEOUT_SECONDS = 45.0
_FILE_MUTEX_POLL_MAX_SECONDS = 0.5


LOCK_FILE_NAME = ".siwc_profiles.lock"


class _PosixLock:
    def __init__(self, fcntl_mod: Any) -> None:
        self._fcntl = fcntl_mod

    def try_acquire(self, fd: int) -> bool:
        try:
            self._fcntl.flock(fd, self._fcntl.LOCK_EX | self._fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def release(self, fd: int) -> None:
        self._fcntl.flock(fd, self._fcntl.LOCK_UN)


_WINDOWS_CONTENTION_ERRNOS = frozenset({13, 36})


class _WindowsLock:
    """msvcrt byte-range lock on byte 0 of the lock file (a range past EOF is allowed)."""

    def __init__(self, msvcrt_mod: Any) -> None:
        self._msvcrt = msvcrt_mod

    def try_acquire(self, fd: int) -> bool:
        import os

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            self._msvcrt.locking(fd, self._msvcrt.LK_NBLCK, 1)
        except OSError as e:
            # Held by someone else: the CRT reports EACCES or EDEADLOCK (36). Anything
            # else is not contention and must not be retried for the whole budget.
            if e.errno in _WINDOWS_CONTENTION_ERRNOS:
                return False
            raise
        return True

    def release(self, fd: int) -> None:
        import os

        os.lseek(fd, 0, os.SEEK_SET)
        self._msvcrt.locking(fd, self._msvcrt.LK_UNLCK, 1)


def _lock_backend() -> Any:
    try:
        import fcntl  # type: ignore[import-not-found]
    except ImportError:
        pass
    else:
        return _PosixLock(fcntl)
    try:
        import msvcrt  # type: ignore[import-not-found]
    except ImportError:
        return None
    return _WindowsLock(msvcrt)


def _open_lock_file(lock_path: Path) -> int:
    """Open (creating if needed) the lock file READ-ONLY.

    Neither flock() nor msvcrt.locking() needs write access, so a lock file created by
    another user (say `siwc_connect.py` run on the Docker host as a different UID than
    the container) stays usable as long as it is readable. The file never holds data.
    """
    import os

    flags = os.O_RDONLY | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    return os.open(lock_path, flags, 0o644)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SiwcRefreshError(
            "等待 siwc_profiles 锁超时（另一个进程或请求长时间占用），已中止本次凭据变更"
        )
    return remaining


@contextmanager
def _acquire(lock: Any, deadline: float):
    if not lock.acquire(timeout=_remaining(deadline)):
        raise SiwcRefreshError(
            "等待 siwc_profiles 锁超时（另一个进程或请求长时间占用），已中止本次凭据变更"
        )
    try:
        yield
    finally:
        lock.release()


@contextmanager
def _file_mutex(settings_dir: Path, *, deadline: Optional[float] = None):
    """Cross-process advisory lock (flock on POSIX, msvcrt on Windows) layered under _lock_for.

    Re-entrant within a thread: flock() locks per open file description, so a second
    open() of the lock file in a thread that already holds it would block forever.
    Other threads are kept out by the per-path _write_lock_for RLock taken first.
    A platform with neither backend, or a settings directory that does not exist,
    fails closed: callers create the directory (login) or return early (refresh,
    logout) before taking the lock, so no credential change runs unlocked.
    """
    import os

    if deadline is None:
        deadline = time.monotonic() + FILE_MUTEX_TIMEOUT_SECONDS
    lock_dir = Path(settings_dir)
    key = _path_key(lock_dir)
    held = getattr(_FILE_MUTEX_HELD, "paths", None)
    if held is None:
        held = _FILE_MUTEX_HELD.paths = {}
    if held.get(key, 0):
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    backend = _lock_backend()
    if backend is None:
        raise SiwcRefreshError("当前平台不支持跨进程文件锁，已中止本次凭据变更")
    if not lock_dir.is_dir():
        raise SiwcRefreshError("siwc 设置目录不存在，已中止本次凭据变更")
    try:
        fd = _open_lock_file(lock_dir / LOCK_FILE_NAME)
    except OSError:
        raise SiwcRefreshError("无法打开 siwc_profiles 锁文件，已中止本次凭据变更") from None
    try:
        delay = 0.01
        while True:
            try:
                acquired = backend.try_acquire(fd)
            except OSError:
                raise SiwcRefreshError("siwc_profiles 锁文件无法加锁，已中止本次凭据变更") from None
            if acquired:
                break
            remaining = _remaining(deadline)
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, _FILE_MUTEX_POLL_MAX_SECONDS)
        held[key] = 1
        try:
            yield
        finally:
            held[key] = 0
            try:
                backend.release(fd)
            except OSError:
                pass  # closing the descriptor below drops the lock as well
    finally:
        os.close(fd)


@contextmanager
def _profile_locks(settings_dir: Path, *, serialize_refresh: bool = False):
    """Every layer guarding a credential change, under ONE deadline.

    Process-local locks used to wait without limit before the file lock's budget even
    started, so a slow refresh in this process could pin a second caller (and the
    provider switch gate it holds) forever.
    """
    deadline = time.monotonic() + FILE_MUTEX_TIMEOUT_SECONDS
    if serialize_refresh:
        with _acquire(_lock_for(settings_dir), deadline), _acquire(
            _write_lock_for(settings_dir), deadline
        ), _file_mutex(settings_dir, deadline=deadline):
            yield
    else:
        with _acquire(_write_lock_for(settings_dir), deadline), _file_mutex(
            settings_dir, deadline=deadline
        ):
            yield


def save_login_profile(settings_dir: Path, profile: SiwcProfile, *, host_id: str) -> None:
    """Persist a freshly logged-in profile under the same locks as refresh and logout.

    Without the lock, a refresh already in flight in the server could commit after the
    login and overwrite the new tokens with ones from the previous token family.
    Formal re-login always clears any persisted refresh cooldown.
    """
    settings_dir = Path(settings_dir)
    settings_dir.mkdir(parents=True, exist_ok=True)
    clean_profile = replace(
        profile,
        refresh_backoff_until=None,
        refresh_backoff_failures=0,
        refresh_backoff_token_fp=None,
    )
    with _profile_locks(settings_dir):
        save_profile(settings_dir, clean_profile, host_id=host_id)


def delete_profile(settings_dir: Path) -> bool:
    """Delete `siwc_profiles.json` (keeps `siwc_host.id`, does not touch `provider.json`)."""
    settings_dir = Path(settings_dir)
    _bump_logout_epoch(settings_dir)
    if not settings_dir.is_dir():
        return False
    with _profile_locks(settings_dir):
        path = settings_dir / SIWC_PROFILES_FILE
        existed = path.exists()
        durable_unlink(path)
        return existed


def disconnected_public_dict(*, model: str = SIWC_DEFAULT_MODEL) -> Dict[str, Any]:
    return {
        "connected": False,
        "available": False,
        "has_token": False,
        "token_hint": None,
        "email_hint": None,
        "subject_fingerprint": None,
        "expires_at": None,
        "scopes_ok": False,
        "model": model,
        "problem": "未连接 ChatGPT 套餐，请运行 python scripts/siwc_connect.py",
    }


def broken_public_dict(*, model: str = SIWC_DEFAULT_MODEL) -> Dict[str, Any]:
    """`siwc_profiles.json` exists but cannot be parsed: unavailable, never treated as empty."""
    return {
        "connected": False,
        "available": False,
        "has_token": False,
        "token_hint": None,
        "email_hint": None,
        "subject_fingerprint": None,
        "expires_at": None,
        "scopes_ok": False,
        "model": model,
        "problem": (
            "siwc_profiles.json 损坏或版本不受支持；请在服务器上核对，"
            "必要时删除该文件后重新运行 python scripts/siwc_connect.py"
        ),
    }


def public_projection(
    settings_dir: Path,
    *,
    profile_id: str = DEFAULT_PROFILE_ID,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    profile = load_profile(settings_dir, profile_id=profile_id)
    if profile is None:
        return disconnected_public_dict()
    return profile.public_dict(now=now)


# ── HTTP Helpers & Token Refresh ─────────────────────────────────────────


class _ResponseTooLarge(Exception):
    """Internal signal that an OAuth/JWKS HTTP body exceeded MAX_OAUTH_RESPONSE_BYTES."""


def _read_bounded_bytes(stream: Any, max_bytes: int = MAX_OAUTH_RESPONSE_BYTES) -> bytes:
    data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise _ResponseTooLarge()
    return bytes(data)


def default_http_post_form(url: str, form: Mapping[str, str], timeout: float = 20.0) -> Tuple[int, Dict[str, Any]]:
    body = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            raw = _read_bounded_bytes(resp).decode("utf-8", errors="replace")
    except _ResponseTooLarge:
        raise SiwcRefreshError("OpenAI 授权服务器响应过大") from None
    except urllib.error.HTTPError as e:
        status = e.code
        try:
            raw = _read_bounded_bytes(e).decode("utf-8", errors="replace") if e.fp is not None else ""
        except (_ResponseTooLarge, OSError, http.client.HTTPException):
            raw = ""
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        raise SiwcRefreshError("无法连接到 OpenAI 授权服务器") from e
    try:
        parsed = json.loads(raw) if raw else {}
    except (ValueError, RecursionError):
        # ValueError covers JSONDecodeError and integer literals past int_max_str_digits;
        # RecursionError covers pathologically deep JSON.
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}


def default_fetch_jwks(url: str = SIWC_JWKS_URL, timeout: float = 15.0) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = _read_bounded_bytes(resp)
    except _ResponseTooLarge:
        raise SiwcAuthError("OpenAI JWKS 响应过大") from None
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        raise SiwcAuthError("无法获取 OpenAI JWKS 公钥") from e
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, RecursionError):
        # ValueError covers UnicodeDecodeError, JSONDecodeError, and huge integer literals;
        # RecursionError covers pathologically deep JSON.
        raise SiwcAuthError("OpenAI JWKS 响应不是合法 JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
        raise SiwcAuthError("OpenAI JWKS 响应格式不合法")
    return data


def expires_at_from_payload(
    ts_now: datetime,
    raw_expires_in: Any,
    *,
    default_seconds: int = 3600,
    error_cls: type[Exception] = SiwcAuthError,
) -> str:
    """Compute an ISO-8601 UTC expiry timestamp from an OAuth `expires_in` field.

    Abnormally short or non-positive finite numeric values (< `MIN_EXPIRES_IN_SECONDS`)
    are rejected rather than extended past their real lifetime. Excessively large finite
    values are clamped down to `MAX_EXPIRES_IN_SECONDS`.
    """
    seconds: float = float(default_seconds)
    if not isinstance(raw_expires_in, bool) and isinstance(raw_expires_in, (int, float)):
        try:
            candidate = float(raw_expires_in)
        except OverflowError:
            candidate = float("nan")
        if math.isfinite(candidate):
            if candidate < MIN_EXPIRES_IN_SECONDS:
                raise error_cls("令牌响应的 expires_in 过短，已拒绝")
            seconds = min(candidate, float(MAX_EXPIRES_IN_SECONDS))
    try:
        return _format_utc(ts_now + timedelta(seconds=seconds))
    except OverflowError:
        return _format_utc(ts_now + timedelta(seconds=default_seconds))


def _parse_scopes(raw_scope: Any, fallback: Tuple[str, ...]) -> Tuple[str, ...]:
    if raw_scope is None:
        return fallback
    if isinstance(raw_scope, str):
        return tuple(sorted(set(raw_scope.split())))
    if isinstance(raw_scope, list) and all(isinstance(s, str) for s in raw_scope):
        return tuple(sorted(set(raw_scope)))
    return fallback


def refresh_profile(
    settings_dir: Path,
    *,
    profile_id: str = DEFAULT_PROFILE_ID,
    force: bool = False,
    http_post: Callable[[str, Mapping[str, str]], Tuple[int, Dict[str, Any]]] = default_http_post_form,
    jwks_fetcher: Callable[[], Mapping[str, Any]] = default_fetch_jwks,
    now: Optional[datetime] = None,
) -> SiwcProfile:
    """Refresh OAuth tokens for `profile_id` and atomically rotate them on disk.

    The cross-process file lock is held from reading the stored refresh token until the
    rotated tokens are committed. Refresh tokens rotate on use: if another process (the
    server, or `siwc_connect.py refresh`) could read the same token while this POST is in
    flight, both would redeem it, and a reused refresh token can be rejected or revoke the
    whole token family. Under the lock, a caller that finds the stored token already fresh
    returns it without a second POST.
    """
    settings_dir = Path(settings_dir)
    if not settings_dir.is_dir():
        raise SiwcRefreshError("ChatGPT 套餐未连接，无法刷新令牌")
    with _profile_locks(settings_dir, serialize_refresh=True):
        epoch_before = _logout_epoch(settings_dir)
        doc = read_profiles(settings_dir)
        if doc is None or profile_id not in doc.profiles:
            raise SiwcRefreshError("ChatGPT 套餐未连接，无法刷新令牌")
        current = doc.profiles[profile_id]
        if not force and not current.needs_refresh(now=now):
            return current
        refresh_tok = current.refresh_token.reveal()
        if not refresh_tok:
            raise SiwcRefreshError("缺少 refresh_token，请重新运行 scripts/siwc_connect.py")

        ts_start = _utc_now(now)
        current_rt_fp = _token_fingerprint(refresh_tok)
        backoff_applies = (
            current.refresh_backoff_token_fp is None
            or current.refresh_backoff_token_fp == current_rt_fp
        )
        if current.refresh_backoff_until is not None and backoff_applies:
            backoff_until = _parse_utc(
                current.refresh_backoff_until, field_name="refresh_backoff_until"
            )
            if ts_start < backoff_until:
                raise SiwcRefreshError("令牌刷新正处于冷却期，请稍后重试")

        def _check_commit_preconditions() -> None:
            # The locks above are still held, so no other writer can have touched the file since
            # `doc` was read. These checks guard same-process logout (epoch) and a file removed
            # or replaced by a writer that does not take the lock.
            if _logout_epoch(settings_dir) != epoch_before:
                raise SiwcRefreshError("刷新期间凭据已登出，放弃写入")
            live_doc = read_profiles(settings_dir)
            if live_doc is None or profile_id not in live_doc.profiles:
                raise SiwcRefreshError("刷新期间凭据已被删除，放弃写入")
            if live_doc.profiles[profile_id].subject != current.subject:
                raise SiwcRefreshError("刷新期间本地账户已变更，放弃写入")

        def _persist_failure_backoff(
            *,
            rotated_refresh: Optional[str] = None,
            preserve_rt: bool = False,
        ) -> None:
            """Record cross-process exponential cooldown on disk starting from failure
            completion time, optionally preserving ONLY a rotated refresh_token while
            keeping old access_token/id_token/scopes and expired state."""
            try:
                _check_commit_preconditions()
                ts_done = _utc_now(now)
                prev_failures = current.refresh_backoff_failures if backoff_applies else 0
                failures = prev_failures + 1
                delay = min(
                    REFRESH_BACKOFF_BASE_SECONDS * (2 ** (failures - 1)),
                    REFRESH_BACKOFF_MAX_SECONDS,
                )
                next_allowed = _format_utc(ts_done + timedelta(seconds=delay))
                if (
                    preserve_rt
                    and isinstance(rotated_refresh, str)
                    and rotated_refresh
                    and rotated_refresh != refresh_tok
                ):
                    effective_rt_secret = Secret(rotated_refresh)
                    effective_rt_fp = _token_fingerprint(rotated_refresh)
                    effective_expires_at = (
                        current.expires_at
                        if current.is_expired(now=ts_done)
                        else _format_utc(ts_done)
                    )
                else:
                    effective_rt_secret = current.refresh_token
                    effective_rt_fp = current_rt_fp
                    effective_expires_at = current.expires_at
                failed_state = replace(
                    current,
                    refresh_token=effective_rt_secret,
                    expires_at=effective_expires_at,
                    saved_at=_format_utc(ts_done),
                    refresh_backoff_until=next_allowed,
                    refresh_backoff_failures=failures,
                    refresh_backoff_token_fp=effective_rt_fp,
                )
                save_profile(settings_dir, failed_state, host_id=doc.host_id)
            except Exception:
                pass

        try:
            status, payload = http_post(
                SIWC_TOKEN_URL,
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_tok,
                    "client_id": current.client_id,
                    "resource": SIWC_RESOURCE,
                },
            )
        except Exception:
            _persist_failure_backoff(preserve_rt=False)
            raise
        if status != 200:
            _persist_failure_backoff(preserve_rt=False)
            raise SiwcRefreshError("ChatGPT 套餐令牌刷新被拒绝，请重新运行 scripts/siwc_connect.py")

        new_access = payload.get("access_token")
        if not isinstance(new_access, str) or not new_access:
            _persist_failure_backoff(preserve_rt=False)
            raise SiwcRefreshError("令牌刷新响应缺少 access_token")
        register_values(
            value
            for value in (new_access, payload.get("refresh_token"), payload.get("id_token"))
            if isinstance(value, str)
        )

        new_refresh = payload.get("refresh_token")
        refresh_secret = (
            Secret(new_refresh)
            if isinstance(new_refresh, str) and new_refresh
            else current.refresh_token
        )

        new_id_token = payload.get("id_token")
        id_secret = current.id_token
        email = current.email
        if isinstance(new_id_token, str) and new_id_token:
            try:
                jwks = jwks_fetcher()
            except Exception:
                # Upstream has already redeemed `refresh_tok` and may have invalidated it.
                # Durably preserve ONLY a rotated refresh_token AND persist cross-process
                # cooldown from completion time while keeping the profile expired/unverified.
                _persist_failure_backoff(rotated_refresh=new_refresh, preserve_rt=True)
                raise
            try:
                claims = verify_id_token(
                    new_id_token,
                    expected_issuer=current.issuer,
                    expected_audience=current.client_id,
                    jwks=jwks,
                    now=_utc_now(now),
                )
            except Exception:
                _persist_failure_backoff(preserve_rt=False)
                raise
            if claims.get("sub") != current.subject:
                _persist_failure_backoff(preserve_rt=False)
                raise SiwcRefreshError("刷新返回的账户身份不一致")
            if isinstance(claims.get("email"), str) and claims["email"]:
                email = claims["email"]
            id_secret = Secret(new_id_token)

        try:
            # Compute expiry conservatively from request start (`ts_start`), never extending
            # lifetime across a slow token POST.
            new_expires_at = expires_at_from_payload(
                ts_start,
                payload.get("expires_in", 3600),
                error_cls=SiwcRefreshError,
            )
        except SiwcRefreshError:
            # Identity verification (if id_token was present) has already succeeded.
            # Preserve any rotated refresh_token and persist cross-process cooldown from
            # failure completion time, while rejecting the short-TTL access token.
            _persist_failure_backoff(rotated_refresh=new_refresh, preserve_rt=True)
            raise

        new_scopes = _parse_scopes(payload.get("scope"), current.scopes)
        new_token_type = payload.get("token_type")
        token_type = (
            new_token_type if isinstance(new_token_type, str) and new_token_type else current.token_type
        )

        _check_commit_preconditions()

        ts_commit = _utc_now(now)
        updated = replace(
            current,
            email=email,
            id_token=id_secret,
            access_token=Secret(new_access),
            refresh_token=refresh_secret,
            token_type=token_type,
            expires_at=new_expires_at,
            scopes=new_scopes,
            saved_at=_format_utc(ts_commit),
            refresh_backoff_until=None,
            refresh_backoff_failures=0,
            refresh_backoff_token_fp=None,
        )
        save_profile(settings_dir, updated, host_id=doc.host_id)
        return updated


# ── SiwcSecret ───────────────────────────────────────────────────────────


class SiwcSecret(Secret):
    """Secret backed by `data/settings/siwc_profiles.json` with transparent refresh on reveal."""

    __slots__ = ("settings_dir", "profile_id", "_refresher")

    def __init__(
        self,
        settings_dir: Path,
        *,
        profile_id: str = DEFAULT_PROFILE_ID,
        refresher: Optional[Callable[[Path, str, bool], SiwcProfile]] = None,
    ) -> None:
        self.settings_dir = Path(settings_dir)
        self.profile_id = profile_id
        self._refresher = refresher

    def __bool__(self) -> bool:
        """Non-network check: whether a usable profile (with direct scope & token/refresh) exists."""
        profile = load_profile(self.settings_dir, profile_id=self.profile_id)
        if profile is None:
            return False
        return profile.can_infer()

    def reveal(self, *, force_refresh: bool = False) -> str:
        profile = load_profile(self.settings_dir, profile_id=self.profile_id)
        if profile is None or not profile.has_direct_scope:
            return ""
        if force_refresh or profile.needs_refresh():
            if self._refresher is not None:
                profile = self._refresher(self.settings_dir, self.profile_id, force_refresh)
            else:
                profile = refresh_profile(
                    self.settings_dir,
                    profile_id=self.profile_id,
                    force=force_refresh,
                )
            if not profile.has_direct_scope:
                return ""
        return profile.access_token.reveal()

    def __eq__(self, other: object) -> bool:
        # Compare by profile reference without calling reveal() so Line equality never triggers refresh.
        return (
            isinstance(other, SiwcSecret)
            and self.settings_dir == other.settings_dir
            and self.profile_id == other.profile_id
        )

    def hint(self) -> Optional[str]:
        # OAuth access tokens never expose a suffix hint (SIWC_PROVIDER_DESIGN §4.2).
        return None
