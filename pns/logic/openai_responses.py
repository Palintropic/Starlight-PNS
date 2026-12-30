# pns/logic/openai_responses.py — OpenAI Responses API path for SIWC (Sign in with ChatGPT)
#
# Single place that knows the SIWC preview Responses API contract:
#   - POST https://api.openai.com/v1/responses
#   - Mandatory: store=False, stream=True (aggregated in-process)
#   - Forbidden: temperature, max_output_tokens, top_p, metadata, user, previous_response_id,
#                and role="system" items in input[] (use `instructions` instead)
#   - On HTTP 401: refresh via SiwcSecret.reveal(force_refresh=True) and retry ONCE.
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable, List, Mapping, Optional, Sequence

from pns.runtime.siwc_profile import SIWC_RESOURCE, SiwcAuthError, SiwcSecret

SIWC_BASE_URL = SIWC_RESOURCE


class ResponsesIncompleteError(ValueError):
    """Stream ended with status='incomplete' (mapped to GenerationTruncated by caller)."""


class SiwcResponsesError(RuntimeError):
    """SIWC Responses stream failed or ended prematurely (fixed message, no token leakage)."""


@dataclass(frozen=True)
class ResponsesResult:
    text: str
    status: str
    usage: Any = None
    incomplete_reason: Optional[str] = None


def _build_raw_openai_client(access_token: str, base_url: str = SIWC_BASE_URL) -> Any:
    from openai import OpenAI

    # SDK 默认会把 429 和 5xx 再发两遍。套餐撞限时那是白敲门；要不要再试由上层的
    # 重试预算和闸门决定（COG-2）。
    return OpenAI(api_key=access_token, base_url=base_url, max_retries=0)


class _SiwcClientHandle:
    """Thread-safe proxy around an OpenAI Responses client whose inner client swaps on token change."""

    def __init__(
        self,
        access_token: str,
        *,
        base_url: str = SIWC_BASE_URL,
        factory: Callable[[str, str], Any] = _build_raw_openai_client,
    ) -> None:
        self._lock = threading.Lock()
        self._token = access_token
        self._base_url = base_url
        self._factory = factory
        self._inner = factory(access_token, base_url)

    @property
    def api_key(self) -> str:
        with self._lock:
            return self._token

    def update_token(self, new_token: str) -> None:
        with self._lock:
            if new_token == self._token:
                return
            # Build first so a constructor failure never leaves _token ahead of _inner.
            new_inner = self._factory(new_token, self._base_url)
            self._inner = new_inner
            self._token = new_token

    def __getattr__(self, name: str) -> Any:
        with self._lock:
            inner = self._inner
        return getattr(inner, name)


def create_responses_client(access_token: str, *, base_url: str = SIWC_BASE_URL) -> Any:
    """Create an OpenAI SDK client pointed at the SIWC Responses endpoint."""
    return _SiwcClientHandle(access_token, base_url=base_url)


def _sanitize_input_items(messages: Sequence[Mapping[str, Any]]) -> List[dict]:
    """Convert history messages into Responses `input` items, forbidding role='system'."""
    items: List[dict] = []
    for msg in messages:
        role = msg.get("role")
        if role == "system":
            raise ValueError("SIWC Responses input 不允许包含 role='system'，请改用 instructions")
        if role not in ("user", "assistant", "developer"):
            raise ValueError(f"SIWC Responses input 包含不支持的角色：{role!r}")
        items.append({"role": role, "content": msg.get("content", "")})
    return items


def _extract_incomplete_reason(response_obj: Any) -> Optional[str]:
    details = getattr(response_obj, "incomplete_details", None)
    if details is None:
        return None
    if isinstance(details, Mapping):
        reason = details.get("reason")
        return str(reason) if reason else None
    reason = getattr(details, "reason", None)
    return str(reason) if reason else None


def _extract_text_from_response(response_obj: Any) -> str:
    output_text = getattr(response_obj, "output_text", None)
    if isinstance(output_text, str) and output_text:
        return output_text
    output = getattr(response_obj, "output", None)
    if not isinstance(output, list):
        return ""
    parts: List[str] = []
    for item in output:
        content = getattr(item, "content", None)
        if isinstance(item, Mapping):
            content = item.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            text = block.get("text") if isinstance(block, Mapping) else getattr(block, "text", None)
            if isinstance(text, str) and text:
                parts.append(text)
    return "".join(parts)


def _extract_response_status(response_obj: Any) -> Optional[str]:
    if response_obj is None:
        return None
    status = (
        response_obj.get("status")
        if isinstance(response_obj, Mapping)
        else getattr(response_obj, "status", None)
    )
    return str(status) if isinstance(status, str) and status else None


