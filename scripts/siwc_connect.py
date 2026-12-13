#!/usr/bin/env python3
"""SIWC（Sign in with ChatGPT）本机连接与凭据管理脚本。

用法：
    python scripts/siwc_connect.py              # 登录 / 首次动态注册（默认）
    python scripts/siwc_connect.py login        # 同上
    python scripts/siwc_connect.py status       # 查看连接状态（不打印 token）
    python scripts/siwc_connect.py refresh      # 刷新令牌（不打开浏览器）
    python scripts/siwc_connect.py logout       # 删除 siwc_profiles.json（保留 siwc_host.id，不改 active）

所有 OAuth 回调强制绑定 127.0.0.1（禁止使用 localhost）。凭据原子写入
data/settings/siwc_profiles.json（0600），日志和标准输出从不打印明文令牌。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import secrets
import sys
import threading
import urllib.parse
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pns.runtime.provider_settings import ProviderSettingsError, Secret  # noqa: E402
from pns.runtime.siwc_profile import (  # noqa: E402
    DEFAULT_PROFILE_ID,
    SIWC_AGENT_NAME_HINT,
    SIWC_AUTHORIZE_URL,
    SIWC_DEFAULT_MODEL,
    SIWC_DEFAULT_SCOPES,
    SIWC_DYNAMIC_CLIENT_ID,
    SIWC_ISSUER,
    SIWC_REQUIRED_DIRECT_SCOPE,
    SIWC_RESOURCE,
    SIWC_TOKEN_URL,
    SiwcAuthError,
    SiwcProfile,
    SiwcRefreshError,
    default_fetch_jwks,
    default_http_post_form,
    delete_profile,
    ensure_host_id,
    load_profile,
    public_projection,
    refresh_profile,
    save_login_profile,
    verify_id_token,
)

LOOPBACK_HOST = "127.0.0.1"
CALLBACK_PATH = "/auth/callback"
DEFAULT_PORTS = (1455, 17860, 0)
DEFAULT_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True)
class PendingAuthAttempt:
    client_id: str
    is_dynamic_registration: bool
    redirect_uri: str
    state: str
    nonce: str
    code_verifier: str
    host_id: str
    scopes: Tuple[str, ...]
    model: str


def generate_pkce_pair() -> Tuple[str, str]:
    """Return (code_verifier, S256 code_challenge)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def make_redirect_uri(port: int) -> str:
    """Construct the exact loopback redirect_uri (strictly 127.0.0.1, never localhost)."""
    if not isinstance(port, int) or port <= 0 or port > 65535:
        raise ValueError("回调端口不合法")
    return f"http://{LOOPBACK_HOST}:{port}{CALLBACK_PATH}"


def build_authorize_url(
    attempt: PendingAuthAttempt,
    *,
    code_challenge: str,
    login_hint: Optional[str] = None,
) -> str:
    params: Dict[str, str] = {
        "response_type": "code",
        "client_id": attempt.client_id,
        "redirect_uri": attempt.redirect_uri,
        "scope": " ".join(attempt.scopes),
        "resource": SIWC_RESOURCE,
        "state": attempt.state,
        "nonce": attempt.nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "ext_agent_host_id": attempt.host_id,
    }
    if attempt.is_dynamic_registration:
        params["agent_name_hint"] = SIWC_AGENT_NAME_HINT
    if login_hint:
        params["login_hint"] = login_hint
    return f"{SIWC_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


_KNOWN_OAUTH_ERRORS = frozenset(
    {
        "access_denied",
        "invalid_request",
        "invalid_client",
        "invalid_grant",
        "unauthorized_client",
        "unsupported_grant_type",
        "invalid_scope",
        "server_error",
        "temporarily_unavailable",
        "login_required",
        "consent_required",
        "interaction_required",
    }
)


def _sanitize_oauth_error(raw: Any) -> str:
    return raw if isinstance(raw, str) and raw in _KNOWN_OAUTH_ERRORS else "unknown"


