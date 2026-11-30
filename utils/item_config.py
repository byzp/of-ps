"""背包物品依赖的客户端配置检查。"""

from proto.net_pb2 import EBagItemTag
from utils.res_loader import table_rows


def has_client_config(item_id, item_tag):
    """功能/被动能力物品必须有配套表行，其余物品保持原有处理。"""
    if item_tag == EBagItemTag.EBagItemTag_UnlockItem:
        rows = table_rows("PlayerUnlock", "player_unlock")
    elif item_tag == EBagItemTag.EBagItemTag_AbilityItem:
        rows = table_rows("PlayerAbility", "player_ability")
    else:
        return True
    return any(isinstance(row, dict) and row.get("i_d") == item_id for row in rows)