def _consume_stream(stream: Any) -> ResponsesResult:
    """Aggregate an OpenAI Responses SSE event stream into a single ResponsesResult."""
    text_parts: List[str] = []
    final_response: Any = None
    final_status: Optional[str] = None
    failed_seen = False

    for event in stream:
        ev_type = event.get("type") if isinstance(event, Mapping) else getattr(event, "type", "")
        if ev_type == "response.output_text.delta":
            delta = event.get("delta") if isinstance(event, Mapping) else getattr(event, "delta", None)
            if isinstance(delta, str):
                text_parts.append(delta)
        elif ev_type == "response.completed":
            final_response = event.get("response") if isinstance(event, Mapping) else getattr(event, "response", None)
            inner_status = _extract_response_status(final_response)
            if inner_status == "failed":
                final_status = "failed"
                failed_seen = True
            elif inner_status == "incomplete":
                final_status = "incomplete"
            elif inner_status is None or inner_status == "completed":
                final_status = "completed"
            else:
                final_status = inner_status
        elif ev_type == "response.incomplete":
            final_response = event.get("response") if isinstance(event, Mapping) else getattr(event, "response", None)
            final_status = "incomplete"
        elif ev_type == "response.failed":
            final_response = event.get("response") if isinstance(event, Mapping) else getattr(event, "response", None)
            final_status = "failed"
            failed_seen = True

    if failed_seen or final_status == "failed":
        raise SiwcResponsesError("SIWC Responses 请求返回 failed 状态")

    if final_status == "incomplete":
        reason = _extract_incomplete_reason(final_response)
        raise ResponsesIncompleteError(
            f"SIWC Responses 输出未完成（incomplete: {reason or 'unknown'}）"
        )

    if final_status != "completed":
        raise SiwcResponsesError("SIWC Responses 流在收到 completed 事件前意外结束")

    text = "".join(text_parts)
    if not text and final_response is not None:
        text = _extract_text_from_response(final_response)
    usage = getattr(final_response, "usage", None) if final_response is not None else None
    if usage is None and isinstance(final_response, Mapping):
        usage = final_response.get("usage")
    return ResponsesResult(text=text, status="completed", usage=usage)


def _is_unauthorized_error(exc: BaseException) -> bool:
    code = getattr(exc, "status_code", None)
    return type(code) is int and code == 401


def _is_forbidden_error(exc: BaseException) -> bool:
    code = getattr(exc, "status_code", None)
    return type(code) is int and code == 403


def _unwrap_client(client: Any) -> Any:
    from pns.interfaces.usage_meter import MeteredClient

    return client._target if isinstance(client, MeteredClient) else client


def _update_or_rebuild_client(
    client: Any,
    new_token: str,
    *,
    client_factory: Callable[[str], Any] = create_responses_client,
) -> Any:
    """Update client's bearer token in place when supported, otherwise rebuild preserving MeteredClient."""
    from pns.interfaces.usage_meter import MeteredClient

    raw = _unwrap_client(client)
    if isinstance(raw, _SiwcClientHandle) and client_factory is create_responses_client:
        raw.update_token(new_token)
        return client
    if isinstance(client, MeteredClient):
        inner = client_factory(new_token)
        client._target = inner
        return client
    return client_factory(new_token)


def complete_text(
    client: Any,
    *,
    model: str,
    instructions: str,
    input_items: Sequence[Mapping[str, Any]],
    secret: Optional[SiwcSecret] = None,
    client_factory: Callable[[str], Any] = create_responses_client,
) -> ResponsesResult:
    """Execute a SIWC Responses call (`store=False, stream=True`) with per-call auth check and one 401 retry."""
    sanitized = _sanitize_input_items(input_items)
    request_kwargs = {
        "model": model,
        "instructions": instructions,
        "input": sanitized,
        "store": False,
        "stream": True,
    }
    active_client = client
    if secret is not None:
        # Check current profile/scope/expiry BEFORE sending with a potentially stale bearer.
        current_token = secret.reveal()
        if not current_token:
            raise SiwcAuthError(
                "ChatGPT 套餐未连接、缺少直接调用权限或已过期，请重新运行 python scripts/siwc_connect.py"
            )
        raw = _unwrap_client(active_client)
        bound_token = getattr(raw, "api_key", None)
        if isinstance(raw, _SiwcClientHandle):
            active_client = _update_or_rebuild_client(
                active_client, current_token, client_factory=client_factory
            )
        elif isinstance(bound_token, str) and bound_token != current_token:
            active_client = _update_or_rebuild_client(
                active_client, current_token, client_factory=client_factory
            )

    try:
        stream = active_client.responses.create(**request_kwargs)
        return _consume_stream(stream)
    except Exception as exc:
        if _is_forbidden_error(exc):
            raise SiwcAuthError(
                "ChatGPT 套餐无权调用该模型或未开通 subscription sharing（HTTP 403）"
            ) from exc
        if secret is None or not _is_unauthorized_error(exc):
            raise
        refreshed_token = secret.reveal(force_refresh=True)
        if not refreshed_token:
            raise SiwcAuthError(
                "ChatGPT 套餐令牌已失效，请重新运行 python scripts/siwc_connect.py"
            ) from exc
        retry_client = _update_or_rebuild_client(
            active_client, refreshed_token, client_factory=client_factory
        )
        try:
            stream = retry_client.responses.create(**request_kwargs)
            return _consume_stream(stream)
        except Exception as retry_exc:
            if _is_unauthorized_error(retry_exc) or _is_forbidden_error(retry_exc):
                raise SiwcAuthError(
                    "ChatGPT 套餐鉴权失败（刷新后仍被拒绝），请重新运行 python scripts/siwc_connect.py"
                ) from retry_exc
            raise


def complete_json(
    client: Any,
    *,
    model: str,
    instructions: str,
    user_msg: str,
    secret: Optional[SiwcSecret] = None,
    client_factory: Callable[[str], Any] = create_responses_client,
) -> str:
    """Execute a SIWC Responses call for Router JSON evaluation and return stripped text."""
    result = complete_text(
        client,
        model=model,
        instructions=instructions,
        input_items=[{"role": "user", "content": user_msg}],
        secret=secret,
        client_factory=client_factory,
    )
    return result.text.strip()
