"""QuickGame V5.8.9 登录与账号扩展信息，协议取自客户端 classes5.dex。"""

import base64
import hashlib
import json

from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fastapi import HTTPException

from http_server.client_versions import request_params
from utils import db


# com.quickgamesdk.constant.Constant.signkey / QGSdkUtils.decryptAES。
_SDK_KEY = b"0b2a18e45d7df321"
# Android QuickSDK BaseLib 二次登录；产品参数取自客户端 assets/quicksdk.xml。
_PRODUCT_CODE = "22786426177008113811864665090413"
_PRODUCT_KEY = "78143304"
_CHANNEL_CODE = "28814"


def _decode_data(value):
    # Android Base64.DEFAULT 会换行；HttpRequest.addParameter 会丢掉末尾的 '='。
    encoded = "".join(value.split())
    encrypted = base64.b64decode(encoded + "=" * (-len(encoded) % 4), validate=True)
    decryptor = Cipher(algorithms.AES(_SDK_KEY), modes.ECB()).decryptor()
    padded = decryptor.update(encrypted) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    data = json.loads((unpadder.update(padded) + unpadder.finalize()).decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("QuickGame data must be a JSON object")
    return {str(key).lower(): str(value) for key, value in data.items()
            if isinstance(value, (str, int))}


def _failure(message):
    return {"result": False, "data": {}, "error": {"id": 40000, "message": message}}


async def _login_params(request):
    """解析 SDK 加密表单或明文参数，格式错误返回 None。"""
    try:
        params = await request_params(request, strip_values=False)
        if "data" in params:
            params = _decode_data(params["data"])
    except (ValueError, HTTPException):
        return None
    return params


async def login_by_phone(request):
    """手机号栏支持 UID/昵称及新账号注册，验证码栏作为密码；支持加密表单。"""
    params = await _login_params(request)
    if params is None:
        return _failure("Invalid request parameters.")
    account = params.get("phone", "").strip()
    password = params.get("password", params.get("code", ""))
    if not account:
        return _failure("Enter a phone number, UID, or player name.")
    if not password.strip():
        return _failure("Enter a password or verification code.")

    user, error = db.get_phone_sdk_login_result(account, password)
    if user is None:
        return _failure(error)
    phone = account if user["username"].startswith("phone:") else ""
    return _login_response(user, account, phone)


async def login_by_name(request):
    """账号登录接收 SDK 已计算的 UTF-8 密码 MD5，复用网页账号。"""
    params = await _login_params(request)
    if params is None:
        return _failure("Invalid request parameters.")
    account = params.get("username", "").strip()
    password = params.get("password", "").lower()
    if not account:
        return _failure("Enter an account name, UID, or player name.")
    if not password.strip() or password == "d41d8cd98f00b204e9800998ecf8427e":
        return _failure("Enter a password.")
    if len(password) != 32 or any(char not in "0123456789abcdef" for char in password):
        return _failure("Enter a valid password MD5.")

    user, error = db.get_sdk_login_result(account, password, password_is_md5=True)
    if user is None:
        return _failure(error)
    return _login_response(user, user["username"])


async def auto_login(request):
    """验证 SDK 缓存的 authToken，恢复现有账号且不创建新账号或轮换令牌。"""
    params = await _login_params(request)
    if params is None:
        return _failure("Invalid request parameters.")
    token = params.get("authtoken", "").strip()
    if not token:
        return _failure("Login token is required. Please log in again.")
    user = db.get_sdk_user_info_by_token(token)
    if user is None:
        return _failure("Invalid login token. Please log in again.")
    username = user["username"]
    phone = username.removeprefix("phone:") if username.startswith("phone:") else ""
    return _login_response(user, phone or username, phone)


async def user_info(request):
    """读取当前令牌持有者的 QGUserExtraInfo，不创建玩家或轮换令牌。"""
    params = await _login_params(request)
    if params is None:
        return _failure("Invalid request parameters.")
    token = params.get("authtoken", "").strip()
    if not token:
        return _failure("Login token is required. Please log in again.")
    user = db.get_sdk_user_info_by_token(token)
    if user is None:
        return _failure("Invalid login token. Please log in again.")
    if params.get("uid", "").strip() != str(user["id"]):
        return _failure("Invalid account UID.")
    username = user["username"]
    phone = username.removeprefix("phone:") if username.startswith("phone:") else ""
    with db.player_scope(user["id"], read_only=True):
        profile = db.get_players_info(user["id"], "player_name,sex")
    name = profile[0] if profile and profile[0] else phone or username
    sex = (profile[1] or 0) if profile else 0
    return {
        "result": True,
        "data": {"nickName": name, "sexType": sex, "isBindPhone": int(bool(phone)), "phone": phone},
        "error": {"id": 0, "message": ""},
    }


async def check_login(request):
    """QuickSDK BaseLib 二次确认渠道令牌，DES/ECB/PKCS5Padding 的 json_data 表单。"""
    try:
        params = await request_params(request, strip_values=False)
        if params.get("product_code", "") != _PRODUCT_CODE:
            return _failure("Invalid SDK product.")
        value = params.get("json_data", "")
        key = _PRODUCT_KEY.encode("utf-8")
        if len(key) != 8:
            raise ValueError("QuickSDK product key must contain 8 bytes")
        expected = hashlib.md5(("json_data=" + value + "&product_code="
                               + _PRODUCT_CODE + "&" + _PRODUCT_KEY).encode()).hexdigest()
        if params.get("sign", "").lower() != expected:
            return _failure("Invalid SDK signature.")
        encrypted = base64.b64decode(value, validate=True)
        # K1=K2=K3 的 TripleDES 与 DES 相同，显式使用 24 字节密钥。
        decryptor = Cipher(TripleDES(key * 3), modes.ECB()).decryptor()
        padded = decryptor.update(encrypted) + decryptor.finalize()
        unpadder = padding.PKCS7(64).unpadder()
        payload = json.loads((unpadder.update(padded) + unpadder.finalize()).decode("utf-8"))
    except (ValueError, HTTPException):
        return _failure("Invalid request parameters.")
    if not isinstance(payload, dict):
        return _failure("Invalid request parameters.")
    token = payload.get("token")
    if not isinstance(token, str) or not token:
        return _failure("Login token is required. Please log in again.")
    user = db.get_sdk_user_info_by_token(token)
    if user is None:
        return _failure("Invalid login token. Please log in again.")
    uid = payload.get("uid")
    if not isinstance(uid, (str, int)) or str(uid) != str(user["id"]):
        return _failure("Invalid account UID.")
    if str(payload.get("channel_code", "")) != _CHANNEL_CODE:
        return _failure("Invalid SDK channel.")
    username = user["username"]
    if username.startswith("phone:"):
        username = username.removeprefix("phone:")
    return {"result": True, "error": {"id": 0, "message": ""}, "data": {
        "uid": str(user["id"]), "user_name": username, "user_token": user["user_token"],
        "token": user["user_token"], "channelType": _CHANNEL_CODE,
        "messageTips": "", "stopCreateRole": False, "stopCreateTime": "",
        "platform_username": "", "platform_uid": "", "platform_password": "", "platform_status": "0",
        "age": "18", "realName": "", "isAdult": "1", "extra": "", "quickonly": "0",
    }}


def _login_response(user, username, phone=""):
    """SDK 登录共用 QGUserInfo 响应及玩家初始化。"""
    player_id = db.get_player_id(user["id"])
    with db.player_scope(player_id):
        name, created_at = db.get_players_info(player_id, "player_name,create_time")
        if not name:
            db.set_players_info(player_id, "player_name", f"p{player_id}")
    token = user["user_token"]
    # DataManager 读取 result/data/error，并把 data 交给 QGUserInfo 反序列化。
    # bindUsers 缺省为 null，避免 SDK 进入子账号选择界面。
    return {
        "result": True,
        "data": {
            "authToken": token,
            "checkRealName": -1,
            "timeleft": -1,
            "guestRealName": 1,
            "ckPlayTime": 0,
            "isSubUser": 0,
            "userData": {
                "uid": str(user["id"]),
                "username": username,
                "token": token,
                "mobile": phone,
                "siId": token,
                "isGuest": 0,
                "isMbUser": int(bool(phone)),
                "isNewUser": int(user["is_new"]),
                "needActive": 0,
                "userRegTime": created_at,
            },
        },
        "error": {"id": 0, "message": ""},
    }
