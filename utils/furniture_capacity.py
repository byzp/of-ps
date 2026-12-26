"""家具承载按实际摆放点数计算，背包库存和保存的预设不占承载。"""

from network.msg_id import MsgId
from proto.net_pb2 import FurnitureDetailsInfo, GetGardenInfoRsp, StatusCode
from server import furniture_state, scene_data
from utils import db, life_skill_store
from utils.res_loader import table_rows


def point_costs():
    return {
        int(row["item_i_d"]): int(row["home_item_point_num"])
        for row in table_rows("HomeItem", "home_item")
        if isinstance(row, dict) and isinstance(row.get("item_i_d"), (int, str))
        and isinstance(row.get("home_item_point_num"), (int, str))
    }


def private_limit(player_id):
    """私人花园基础承载加已学成的收纳技能；兼容已保存的更高自定义上限。"""
    base = 50000
    for row in table_rows("GlobalConfig", "config"):
        if not isinstance(row, dict) or row.get("key") != "PrivateHomeItemPointMax":
            continue
        values = row.get("values")
        if isinstance(values, (list, tuple)) and values and isinstance(values[0], (int, str)):
            configured = int(values[0])
            if configured > 0:
                base = configured
        break
    effects = life_skill_store.active_effects(player_id, 3)
    bonus = max(0, int(effects.get(19, (0, 0))[0]))
    saved = db.get_garden_info(player_id)[3]
    return max(base + bonus, saved if isinstance(saved, int) else 0)


def garden_info(player_id):
    """重算本人私人花园的承载；不使用可能过期的 garden_info.furniture_num。"""
    response = GetGardenInfoRsp(status=StatusCode.StatusCode_OK)
    info = response.garden_info
    info.likes_num, info.access_num, _, _, info.is_open = db.get_garden_info(player_id)
    costs = point_costs()
    for row in db.get_furniture(9999, player_id):
        if row[2] == player_id:
            furniture = FurnitureDetailsInfo.FromString(row[-1])
            info.furniture_num += costs.get(furniture.furniture_item_id, 0)
    info.furniture_limit_num = private_limit(player_id)
    info.password, info.password_expire_time = db.get_garden_password(player_id)
    return response


def send_garden_info(session, packet_id=0):
    session.send(MsgId.GetGardenInfoRsp, garden_info(session.player_id), packet_id)


def fill_scene(session, target):
    """主人布局、访客临时家具和手持家具分别同步；空场景也明确初始化。"""
    target.SetInParent()
    costs = point_costs()
    for row in furniture_state.placed_furnitures(session):
        owner_id, furniture_id = row[2], row[3]
        details = FurnitureDetailsInfo.FromString(row[-1])
        permanent = session.scene_id == 9999 and owner_id == session.channel_id
        if permanent:
            target.garden_furniture_info_map[furniture_id].CopyFrom(details)
        else:
            entry = target.other_player_furniture_info_map[furniture_id]
            entry.player_id = owner_id
            entry.furniture_info.CopyFrom(details)
        # 私人布局由主人占用；访客只受临时摆放区域承载影响。
        if not permanent or session.player_id == session.channel_id:
            target.furniture_current_point_num += costs.get(details.furniture_item_id, 0)
    for other in scene_data.get_scene_sessions(session.scene_id, session.channel_id):
        holding = other.scene_player.status
        if holding.id == 7001 and holding.value1 > 0 and holding.value2 in costs:
            entry = target.player_handing_furniture_info_map[holding.value1]
            entry.player_id = other.player_id
            entry.furniture_info.furniture_id = holding.value1
            entry.furniture_info.furniture_item_id = holding.value2
