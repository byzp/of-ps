"""按客户端包版本及平台选择资源版本，两个 dispatch 接口共用。"""

from collections import OrderedDict
import json
from pathlib import Path
import re
import threading
import time
from urllib.parse import parse_qsl

from fastapi import HTTPException, Request
from config import Config

_VERSION = re.compile(r"\d{4}(?:-\d{2}){5}(?:_\d{4}(?:-\d{2}){5})?\Z")
_CACHE_REFRESH_SECONDS = 5
_CACHE_LOCK = threading.Lock()
_CACHE = OrderedDict()


def _load(path):
    """在请求线程读取配置；同一路径的成功结果缓存 5 秒。"""
    with _CACHE_LOCK:
        now = time.monotonic()
        cached = _CACHE.get(path)
        if cached is not None and now - cached[0] < _CACHE_REFRESH_SECONDS:
            _CACHE.move_to_end(path)
            return cached[1]
        with Path(path).open(encoding="utf-8") as source:
            data = json.load(source)
        if not isinstance(data, dict):
            raise TypeError("client version configuration must be an object")
        _CACHE[path] = (time.monotonic(), data)
        _CACHE.move_to_end(path)
        while len(_CACHE) > 8:
            _CACHE.popitem(last=False)
        return data


def _clear_cache():
    with _CACHE_LOCK:
        _CACHE.clear()


async def request_params(request: Request, *, strip_values=True):
    params = dict(request.query_params)
    body = await request.body()
    if body:
        content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
        if content_type == "application/json":
            try:
                payload = json.loads(body)
            except (ValueError, UnicodeDecodeError) as error:
                raise HTTPException(status_code=400, detail="Invalid JSON body") from error
            if not isinstance(payload, dict):
                raise HTTPException(status_code=400, detail="Expected a JSON object")
            params.update(payload)
        elif content_type == "multipart/form-data":
            params.update(await request.form())
        else:
            params.update(parse_qsl(body.decode("utf-8"), keep_blank_values=True))
    return {str(key).lower(): str(value).strip() if strip_values else str(value) for key, value in params.items()
            if isinstance(value, (str, int))}


def resource_info(params=None):
    params = params or {}
    data = _load(str(Config.CLIENT_VERSIONS_PATH))
    platform = params.get("os", "").lower()
    account_type = params.get("accounttype", "").lower()
    version = params.get("version", "")
    if version and not _VERSION.fullmatch(version):
        raise HTTPException(status_code=400, detail="Invalid client resource version")
    base = version.split("_", 1)[0]
    platforms = data.get("Platforms", {})
    platform_versions = platforms.get(platform, {}) if isinstance(platforms, dict) else {}
    profile = platform_versions.get(account_type, platform_versions.get("*", {})) if isinstance(platform_versions, dict) else {}
    profile = profile if isinstance(profile, dict) else {}
    versions = profile.get("VersionMap", {})
    selected = versions.get(base) if isinstance(versions, dict) else None
    if selected is None:
        versions = data.get("VersionMap", {})
        selected = versions.get(base) if isinstance(versions, dict) else None
    if selected is None:
        selected = profile.get("currentVersion", data.get("currentVersion"))
    if not isinstance(selected, str) or not _VERSION.fullmatch(selected):
        raise HTTPException(status_code=400, detail="Invalid client resource version")
    return {
        "currentVersion": selected,
        "hotOssUrl": profile.get("hotOssUrl", Config.RES_URL),
        "server": profile.get("server", "cn_prod_main"),
    }
