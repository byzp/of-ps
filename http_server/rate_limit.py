"""在路由、请求体解析和 CORS 处理前对全部 HTTP 请求限流。"""

from starlette.responses import PlainTextResponse

from config import Config
from network.rate_limit import IpRateLimiter


class HttpRateLimitMiddleware:
    def __init__(self, app):
        self.app = app
        self.limiter = IpRateLimiter(Config.HTTP_RATE_LIMIT)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            client = scope.get("client")
            ip = client[0] if client else ""
            if self.limiter.limited(ip):
                response = PlainTextResponse("rate limit", status_code=429)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
