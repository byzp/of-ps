from config import Config
from http_server.client_versions import resource_info


class DispatchHandler:
    @staticmethod
    def hot_update(params=None):
        resources = resource_info(params)
        return {
            "status": True, "message": "success",
            "hotOssUrl": resources["hotOssUrl"], "currentVersion": resources["currentVersion"],
            "server": resources["server"], "ssAppId": "c969ebf346794cc797ed6eb6c3eac089",
            "ssServerUrl": "https://te-of.inutan.com", "open_gm": True,
            "open_error_log": True, "open_netConnecting_log": True,
            "ipAddress": "127.0.0.1", "payUrl": "http://api-callback-of.inutan.com:19701",
            "isTestServer": True, "error_log_level": 2, "server_id": "10001", "open_cs": True,
        }

    @staticmethod
    def region_info(params=None):
        resources = resource_info(params)
        return {
            "status": True, "message": "success",
            "gate_tcp_ip": Config.GAME_SERVER_GADGET_IP,
            "gate_tcp_port": Config.GAME_SERVER_GADGET_PORT,
            "is_server_open": True, "text": "",
            "client_log_tcp_ip": Config.GAME_SERVER_GADGET_IP,
            "client_log_tcp_port": Config.GAME_SERVER_GADGET_PORT,
            "currentVersion": resources["currentVersion"],
            "photo_share_cdn_url": resources["photo_share_cdn_url"],
        }
