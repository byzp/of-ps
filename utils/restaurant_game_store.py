# 餐厅经营小游戏持久化层(RestaurantGame.json)
# 进度已迁移到 utils/db.py 的 餐厅进度和明细表, 服务器重启不丢失
from config import Config
import random

from utils.res_loader import res
import utils.db as db
from utils import refresh
from proto.net_pb2 import QuestStatus


def _sheet(name):
    return res.get("RestaurantGame", {}).get(name, {}).get("datas", ())


def get_global_int(key, default):
    """GlobalConfig.json config: 按 key 取整型值(values[0])"""
    for e in res.get("GlobalConfig", {}).get("config", {}).get("datas", ()):
        if e.get("key") == key:
            vals = e.get("values", ())
            if (
                isinstance(vals, (list, tuple))
                and len(vals) > 0
                and isinstance(vals[0], (int, str))
            ):
                return int(vals[0])
            return default
    return default


def get_desk_bags(activity_id):
    """restaurant_desk_bag(i_d = activity_id): 格子列表
    [{bag_i_d, unlock_dungon_i_d(缺省=默认解锁, 注意表内拼写)}]"""
    for e in _sheet("restaurant_desk_bag"):
        if e.get("i_d") == activity_id:
            return e.get("restaurant_desk_bag_group_info", ())
    return ()


def get_dungeon_cfg(dungeon_id):
    """restaurant_dungeon: 关卡条目(activity_i_d/unlock_dungeon_i_d/is_refresh/
    restaurant_dungeon_group_info=顾客订单[{food_type, food_level, order_quantity}])"""
    for e in _sheet("restaurant_dungeon"):
        if e.get("i_d") == dungeon_id:
            return e
    return None


def get_first_dungeon_id(activity_id):
    """该活动的起始关卡: 无 unlock_dungeon_i_d 且非 is_refresh 的关卡(如 12000 -> 1001)"""
    for e in _sheet("restaurant_dungeon"):
        if (
            e.get("activity_i_d") == activity_id
            and not e.get("unlock_dungeon_i_d")
            and not e.get("is_refresh")
        ):
            return e["i_d"]
    return 0


def get_next_dungeon_id(activity_id, completed_id):
    """完成 completed_id 后解锁的下一关(unlock_dungeon_i_d == completed_id)"""
    for e in _sheet("restaurant_dungeon"):
        if (
            e.get("activity_i_d") == activity_id
            and e.get("unlock_dungeon_i_d") == completed_id
        ):
            return e["i_d"]
    return 0


def get_foods(activity_id):
    """restaurant_game_food(i_d = activity_id): 食物列表"""
    for e in _sheet("restaurant_game_food"):
        if e.get("i_d") == activity_id:
            return e.get("restaurant_game_food_group_info", ())
    return ()


def get_food_cfg(activity_id, food_id):
    for f in get_foods(activity_id):
        if f.get("food_i_d") == food_id:
            return f
    return None


def get_pool_cfg(activity_id, pool_id):
    """restaurant_random_pool: 购买奖池(food 列表 + rate_min/rate_max=购买价格区间)"""
    first = None
    for e in _sheet("restaurant_random_pool"):
        if e.get("activity_i_d") != activity_id:
            continue
        if e.get("i_d") == pool_id:
            return e
        if first is None:
            first = e
    return first if not pool_id else None


def get_quests(activity_id):
    """restaurant_game_quest(i_d = activity_id): {game_quest_i_d: 任务条目}
    条目: game_coin_i_d x game_coin + game_integral_item x game_integral 为奖励,
    param 为目标关卡 id(new_restaurant_game_quest_type 缺省 0=通关任务)"""
    for e in _sheet("restaurant_game_quest"):
        if e.get("i_d") == activity_id:
            return {
                g["game_quest_i_d"]: g
                for g in e.get("restaurant_game_quest_group_info", ())
                if g.get("game_quest_i_d")
            }
    return {}


