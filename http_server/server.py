from fastapi import FastAPI, Request, Response, HTTPException, status
from fastapi.responses import JSONResponse, PlainTextResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from pathlib import Path
from contextlib import ExitStack
import logging
import socket
import time
import uvicorn
import os
from urllib.parse import urlencode, urlsplit

from http_server.handlers.dispatch_handler import DispatchHandler
from http_server.client_versions import request_params
from http_server.handlers.oauth_handler import OAuthHandler
from http_server import quick_sdk
from http_server.rate_limit import HttpRateLimitMiddleware
import utils.db as db
from config import Config
from utils.photo_share import photo_path

logger = logging.getLogger(__name__)

APP_DIR = Path("resources").resolve()
WEBSTATIC_DIR = APP_DIR / "webstatic"
ASSETS_DIR = APP_DIR / "assets"

app = FastAPI(title="gadget")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class LoginRequest(BaseModel):
    username: str
    password: str


def millis() -> int:
    return round(time.time() * 1000)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    start = time.time()
    original_path = request.url.path
    # 照片请求可能将完整URL放进路径；只提取本地照片路径，不转发其主机。
    if original_path.startswith(("/http://", "/https://")):
        photo_url = urlsplit(original_path[1:])
        if photo_url.netloc and photo_url.path.startswith("/photos/"):
            request.scope["path"] = photo_url.path
            request.scope["raw_path"] = photo_url.path.encode("utf-8")
    response = await call_next(request)
    duration = (time.time() - start) * 1000.0
    logger.debug(
        "<< %s %s - %s (%.2f ms)",
        request.method,
        original_path,
        response.status_code,
        duration,
    )
    return response


@app.get("/", response_class=PlainTextResponse)
async def hello_world():
    return "hello, World"


@app.post("/v1/system/init")
async def system_init():
    return JSONResponse({"result":True,"data":{"payTypes":[{"payTypeId":"226","sort":"0","backupGid":"0","payName":"","rebate":{"rate":1,"rateval":"","rateConfig":[]}},{"payTypeId":"1","sort":"1","backupGid":"0","payName":"","rebate":{"rate":1,"rateval":"","rateConfig":[]}}],"version":{"versionName":"empty","versionNo":0,"versionUrl":"empty","updateTime":"empty","isMust":"empty","updateTips":"empty"},"realNameNode":"2","productConfig":{"useServiceCenter":"2","logo":"","useSms":"1","useBBS":"","gift":"","isShowFloat":"0","autoOpenAgreement":"1","mainLoginType":"3","ucentUrl":"http:sdkapi-of.inutan.comuserCenterplay","useCpLogin":"0","floatLogo":"","fcmTips":{"noAdultLogoutTip":"","guestLoginTip":"","minorLoginTip":"","guestTimeTip":"","minorTimeTip":"","holidayTimeTip":"","less8PayTip":"","ageLimitTip":"","ageMaxLimitTip":"","noAdultCommonTip":"","shiMingTip8":"","shiMingTip8_16":"","shiMingTip16_18":""},"theme":"FF7E0C","useAppAuth":"0","switchWxAppPlug":"1","idverifyTipTit":"","banshuSwitch":"0","rmAccountLg":"0","regVerifyCode":"1","joinQQGroup":{"groupNum":"","groupKey":""},"disFastReg":"1","noPassWallet":"0","hideMyFunc":{"hideRegBtn":1,"custAdReport":0,"normalUserBindPhone":0,"enableEvt":0},"title":"","skinStyle":"0","serviceInfo":"","rmGuestLg":0},"useEWallet":"0","appAuthInfo":{"appLogo":"","appPackage":"","theme":"FF7E0C","defaultAvatar":""},"ucentUrl":"","subUserRole":0,"origPwd":0,"clientIp":"127.0.0.1"},"error":{"id":0,"message":""}})


@app.post("/v1/user/loginByName")
async def login_by_name(request: Request):
    return JSONResponse(await quick_sdk.login_by_name(request))


@app.post("/v1/user/loginByPhone")
async def login_by_phone(request: Request):
    return JSONResponse(await quick_sdk.login_by_phone(request))


@app.post("/v1/user/autoLogin")
async def auto_login(request: Request):
    return JSONResponse(await quick_sdk.auto_login(request))


@app.post("/v1/auth/getUserInfo")
async def sdk_user_info(request: Request):
    return JSONResponse(await quick_sdk.user_info(request), headers={"timestamp": str(int(time.time()))})


@app.post("/v2/users/checkLogin")
async def sdk_check_login(request: Request):
    return JSONResponse(await quick_sdk.check_login(request))


@app.post("/dispatch/client_hot_update")
async def route_client_hot_update(request: Request):
    return JSONResponse(DispatchHandler.hot_update(await request_params(request)))


@app.get("/Resources/{version:path}/{filename:path}")
async def get_image(version: str, filename: str, request: Request):
    target = os.path.abspath(os.path.join(ASSETS_DIR, version, filename))
    if (
        not target.startswith(os.path.abspath(ASSETS_DIR) + os.sep)
        and os.path.abspath(ASSETS_DIR) != target
    ):
        # 不是子路径，拒绝
        raise HTTPException(status_code=400, detail="Illegal path")
    # 检查文件是否存在
    if not os.path.exists(target) or not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path=target, filename=os.path.basename(target))


