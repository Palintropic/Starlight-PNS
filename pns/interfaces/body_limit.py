# pns/interfaces/body_limit.py — HTTP 请求体的大小上限
#
# 挂在鉴权**里面**：没登录的请求仍然先拿到 401，一个字节都不读；公开的登录
# 接口和已登录的请求才走到这里。
from fastapi import HTTPException
from fastapi.responses import JSONResponse

# 现在最大的正常请求是几十 KB 的世界源码。
MAX_BODY_BYTES = 1024 * 1024

_DETAIL = {"category": "body_too_large", "message": "请求体太大"}


class BodyLimitMiddleware:
    """声明的长度超了当场拒绝；没声明长度的（分块传输）边读边数。"""

    def __init__(self, app, max_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        for name, value in scope.get("headers") or ():
            if name.lower() == b"content-length" and value.isdigit():
                if int(value) > self.max_bytes:
                    response = JSONResponse({"detail": _DETAIL}, status_code=413)
                    await response(scope, receive, send)
                    return

        seen = 0

        async def limited_receive():
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > self.max_bytes:
                    # 在路由读请求体的地方抛出，由应用自己的异常处理变成 413。
                    raise HTTPException(413, _DETAIL)
            return message

        await self.app(scope, limited_receive, send)