def validate_callback_params(
    query: Mapping[str, Sequence[str]],
    attempt: PendingAuthAttempt,
) -> Tuple[str, str]:
    """Validate loopback callback query params and return (code, issued_client_id)."""
    state = (query.get("state") or [""])[0]
    if not state or not hmac.compare_digest(state, attempt.state):
        raise SiwcAuthError("回调 state 校验失败")

    error = (query.get("error") or [""])[0]
    if error:
        if error == "access_denied":
            raise SiwcAuthError("授权已取消（access_denied），未换取令牌")
        raise SiwcAuthError(f"授权回调返回错误：{_sanitize_oauth_error(error)}")

    code = (query.get("code") or [""])[0]
    if not code:
        raise SiwcAuthError("回调缺少授权码 code")

    returned_client_id = (query.get("client_id") or [""])[0]
    if attempt.is_dynamic_registration:
        if not returned_client_id or returned_client_id == SIWC_DYNAMIC_CLIENT_ID:
            raise SiwcAuthError("首次动态注册回调缺少已签发的 client_id")
        issued_client_id = returned_client_id
    else:
        if returned_client_id and returned_client_id != attempt.client_id:
            raise SiwcAuthError("回调返回的 client_id 与本次请求的 client_id 不一致")
        issued_client_id = attempt.client_id

    return code, issued_client_id


def exchange_code_for_profile(
    *,
    code: str,
    issued_client_id: str,
    attempt: PendingAuthAttempt,
    http_post: Callable[[str, Mapping[str, str]], Tuple[int, Dict[str, Any]]] = default_http_post_form,
    jwks_fetcher: Callable[[], Mapping[str, Any]] = default_fetch_jwks,
    now: Optional[datetime] = None,
) -> SiwcProfile:
    """Exchange authorization code for tokens, verify ID token via JWKS, and build SiwcProfile."""
    status, payload = http_post(
        SIWC_TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": attempt.redirect_uri,
            "client_id": issued_client_id,
            "code_verifier": attempt.code_verifier,
            "resource": SIWC_RESOURCE,
        },
    )
    if status != 200:
        err_code = payload.get("error") if isinstance(payload, dict) else None
        safe_code = _sanitize_oauth_error(err_code)
        if safe_code == "invalid_grant":
            raise SiwcAuthError("授权码无效或已过期（invalid_grant），请重新运行 siwc_connect.py")
        raise SiwcAuthError(f"换取令牌失败（HTTP {status}，error={safe_code}）")

    access_token = payload.get("access_token")
    id_token = payload.get("id_token")
    if not isinstance(access_token, str) or not access_token:
        raise SiwcAuthError("令牌响应缺少 access_token")
    if not isinstance(id_token, str) or not id_token:
        raise SiwcAuthError("令牌响应缺少 id_token")

    ts_now = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    jwks = jwks_fetcher()
    claims = verify_id_token(
        id_token,
        expected_issuer=SIWC_ISSUER,
        expected_audience=issued_client_id,
        expected_nonce=attempt.nonce,
        jwks=jwks,
        now=ts_now,
    )

    expires_in = payload.get("expires_in", 3600)
    if not isinstance(expires_in, (int, float)) or expires_in <= 0:
        expires_in = 3600
    expires_at = (ts_now + timedelta(seconds=float(expires_in))).isoformat()

    raw_scope = payload.get("scope")
    if isinstance(raw_scope, str) and raw_scope.strip():
        granted_scopes = tuple(sorted(set(raw_scope.split())))
    elif isinstance(raw_scope, list) and all(isinstance(s, str) for s in raw_scope):
        granted_scopes = tuple(sorted(set(raw_scope)))
    else:
        granted_scopes = ()

    refresh_token = payload.get("refresh_token")
    refresh_str = refresh_token if isinstance(refresh_token, str) else ""
    token_type = payload.get("token_type")
    token_type_str = token_type if isinstance(token_type, str) and token_type else "Bearer"
    email = claims.get("email") if isinstance(claims.get("email"), str) else None

    return SiwcProfile(
        profile_id=DEFAULT_PROFILE_ID,
        email=email,
        issuer=SIWC_ISSUER,
        subject=claims["sub"],
        client_id=issued_client_id,
        ext_agent_host_id=attempt.host_id,
        id_token=Secret(id_token),
        access_token=Secret(access_token),
        refresh_token=Secret(refresh_str),
        token_type=token_type_str,
        expires_at=expires_at,
        scopes=granted_scopes,
        model=attempt.model,
        saved_at=ts_now.isoformat(),
    )