@app.post("/dispatch/region_info")
async def route_region_info(request: Request):
    result = DispatchHandler.region_info(await request_params(request))
    # 官服下发完整URL，客户端直接在其后拼接/thumb/{code}或/{code}。
    result["photo_share_cdn_url"] = str(request.base_url).rstrip("/") + "/photos"
    return JSONResponse(result)


@app.get("/photos/{code}")
@app.get("/photos/thumb/{code}")
@app.get("/photos/{code}.webp")
async def get_shared_photo(code: int):
    target = photo_path(code)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Photo not found")
    # 缩略图请求也直接返回已上传的WebP，由客户端按展示尺寸缩放。
    return FileResponse(target, media_type="image/webp")


@app.post("/dispatch/get_notice_url_list")
async def get_notice_url_list():
    return JSONResponse({"data": []})


@app.post("/dispatch/get_notice_list")
async def get_notice_list():
    t = millis()
    return JSONResponse({"data": [], "serverTime": t})


@app.get("/config")
async def get_config():
    t = millis()
    return JSONResponse(
        {
            "code": 0,
            "data": {
                "server_timestamp": t,
                "sync_batch_size": 100,
                "sync_interval": 90,
            },
            "msg": "",
        }
    )


@app.get("/onlineHeartbeat")
@app.get("/userCenter/onlineHeartbeat")
async def online_heartbeat():
    return JSONResponse(
        {"status": True, "data": {"needLogout": 0, "needLogoutTip": 0}, "message": ""}
    )


@app.post("/v1/auth/asyUonline")
async def sdk_online_heartbeat():
    # QuickGame LoginManager 每分钟 POST；HttpRequest<String> 读取 SDK 成功信封。
    return JSONResponse({"result": True, "data": "success", "error": {"id": 0, "message": ""}})


@app.post("/openCenter/setGameRoleInfo")
async def set_game_role_info():
    return JSONResponse({"code": 0})


@app.post("/sync")
async def sync_endpoint():
    return JSONResponse({"status": True, "data": None, "message": "role up success"})


@app.post("/dispatch/get_login_url_list")
async def dispatch_get_login_url_list():
    return JSONResponse({})


@app.get("/open/oauth")
async def open_oauth():
    return OAuthHandler.oauth_page(WEBSTATIC_DIR)


@app.get("/openapi/oauth")
async def open_oauth():
    return OAuthHandler.oauth_page(WEBSTATIC_DIR)


@app.post("/api/login")
async def api_login(login: LoginRequest):
    username = login.username.strip()
    user, error = db.get_sdk_login_result(username, login.password)
    if user is None:
        return JSONResponse(
            {"success": False, "msg": error}, status_code=200
        )

    uid = str(user["id"])
    username = user["username"]
    user_token = user["user_token"]

    # 账号名不受角色昵称长度限制；超长账号仍可注册并使用默认角色名。
    player_id = db.get_player_id(user["id"])
    with db.player_scope(player_id):
        if not db.get_players_info(player_id, "player_name")[0]:
            name = username
            if len(name.encode("utf-8")) > 48 or db.get_player_name_exists(name):
                name = f"p{player_id}"
            db.set_players_info(player_id, "player_name", name)

    success_url = "/loginSuccess.html?" + urlencode(
        {
            "uid": uid,
            "username": username,
            "userToken": user_token,
            "authToken": user_token,
            "timeleft": -1,
        }
    )

    return JSONResponse({"success": True, "successUrl": success_url})


@app.get("/loginSuccess.html")
async def login_success():
    return Response(content="", status_code=200)


app.add_middleware(HttpRateLimitMiddleware)


def _http_ports(settings):
    if not isinstance(settings, list):
        raise ValueError("HTTP_PORT must be a list of integers")
    if any(type(port) is not int for port in settings):
        raise ValueError("HTTP_PORT entries must be integers")
    if any(port < 1 or port > 65535 for port in settings):
        raise ValueError("HTTP_PORT entries must be between 1 and 65535")
    if len(set(settings)) != len(settings):
        raise ValueError("HTTP_PORT entries must be unique")
    return list(settings)


def start():
    ports = _http_ports(Config.HTTP_PORT)
    if not ports:
        logger.info("HTTP server disabled")
        return
    server = uvicorn.Server(uvicorn.Config(
        app, host=Config.HTTP_HOST, port=ports[0], log_level="warning",
    ))
    family = socket.AF_INET6 if ":" in Config.HTTP_HOST else socket.AF_INET
    with ExitStack() as stack:
        sockets = []
        for port in ports:
            sock = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((Config.HTTP_HOST, port))
            sockets.append(sock)
        for port in ports:
            logger.info("HTTP server listening on %s:%s", Config.HTTP_HOST, port)
        # 一个 Server、事件循环及中间件实例处理所有 socket，按 IP 共用限流。
        server.run(sockets=sockets)