def get_coin_item_id(activity_id):
    """玩法货币物品 id: 取任务表的 game_coin_i_d(表内为 1601 小游戏金币)"""
    for g in get_quests(activity_id).values():
        if g.get("game_coin_i_d"):
            return g["game_coin_i_d"]
    return Config.RESTAURANT_GAME_COIN_ITEM_ID


def get_customer_orders(dungeon_id):
    """咖啡厅每关首批为 9 位客人，后续订单批次不能累加到本关。

    原配置每行包含四批（各 9 位）。前期四批重复，后期首批与后三批不同，
    因此既不能累加整个列表，也不能用去重代替批次边界。
    """
    cfg = get_dungeon_cfg(dungeon_id)
    orders = (cfg or {}).get("restaurant_dungeon_group_info", ())
    selected = []
    count = 0
    for order in orders:
        quantity = order.get("order_quantity", 1)
        if quantity < 1 or count + quantity > 9:
            raise ValueError(f"invalid restaurant order batch: dungeon {dungeon_id}")
        selected.append(order)
        count += quantity
        if count == 9:
            break
    return selected


def build_customers(activity_id, dungeon_id):
    """order_quantity 是该类订单的客人数，每位客人只提交一份食物。"""
    customers = {}
    orders = get_customer_orders(dungeon_id)
    foods = get_foods(activity_id)
    for order in orders:
        candidates = [
            f["food_i_d"]
            for f in foods
            if f.get("food_type") == order.get("food_type")
            and f.get("food_level") == order.get("food_level")
            and f.get("food_i_d")
        ]
        for _ in range(max(order.get("order_quantity", 1), 1)):
            customers[len(customers) + 1] = {
                "food": random.choice(candidates) if candidates else 1,
                "remain": 1,
                "status": False,
            }
    return customers


def normalize_state(state, activity_id):
    """迁移旧版多份订单并惰性刷新游戏日；主线关卡的未完成进度跨日保留。"""
    day = refresh.day_index()
    cfg = get_dungeon_cfg(state["dungeon_id"])
    if state.get("customer_version", 0) < 2:
        old_customers = state["customers"]
        customers = build_customers(activity_id, state["dungeon_id"])
        served = 0
        old_foods = []
        if state.get("customer_version", 0) == 0:
            # 初版按每个配置条目存一位多份订单顾客，保留已提交的份数。
            for old_index, order in zip(sorted(old_customers), (cfg or {}).get("restaurant_dungeon_group_info", ())):
                old = old_customers[old_index]
                quantity = max(order.get("order_quantity", 1), 1)
                served += quantity if old["status"] else max(0, quantity - old["remain"])
                old_foods.extend([old["food"]] * quantity)
        else:
            # 上版错误展开了 36 位：已服务的客人计入本关 9 位目标。
            for old_index in sorted(old_customers):
                old = old_customers[old_index]
                served += bool(old["status"])
                old_foods.append(old["food"])
        for index, customer in customers.items():
            if index <= len(old_foods):
                customer["food"] = old_foods[index - 1]
            customer["status"] = index <= served
            customer["remain"] = 0 if customer["status"] else 1
        state["customers"] = customers
        state["customer_version"] = 2
    state.setdefault("refresh_clears", 0)
    state.setdefault("refresh_rewards", 0)
    state.setdefault("login_reward_day", -1)
    if state.get("refresh_day") != day:
        if cfg and cfg.get("is_refresh"):
            state["customers"] = build_customers(activity_id, state["dungeon_id"])
            state["day_refreshed"] = True
        state["refresh_day"] = day
    # 旧状态可能停在已完成的末位客人，进入时立即推进，不等待次日。
    advance_if_cleared(state, activity_id)


