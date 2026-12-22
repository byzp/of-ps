"""在请求体解析前对登录、注册和令牌验证接口按来源 IP 限流。"""

from starlette.responses import PlainTextResponse

from config import Config
from network.rate_limit import IpRateLimiter


_LOGIN_PATHS = frozenset((
    "/api/login",
    "/v1/user/loginByName",
    "/v1/user/loginByPhone",
    "/v1/user/autoLogin",
    "/v1/auth/getUserInfo",
    "/v2/users/checkLogin",
))


class HttpRateLimitMiddleware:
    def __init__(self, app):
        self.app = app
        self.limiter = IpRateLimiter(Config.HTTP_RATE_LIMIT)

    async def __call__(self, scope, receive, send):
        if (scope["type"] == "http" and scope["method"] == "POST"
                and scope["path"].rstrip("/") in _LOGIN_PATHS):
            client = scope.get("client")
            ip = client[0] if client else ""
            if self.limiter.limited(ip):
                response = PlainTextResponse("rate limit", status_code=429)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