def _bind_loopback_server(
    ports: Sequence[int],
    handler_cls: type,
) -> Tuple[HTTPServer, int]:
    last_err: Optional[OSError] = None
    for port in ports:
        try:
            server = HTTPServer((LOOPBACK_HOST, port), handler_cls)
            actual_port = server.server_address[1]
            return server, actual_port
        except OSError as e:
            last_err = e
    raise RuntimeError(f"无法在 {LOOPBACK_HOST} 绑定回调端口：{last_err}") from last_err


def _run_login(
    settings_dir: Path,
    *,
    port: Optional[int],
    model: str,
    no_browser: bool,
    timeout: float,
) -> int:
    model = model.strip() if isinstance(model, str) else ""
    if not model:
        print("--model 不能为空", file=sys.stderr)
        return 2
    host_id = ensure_host_id(settings_dir)
    existing = load_profile(settings_dir)
    if existing is not None and existing.client_id and existing.client_id != SIWC_DYNAMIC_CLIENT_ID:
        client_id = existing.client_id
        is_dynamic = False
        login_hint = existing.email
    else:
        client_id = SIWC_DYNAMIC_CLIENT_ID
        is_dynamic = True
        login_hint = None

    callback_result: Dict[str, Any] = {}
    callback_event = threading.Event()
    expected_state = secrets.token_urlsafe(32)

    class _CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != CALLBACK_PATH:
                self.send_response(404)
                self.end_headers()
                return
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            got_state = (query.get("state") or [""])[0]
            if not got_state or not hmac.compare_digest(got_state, expected_state):
                self.send_response(400)
                self.end_headers()
                return
            callback_result["query"] = query
            callback_event.set()
            body = (
                "<!doctype html><meta charset='utf-8'>"
                "<title>Starlight-PNS SIWC</title>"
                "<h3>授权回调已收到</h3>"
                "<p>可以关闭此页面，回到终端查看结果。</p>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Do not log request paths (they carry authorization code & state).
            return

    ports = (port,) if port is not None else DEFAULT_PORTS
    server, actual_port = _bind_loopback_server(ports, _CallbackHandler)
    redirect_uri = make_redirect_uri(actual_port)
    verifier, challenge = generate_pkce_pair()
    attempt = PendingAuthAttempt(
        client_id=client_id,
        is_dynamic_registration=is_dynamic,
        redirect_uri=redirect_uri,
        state=expected_state,
        nonce=secrets.token_urlsafe(32),
        code_verifier=verifier,
        host_id=host_id,
        scopes=SIWC_DEFAULT_SCOPES,
        model=model,
    )
    browser_url = build_authorize_url(
        attempt,
        code_challenge=challenge,
        login_hint=login_hint,
    )
    # id_token_hint is optional and is never sent: an authorize URL ends up in browser
    # history and the browser's launch arguments, and a raw ID token must not.
    # The raw email is not printed to stdout either; build a printable URL without hints.
    printable_url = build_authorize_url(
        attempt,
        code_challenge=challenge,
    )

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        print(f"已在 {redirect_uri} 监听授权回调。")
        if no_browser:
            print("请在浏览器中打开以下链接完成 Continue with ChatGPT：")
            print(printable_url)
        else:
            print("正在打开浏览器进行 Continue with ChatGPT；如果未自动打开，请手动复制以下链接：")
            print(printable_url)
            webbrowser.open(browser_url)

        if not callback_event.wait(timeout=timeout):
            print("等待授权回调超时，已取消。", file=sys.stderr)
            return 2
    finally:
        server.shutdown()
        server.server_close()

    code, issued_client_id = validate_callback_params(callback_result["query"], attempt)
    profile = exchange_code_for_profile(
        code=code,
        issued_client_id=issued_client_id,
        attempt=attempt,
    )
    save_login_profile(settings_dir, profile, host_id=host_id)

    info = profile.public_dict()
    print("SIWC 连接完成（凭据已写入 data/settings/siwc_profiles.json）：")
    print(json.dumps(info, ensure_ascii=False, indent=2))
    if not profile.has_direct_scope:
        print(
            f"\n注意：本次授权未包含 {SIWC_REQUIRED_DIRECT_SCOPE}，"
            "账号已保存但不可用于推理。请检查 ChatGPT 套餐资格或工作区 External access 设置。",
            file=sys.stderr,
        )
        return 3
    print(
        '\n下一步：在面板把生成线路切到「ChatGPT 套餐」，或调用 '
        'PUT /api/settings/provider/active '
        '{"generation":"siwc","judge":{"follow":"generation"}}。'
        "跑完后请切回 .env 或其它 API Key 卡片。"
    )
    return 0


def _run_status(settings_dir: Path) -> int:
    info = public_projection(settings_dir)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0 if info.get("available") else 1


def _run_logout(settings_dir: Path) -> int:
    existed = delete_profile(settings_dir)
    if existed:
        print("已删除 siwc_profiles.json（保留 siwc_host.id，未改动 provider.json）。")
    else:
        print("当前没有已保存的 SIWC 凭据。")
    return 0


def _run_refresh(settings_dir: Path) -> int:
    profile = refresh_profile(settings_dir, force=True)
    print("令牌刷新成功：")
    print(json.dumps(profile.public_dict(), ensure_ascii=False, indent=2))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--settings-dir",
        type=Path,
        default=REPO_ROOT / "data" / "settings",
        help="设置目录（默认 data/settings）",
    )
    sub = parser.add_subparsers(dest="command")

    login_p = sub.add_parser("login", help="本机 loopback OAuth 登录 / 首次动态注册")
    login_p.add_argument("--port", type=int, default=None, help="回调端口（默认尝试 1455 → 17860 → 随机）")
    login_p.add_argument("--model", default=SIWC_DEFAULT_MODEL, help=f"默认模型名（默认 {SIWC_DEFAULT_MODEL}）")
    login_p.add_argument("--no-browser", action="store_true", help="只打印授权链接，不自动拉起浏览器")
    login_p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS, help="等待回调超时秒数")

    sub.add_parser("status", help="查看当前连接状态（不打印 token）")
    sub.add_parser("logout", help="删除 SIWC 凭据（保留 siwc_host.id）")
    sub.add_parser("refresh", help="刷新令牌（不打开浏览器）")

    # Allow top-level flags when no subcommand is given (defaults to login).
    parser.add_argument("--port", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--model", default=SIWC_DEFAULT_MODEL, help=argparse.SUPPRESS)
    parser.add_argument("--no-browser", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS, help=argparse.SUPPRESS)

    args = parser.parse_args(argv)
    cmd = args.command or "login"

    try:
        if cmd == "login":
            return _run_login(
                args.settings_dir,
                port=args.port,
                model=args.model,
                no_browser=args.no_browser,
                timeout=args.timeout,
            )
        if cmd == "status":
            return _run_status(args.settings_dir)
        if cmd == "logout":
            return _run_logout(args.settings_dir)
        if cmd == "refresh":
            return _run_refresh(args.settings_dir)
    except (ProviderSettingsError, SiwcAuthError, SiwcRefreshError) as e:
        print(f"错误：{e}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