def quest_status(state, cfg):
    """主线奖励一次；循环关每次通关可领；登录任务每天可领一次。"""
    if cfg.get("is_refresh"):
        if cfg.get("new_restaurant_game_quest_type") == 1:
            return (QuestStatus.QuestStatus_Finish
                    if state["login_reward_day"] == refresh.day_index()
                    else QuestStatus.QuestStatus_Completed)
        if state["refresh_clears"] > state["refresh_rewards"]:
            return QuestStatus.QuestStatus_Completed
        return (QuestStatus.QuestStatus_Finish if state["refresh_rewards"]
                else QuestStatus.QuestStatus_InProgress)
    if cfg["game_quest_i_d"] in state["rewarded_quests"]:
        return QuestStatus.QuestStatus_Finish
    if not cfg.get("new_restaurant_game_quest_type") and cfg.get("param") in state["completed"]:
        return QuestStatus.QuestStatus_Completed
    return QuestStatus.QuestStatus_InProgress


def mark_quest_rewarded(state, cfg):
    if cfg.get("is_refresh"):
        if cfg.get("new_restaurant_game_quest_type") == 1:
            state["login_reward_day"] = refresh.day_index()
        else:
            state["refresh_rewards"] += 1
    else:
        state["rewarded_quests"].add(cfg["game_quest_i_d"])


def grid_unlocked(state, bag_cfg):
    """格子解锁: 无 unlock_dungon_i_d 默认解锁, 否则需已通关对应关卡"""
    need = bag_cfg.get("unlock_dungon_i_d", 0)
    return not need or need in state["completed"]


def advance_if_cleared(state, activity_id):
    """全部顾客完成后结算通关: 记录 completed 并进入下一关
    (末关 1030 后进入 is_refresh 循环关 1000, 循环关通关后重开自身)。
    返回是否发生了通关。"""
    customers = state["customers"]
    if not customers or not all(c["status"] for c in customers.values()):
        return False
    dungeon_id = state["dungeon_id"]
    state["completed"].add(dungeon_id)
    cfg = get_dungeon_cfg(dungeon_id)
    if cfg and cfg.get("is_refresh"):
        state["refresh_clears"] += 1
    next_id = get_next_dungeon_id(activity_id, dungeon_id)
    if not next_id:
        if cfg and cfg.get("is_refresh"):
            next_id = dungeon_id  # 循环关重开
    if next_id:
        state["dungeon_id"] = next_id
        state["customers"] = build_customers(activity_id, next_id)
    return True


def get_state(player_id, activity_id):
    """返回该玩家该活动的餐厅状态"""
    state = db.get_restaurant_state(player_id, activity_id)
    if state is not None:
        # set 不能 pickle, 反序列化后恢复
        if not isinstance(state.get("completed"), set):
            state["completed"] = set(state.get("completed", ()))
        if not isinstance(state.get("rewarded_quests"), set):
            state["rewarded_quests"] = set(state.get("rewarded_quests", ()))
        normalize_state(state, activity_id)
        return state
    bags = get_desk_bags(activity_id)
    if bags:
        grids = {b["bag_i_d"]: 0 for b in bags if b.get("bag_i_d")}
    else:
        grids = {i: 0 for i in range(1, Config.RESTAURANT_GRID_COUNT_FALLBACK + 1)}
    dungeon_id = get_first_dungeon_id(activity_id)
    state = {
        # 当前关卡(restaurant_dungeon)
        "dungeon_id": dungeon_id,
        # 已通关关卡 id 集合(用于格子解锁与任务判定)
        "completed": set(),
        # 格子: bag_i_d -> food_i_d(0 表示空)
        "grids": grids,
        # 顾客: index -> {"food", "remain", "status"}
        "customers": build_customers(activity_id, dungeon_id),
        # 已领奖的任务 id
        "rewarded_quests": set(),
        "special_weight": get_global_int("RestaurantGameBaseWeight", 10),
        "customer_version": 2,
        "refresh_day": refresh.day_index(),
        "refresh_clears": 0,
        "refresh_rewards": 0,
        "login_reward_day": -1,
    }
    db.set_restaurant_state(player_id, activity_id, state)
    return state


def save_state(player_id, activity_id, state):
    """持久化餐厅状态"""
    db.set_restaurant_state(player_id, activity_id, state)
