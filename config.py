from proto.net_pb2 import EArchaeologyType, EBagItemTag, LifeType, QuestStatus
from network.msg_id import MsgId
from utils import resource_config as resources


class Config:
    # 区服与运行开关
    SERVER_NAME = "aac"
    # 当前区服配置查询。
    GENERIC_GAME_REGION_QUERY_ID = 6
    GENERIC_GAME_REGION_ID = 1003
    VERIFY_TOKEN = True
    HANDLERS_PACKAGE = "handlers"

    # 游戏服务监听与对外地址
    GAME_SERVER_GADGET_IP = "127.0.0.1"  # access
    GAME_SERVER_GADGET_PORT = 11033
    GAME_SERVER_IP = "0.0.0.0"  # listen
    GAME_SERVER_PORT = 11033

    # HTTP、资源与文件存储
    HTTP_HOST = "0.0.0.0"
    # HTTP 监听端口列表；[] 关闭 HTTP，资源地址默认使用第一个端口。
    # 所有端口的登录请求共用同一个按 IP 计数的限流器。
    HTTP_PORT = [21000]
    OPEN_GM = False  # HTTP dispatch 下发的客户端 GM 开关。
    CLIENT_VERSIONS_PATH = "resources/client_versions.json"
    RES_URL = f"http://{GAME_SERVER_GADGET_IP}:{HTTP_PORT[0] if HTTP_PORT else 0}/Resources"
    # 照片原始WebP数据的本地保存目录，与客户端按分享码读取的HTTP接口共用。
    PHOTO_STORAGE_DIR = "data/photos"

    # !!! 使用反向代理时，必须关闭下面前两项 HTTP_RATE_LIMIT 和 GAME_IP_CONNECTION_LIMIT(第一个值设为0)
    # !!! Reverse proxy: disable HTTP_RATE_LIMIT and GAME_IP_CONNECTION_LIMIT(set their first element to 0)
    # HTTP_RATE_LIMIT = [拒绝阈值, 衰减周期秒数, 每周期减少次数]。
    # 仅登录/注册/令牌验证接口的 POST 请求共用每个 IP 的计数
    # 本次访问（含被拒绝的访问）先加 1，计数 >= 阈值时返回 HTTP 429 / rate limit。
    # 默认第 6 次连续访问被拒绝；
    # 每经过完整 3 秒减 1，下限为 0；新请求不会推迟已有计数的衰减时间。
    # 将第一个元素设为 0 可关闭，例如 [0, 3, 1]。
    HTTP_RATE_LIMIT = [6, 3, 1]
    # GAME_IP_CONNECTION_LIMIT = [每个 IP 同时允许的游戏 TCP 连接数]。
    # 包括未认证连接；默认保留前 7 个，第 8 个新连接直接关闭，已有连接不受影响。
    # 断开后释放名额；[0] 关闭。仅限制客户端游戏连接，不限制互联模块。
    GAME_IP_CONNECTION_LIMIT = [7]
    # CLIENT_PACKET_RATE_LIMIT = [突发包数上限, 衰减周期秒数, 每周期减少包数]。
    # 每条客户端连接独立计数：每收到一个完整协议包加 1，每完整 1 秒减 20，
    # 下限为 0；允许登录等场景短时突发最多 100 包，计数 > 100 时发送 KICK 并强制断开。
    # 长期可持续速率为每秒 20 包；超过此速率会持续积累计数直至踢下线。
    # 认证前后使用同一上限；从第一包起始终计数，认证、登录和读取主数据均不重置计数。
    # 粘包逐包计数、拆包收齐后计数，服务器发包不计数；首元素为 0 时关闭。
    CLIENT_PACKET_RATE_LIMIT = [100, 1, 20]

    # 联服连接
    LINK_OTHER_SERVER = True
    SELF_ADDR_IS_PUBLIC = False  # NAT 后设为 False
    LINK_LISTEN = ("0.0.0.0", 11000)
    SELF_ADDR = ("0.0.0.0", 11000)
    LINK_POOL = []
    LINK_POOL_CACHE = "./link_pool.json"
    # 跨服社交使用的稳定服务器标识；留空时首次启动自动生成并写入 LINK_SERVER_ID_PATH。
    # 重启进程后保持不变，其他服据此识别好友所属的服务器（Config.SERVER_NAME 用于显示）。
    LINK_SERVER_ID = ""
    LINK_SERVER_ID_PATH = "./link_server_id.txt"
    # 跨服好友请求等同步 RPC 的等待时间（秒）。
    SOCIAL_RPC_TIMEOUT = 5.0

    # 数据库
    DB_PATH = "./data/player.db"
    IN_MEMORY = False  # False=文件库；True=内存库（默认 save/退出快照，可启用下方异步写盘）
    IN_MEMORY_ASYNC_WRITE = False  # 仅 IN_MEMORY=True 时生效：内存读写，独立线程持续写盘
    IN_MEMORY_WRITE_QUEUE_LIMIT = 10000  # 待写批次数告警线；超限只告警，不阻塞、不丢弃
    IN_MEMORY_WRITE_INTERVAL = 1.0  # 仅磁盘连接定时提交（秒）；save/退出立即排空并提交

    # 线程、同步与调试
    PACKET_POOL_MIN_WORKERS = 4
    PACKET_POOL_MAX_WORKERS = 1024
    # 动作广播按场景/频道分片。相同频道固定落在同一独立线程，保留广播顺序。
    ACTION_SYNC_WORKERS = 4
    # 场景移动记录每个 tick 合并广播一次，即每 200ms 一次。
    SERVER_MAX_TPS = 5
    # 场景状态广播与体力恢复轮询间隔，单位：现实秒。
    SCENE_STATE_SYNC_INTERVAL = 60.0
    STAMINA_SYNC_INTERVAL = 5
    COMPRESS_THRESHOLD = 0
    # 家具库存可能一次同步数百种，跳过家具库存通知的逐包调试日志。
    DEBUG_PACKET_PASS = [
        MsgId.PlayerPingReq, MsgId.PlayerPingRsp,
        MsgId.PlayerSceneRecordReq, MsgId.PlayerSceneSyncDataNotice,
        MsgId.ClientLogAuthReq, MsgId.ClientLogAuthRsp, MsgId.FurnitureItemChangeNotice,
    ]
    # 连续中断信号确认退出的时间窗口，单位：秒。
    CMD_SIGINT_WINDOW = 10.0


    REJECT_PAYMENT = False  # CreatePayOrderReq
    # 新玩家与教程
    SKIP_QUESTS = False  # 同时跳过客户端的新手引导。
    # 新号初始未开放的功能。
    INITIAL_UNLOCK_FUNCTIONS = ()
    INITIAL_QUEST_IDS = (910121, 910122, 910131, 910111, 900111, 900112, 900113, 910112)
    NEW_PLAYER_ITEMS = {
        2020: 10,
        8000: 1,
        116: 230,
        2073: 10,
        2074: 10,
        115: 140,
        5000: 1,
        2070: 10,
        2071: 10,
        2072: 10,
        132: 1,
        2050: 10,
    }
    # 新号注册赠礼。
    NEW_PLAYER_MAIL_REWARDS = (
        ("20万预约庆贺礼", ((4100292, 1), (4100293, 1))),
        ("甜蜜贴贴、好礼送达", ((4645001, 1),)),
        ("预约奖励补发", ((125, 20),)),
    )
    TUTORIAL_SCENE_ID = resources.ResourceValue(resources.global_int, "Player_Initial_Scenario_ID")
    # 教程完成后新增的功能。
    TUTORIAL_UNLOCK_FUNCTIONS = (
        100000009,
        100000003,
        100000006,
        100000021,
    )
    # 剧情附赠映像奖池是 Story.reward + 1000，通过邮件发放。
    STORY_EXTRA_REWARD_OFFSET = 1000
    STORY_REWARD_MAIL_MODEL = 14
    # 教学对话与剧情结算共用奖池去重，避免首张映像发放两次。
    TUTORIAL_TALK_MAIL_REWARDS = {1000981: (14, 2011108)}
    # 教程场景宝箱只掉金币。
    TUTORIAL_BOX_COIN_ID = 101
    TUTORIAL_BOX_COIN_NUM = 100
    # 一次性箱固定奖励。
    TUTORIAL_BOX_REWARDS = {
        30001: (101, 10),
        3001: (101, 100),
        30002: (102, 10),
        3002: (101, 1000),
    }

    # 世界、时间与天气
    # 世界到场景组。
    WORLD_SCENES = {
        1: (1, 1000, 1001, 1002, 1003),
        2: (2,),
        3: (3,),
        4: (4,),
        5: (5,),
    }
    INSTANCE_SCENE_TYPE = 2
    # 服务器游戏日以 UTC+8 的 05:00 为界，不使用宿主机本地时区。
    SERVER_TIMEZONE_UTC_OFFSET_HOURS = 8
    DAY_RESET_HOUR = resources.ResourceValue(resources.global_int, "SystemRefreshTime")
    WEEK_RESET_WEEKDAY = 0  # 周一，沿用同一时区及每日刷新小时。
    INITIAL_GAME_TIME_SECONDS = 21600
    GAME_DAY_REAL_SECONDS = resources.ResourceValue(resources.global_int, "Tod_Diurnal_Cycle")
    # 天气预报消息与窗口。
    WEATHER_FORECAST_MESSAGE_ID = 4
    WEATHER_FORECAST_HOURS = resources.ResourceValue(resources.global_int, "WeatherForecastHour")
    WEATHER_RAIN_HOURS = 2
    # 区域装置首次激活奖励：初始空间的 101 不发放，开放世界装置均发放。
    AREA_UNLOCK_REWARDS = ((1, 300), (102, 10), (101, 1000))
    AREA_REWARD_POOL_BASE = 300000
    AREA_REWARD_REGIONS = {1001: 51, 1002: 52, 1003: 53}

    # 角色、装备与掉落等级
    # 角色升级允许消耗的经验道具物品 ID。
    CHARACTER_LEVEL_UP_ENERGY_ITEMS = resources.ResourceValue(resources.global_ints, "CharacterLevelUpNeedItem")
    # 官服使用徽章5000表示未佩戴，0不表示空徽章。
    DEFAULT_BADGE_ID = 5000
    # 随机掉落与指定等级生成的武器、防具等级上限。
    EQUIPMENT_MAX_LEVEL = 100
    # 防具主、副属性按0–100随机参数下发，客户端结合等级配置计算实际数值。
    ARMOR_PROPERTY_ROLL_MAX = 100
    # 武器攻击下发1–100插值参数，平衡、暴击及副属性下发0–100。
    WEAPON_PROPERTY_ROLL_MAX = 100
    # 服务端装备掉落规则；客户端资源未提供对应的结构化字段。
    WORLD_EQUIPMENT_LEVEL_CAPS = (39, 49, 59, 79, 89, 100)
    WORLD_EQUIPMENT_HIGH_QUALITY_BONUS = (0, 0.19, 0.36, 0.52, 0.67, 0.80)
    TEAM_WEAPON_DROP_RATE = 0.4
    # 内部疲劳额度按百分数计算；客户端至多显示100%，统一游戏日恢复。
    DROP_RATE_DEFAULT = 100
    KILL_DROP_RATE_MINIMUM = resources.ResourceValue(resources.global_percent, "BattleDrop_Decay_LowerLimit")
    TREASURE_DROP_RATE_MINIMUM = resources.ResourceValue(resources.global_percent, "TreasureDrop_Decay_LowerLimit")
    KILL_DROP_RATE_DECAY = resources.ResourceValue(resources.global_percent, "BattleDrop_Decay_Ratio")
    TREASURE_DROP_RATE_DECAY = resources.ResourceValue(resources.global_percent, "TreasureDrop_Decay_Ratio")
    TREASURE_DROP_RATE_MAXIMUM = 133
    KILL_DROP_RATE_MAXIMUM = 200
    # Monster.new_tag：普通、精英、首领；只在实际掉落时扣减。
    KILL_DROP_RATE_COSTS = {1: 1, 2: 5, 3: 10}
    LUCKY_DROP_RATE_COST = 1
    # 菲在40%队伍分支中的份额回归完全随机武器。
    UNIVERSAL_WEAPON_CHARACTER_ID = 101001

    # 背包、快速获取与体力精力
    # 临时背包基础格子数；星云树增加固定格子后再应用宠物百分比。
    TEMP_PACK_BASE_MAX = resources.ResourceValue(resources.global_int, "Player_BattleBag_Max_Count")
    # 可堆叠物品数量范围：[负数下限, 正数上限]，包含累计库存；经验道具共用正数上限。
    STACKABLE_ITEM_LIMITS = [-2_000_000_000, 2_000_000_000]
    # 数量关联 uint32 的堆叠物品 ID：1 为玩家经验；下限为 0，上限同时遵守协议范围。
    # 仅限制这些物品，独立保存的角色/装备成长、技能等级和熟练度不参与。
    STACKABLE_ITEM_UNSIGNED_IDS = [1]
    # 物品实例对应的 protobuf 字段名。
    ITEM_MGR_INSTANCE_FIELDS = ("weapon", "poster", "armor", "pet", "furniture", "treasure")
    # 按实例管理的物品标签。
    ITEM_MGR_INSTANCE_TAGS = (2, 3, 5, 56, 53)
    # 角色卡物品标签。
    ITEM_MGR_CARD_TAG = 7
    # 星石不足时按1:1消耗菱石补齐，优先使用星石。
    STAR_STONE_ITEM_ID = 102
    DIAMOND_ITEM_ID = 108
    VITALITY_ITEM_ID = 10
    PLAYER_VITALITY_BUY_TIERS = resources.ResourceValue(resources.global_costs, "Player_Vitality_Buy_Times", 3)
    BASE_VITALITY_MAX = resources.ResourceValue(resources.global_int, "Player_Vitality_Max_Count")
    ENERGY_ITEM_ID = 11
    PLAYER_ENERGY_BUY_TIERS = resources.ResourceValue(resources.global_costs, "Player_Energy_Buy_Times", 3)
    BASE_ENERGY_MAX = resources.ResourceValue(resources.global_int, "Player_Energy_Max_Count")
    # 每轮经验 = 体力 ×10。
    EXP_PER_VITALITY = 10
    # 快速获取材料的星石支付模式（ItemSweepReq.is_sweep=False）。
    QUICK_OBTAINING_CURRENCY_ITEM_ID = 102
    NONE_REWARD = 999999999

    # 副本、战斗与排行
    # 活动秘境仅在窗口内显示。
    EVENT_DUNGEON_WINDOWS = {}
    # 特训任务类型与宝箱扣费模式。
    MATERIAL_DUNGEON_TYPE = 7
    WEAPON_DUNGEON_ROOT_ID = 220501
    DUNGEON_BOX_CONSUMPTION_MODE = 2
    DUNGEON_REWARD_MULTIPLIERS = resources.ResourceValue(resources.dungeon_reward_multipliers)
    # 特训掉落数量按难度递增，封顶 6。
    DUNGEON_DROP_COUNTS_BY_TIER = (1, 2, 3, 4, 5, 6)
    # 秘境 CoinInfos 收集点的固定奖励，官服 CollectCoinRsp 为106×1。
    DUNGEON_COIN_REWARD = (106, 1)
    # 秘境最终箱附带1张普通招募券，异变空间仅首次领取首领箱时发放。
    DUNGEON_FINAL_BOX_REWARDS = ((104, 1),)
    # 异变空间首领箱每轮的基础金币和经验饮料，饮料逐瓶随机分配。
    MUTATION_BOSS_BOX_CURRENCY = (101, 500)
    MUTATION_BOSS_BOX_EXP_ITEM_IDS = (190, 191)
    MUTATION_BOSS_BOX_EXP_ITEM_COUNT = 5
    # 已知战斗结算经验。
    BATTLE_CHARACTER_EXP = {
        ("encounter", 1073): 137,
        ("flag", 110300): 150,
        ("flag", 110220): 187,
        ("flag", 110230): 187,
    }
    # 排行榜最多返回的条目数。
    MAX_RANK_ENTRIES = 50
    # 联合演算排名以万分比下发；凭证每日凌晨5点重置，赛季奖励使用邮件25。
    RANK_RATIO_SCALE = 10000
    # 深渊切换下半后的开局保护秒数；保护期结束才响应开始战斗并计时。
    ABYSS_LOWER_START_PROTECTION_SECONDS = 5
    BOSS_RUSH_RANK_MAIL_MODEL = 25
    # 联合演算同名补给箱共用防具候选池；每个箱子只随机获得一件。
    BOSS_RUSH_SUPPLY_BOX_POOLS = {6022010: 6022050, 6022050: 6022050}

    # 世界掉落与宝箱
    # 普通怪掉落概率与数量。
    NORMAL_MONSTER_DROP_CHANCE = 0.2
    NORMAL_MONSTER_DROP_COUNT = (1, 2)
    NORMAL_MONSTER_DROP_WEIGHTS = ((2, 1), (3, 4), (8, 2))
    NORMAL_MONSTER_MATERIAL_COUNT = (1, 3)
    NORMAL_MONSTER_MATERIAL_SPIN_TYPE = 1
    # 场景宝箱缺少刷新配置时的间隔，单位：秒；显式配置为 0 的一次性宝箱不使用此值。
    DEFAULT_SCENE_REFRESH_INTERVAL = 14400
    # 普通箱本地掉落配置。
    NORMAL_BOX_CURRENCY = (101, 10)
    NORMAL_BOX_COIN_COUNT = (50, 250)
    NORMAL_BOX_EQUIPMENT_COUNT = (1, 2)
    NORMAL_BOX_MATERIAL_IDS = (3004, 3005)
    NORMAL_BOX_MATERIAL_COUNT = (1, 3)
    NORMAL_BOX_MATERIAL_CHANCE = 0.5
    SUPPLY_BOX_COIN_ITEM_ID = 101
    SUPPLY_BOX_COIN_COUNT = (50, 100)
    SUPPLY_BOX_COOLDOWN_MINUTES = resources.ResourceValue(resources.global_ints, "SupplyBox_Random_Time")
    SUPPLY_BOX_STAR_CHANCE = 0.1
    SUPPLY_BOX_STAR_COUNT = (1, 3)
    COLLECTION_BOX_REWARDS = {
        101005: (1102, 1),
        101007: (1101, 1),
        101008: (5041907, 1),
        101103: (4200203, 1),
    }
    # 旗帜战结算生成的动态宝箱模板。
    BATTLE_TREASURE_BOX_ID = resources.ResourceValue(resources.single_row_id, "TreasureBox", "encounter_treasure_box")
    # 限时挑战奖励复用通用动态宝箱模板与掉落，结算后由玩家开箱领取。
    CHALLENGE_TREASURE_BOX_ID = resources.ResourceValue(resources.single_row_id, "TreasureBox", "encounter_treasure_box")
    # 解谜与场景小游戏的动态宝箱奖励；教学场景使用上方的教学箱奖励。
    PUZZLE_BOX_REWARDS = ((102, 10),)

    # 招募、祈愿与每日月亮
    # 本区服可见招募池。
    GACHA_VISIBLE_IDS = (1000, 4000, 103005, 2000)
    # 服务端招募规则；客户端资源未提供对应的结构化概率及保底字段。
    GACHA_FIVE_STAR_RATE = 0.005
    GACHA_FIVE_STAR_PITY = 70
    GACHA_FOUR_STAR_RATE = 0.05
    GACHA_FOUR_STAR_PITY = 10
    # 罗塔优选心愿物品每抽初始概率；连续未命中每满10抽增加5个百分点。
    GACHA_FASHION_WISH_RATE = resources.ResourceValue(resources.fashion_wish_rate, 0)
    GACHA_FASHION_WISH_RATE_STEP = resources.ResourceValue(resources.fashion_wish_rate, 1)
    GACHA_FASHION_WISH_STEP_DRAWS = resources.ResourceValue(resources.table_int, "Gacha", "info", 4000, "method2_count")
    WISH_STONE_ITEM_ID = 125
    WISH_FRAGMENT_ITEM_ID = 124
    LIFE_WISH_FRAGMENT_CHANCE = 0.1
    # 资源表未配置招募慰劳品概率；每抽独立以 10/3% 概率额外获得一个碎片。
    GACHA_WISH_FRAGMENT_CHANCE = 10 / 3 / 100
    # 每日祈愿任务的首次开放节点及对应功能；非 skip 模式登录按持久状态恢复。
    DAILY_TASK_UNLOCK_QUEST_ID = 101011
    DAILY_TASK_UNLOCK_FUNCTION_ID = 100000045
    # 地图事件同时存在的数量上限，待领奖的事件也占名额。
    MAP_EVENT_QUEST_LIMIT = resources.ResourceValue(resources.global_int, "RandomQuestGetNum")
    MAP_EVENT_UNLOCK_QUEST_ID = 101012
    PART_TIME_QUEST_LIMIT = resources.ResourceValue(resources.global_int, "DayFiveQuestMaxNum")
    # 客户端没有家具加工玩法，不能分配此任务。
    PART_TIME_DISABLED_QUEST_IDS = (500118,)
    # 官服不分配“切换频道1次”祈愿任务。
    DAILY_TASK_DISABLED_QUEST_IDS = (522002,)
    # (奖励倍率, 每周次数, 资源表中的抽取权重)。
    PART_TIME_QUEST_BONUSES = resources.ResourceValue(resources.part_time_bonuses)
    # 祈愿击杀碎片奖励。
    MOON_KILL_REWARD_CHANCE = 1.0
    MOON_KILL_REWARD_POOL = 107
    MOON_KILL_REWARD_SOURCE_ID = 1101
    # 每日大月亮：学园固定点位，其余场景每日选一张地图并抽取6个点位。
    EMOTION_MOON_COLLECTION_TYPE = 11
    EMOTION_MOON_FIXED_SCENE_ID = 1003
    EMOTION_MOON_DAILY_COUNT = 6
    EMOTION_MOON_REGION_SCENES = {50: 1000, 51: 1001, 52: 1002, 53: 1003}

    # 探索调查与间隙
    EXPLORE_COLLECT_REWARD_COUNT = 5
    EXPLORE_REWARD_COUNT_PER_ITEM = 10
    # 间隙调查难度0/1/2分别对应两个、两个、一个地点，领奖时发现间隙的概率。
    EXPLORE_INTERVAL_CHANCES = {0: 0.5, 1: 0.75, 2: 1.0}
    EXPLORE_INTERVAL_IDS = {0: 101, 1: 102, 2: 103}
    # 间隙完成奖励：固定随机一把四季钥匙、100经验、1000金币。
    INTERVAL_KEY_ITEMS = (711, 712, 713, 714)
    INTERVAL_FIXED_REWARDS = ((1, 100), (101, 1000))
    # 女装之魂（1天）20%概率一个，招募券10%概率一张，分别判定。
    INTERVAL_RANDOM_REWARDS = ((481, 1, 0.2), (104, 1, 0.1))
    INTERVAL_REWARD_MAIL_MODEL = 6

    # 采集、生活与宠物
    # 采集钥匙对应的资源岛副本；TeleportKey表只提供场景解锁条件，
    # 目标按六种钥匙及Dungeon资源岛的配置顺序对应，通用钥匙随机选择。
    TELEPORT_KEY_DUNGEONS = {
        700: (9710301, 9720301, 9730301, 9740301, 9750301, 9760301),
        711: (9710301,),
        712: (9720301,),
        713: (9730301,),
        714: (9740301,),
        715: (9750301,),
        716: (9760301,),
    }
    # Gather.new_weapon_type -> 客户端eGatherType、普通采集额度列、幸运采集额度列。
    GATHER_LIMIT_FIELDS = {
        4: (0, "flower_num", "lucky_finishflower_num"),
        5: (1, "wood_num", "lucky_finishwood_num"),
        6: (2, "stone_num", "lucky_finishstone_num"),
        7: (3, "butterfly_num", "lucky_finishbutterfly_num"),
        8: (4, "water_num", "lucky_finishwater_num"),
        15: (5, "pick_num", "lucky_finishpick_num"),
    }
    # 采集产出物 id 前缀 -> (基础类型, 星符聚合类型, 世界计数子类)
    GATHER_PREFIX = {
        201: (61, 107, "g_plant"),  # 采集植物
        202: (62, 110, "g_wood"),  # 伐木
        203: (63, 109, "g_mine"),  # 挖矿
        204: (64, 108, "g_bug"),  # 捕虫
        205: (65, 111, "g_water"),  # 装水
        206: (66, None, None),  # 拾取
    }
    PET_CATCH_RATES = [0.3, 0.5, 0.7, 1.0]
    # 生活等级表: life_type → (文件, 子表, 消耗字段前缀)
    LIFE_LEVE_UP_LEVEL_TABLES = {
        LifeType.LIFE_TYPE_Cooking: ("Cooking", "cook_level", "need_item"),
        LifeType.LIFE_TYPE_Fishing: ("Fishing", "fishing_level", "up_level_need_item"),
        LifeType.LIFE_TYPE_Making: ("Make", "make_level", "need_item"),
        LifeType.LIFE_TYPE_Handicraft: ("Handicraft", "handicraft_level", "need_item"),
        LifeType.LIFE_TYPE_Sewing: ("Spin", "spin_level", "need_item"),
        LifeType.LIFE_TYPE_Gathering: ("LifeGather", "life_gather", "need_item"),
    }
    # 生活技能表: life_type → (文件, 子表, 条目键, 等级键, 材料键)
    LIFE_SKILL_LEVEL_UP_SKILL_TABLES = {
        1: (
            "Cooking",
            "cook_spell",
            "cook_spell_items",
            "need_cook_level",
            "cook_need_item",
        ),
        2: (
            "Fishing",
            "fishing_spell",
            "fishing_spell_items",
            "need_fish_level",
            "fishing_need_item",
        ),
        3: (
            "Make",
            "make_spell",
            "make_spell_items",
            "need_make_level",
            "make_need_item",
        ),
        4: (
            "Handicraft",
            "handicraft_spell",
            "handicraft_spell_items",
            "need_handicraft_level",
            "handicraft_need_item",
        ),
        5: (
            "Spin",
            "spin_spell",
            "spin_spell_items",
            "need_spin_level",
            "spin_need_item",
        ),
        6: (
            "LifeGather",
            "life_gather_spell",
            "life_gather_spell_items",
            "need_gather_level",
            None,
        ),
    }
    # 生活技能剩余学习时间每分钟1星石，不足一分钟向上取整。
    LIFE_SKILL_SPEEDUP_ITEM_ID = 102
    LIFE_SKILL_SPEEDUP_SECONDS_PER_ITEM = 60
    # 生活类型到成就表。
    LIFE_ACHIEVE_LIFE_TABLES = {
        LifeType.LIFE_TYPE_Cooking: ("Cooking", "cook_level", "cook_level_quest"),
        LifeType.LIFE_TYPE_Fishing: ("Fishing", "fishing_level", "fishing_level_quest"),
        LifeType.LIFE_TYPE_Making: ("Make", "make_level", "make_level_achieve"),
        LifeType.LIFE_TYPE_Handicraft: (
            "Handicraft",
            "handicraft_level",
            "handicraft_level_achieve",
        ),
        LifeType.LIFE_TYPE_Sewing: ("Spin", "spin_level", "spin_level_achieve"),
    }
    # 生活类型到道具成就表。
    LIFE_ACHIEVE_LIFE_ITEM_FAMILIES = {
        1: ("Cooking", "cook_food", "cook_food_quest_rewards"),
        2: ("Fishing", "fishing_info", "fish_achieve_rewards"),
        3: ("Make", "make_item", "make_achieve_rewards"),
        4: ("Handicraft", "handicraft_item", "handicraft_achieve_rewards"),
        5: ("Spin", "spin_item", "spin_achieve_rewards"),
        6: ("LifeGather", "life_gather_item", "life_gather_achieve_rewards"),
    }
    GET_LIFE_ACHIEVE_LIFE_TABLES = {
        1: ("Cooking", "cook_level", "cook_level_quest"),
        2: ("Fishing", "fishing_level", "fishing_level_quest"),
        3: ("Make", "make_level", "make_level_achieve"),
        4: ("Handicraft", "handicraft_level", "handicraft_level_achieve"),
        5: ("Spin", "spin_level", "spin_level_achieve"),
    }
    # 生活类型到成就表的映射。
    GET_LIFE_ACHIEVE_LIFE_ITEM_FAMILIES = {
        2: ("Fishing", "fishing_info", "fish_achieve_rewards"),
        3: ("Make", "make_item", "make_achieve_rewards"),
        4: ("Handicraft", "handicraft_item", "handicraft_achieve_rewards"),
        5: ("Spin", "spin_item", "spin_achieve_rewards"),
        6: ("LifeGather", "life_gather_item", "life_gather_achieve_rewards"),
    }

    # 收集、图鉴与考古
    # 收集时即完成领奖(自动到账型)的图鉴类型
    COLLECTING_AUTO_REWARD_TYPES = (8, 9)
    COLLECTING_CRYSTAL_REWARDS = ((103, 1),)
    # 图鉴类型到带 reward_i_d 分表的映射。
    COLLECTION_REWARD_SHEETS = {
        1: "collection_item_file",
        2: "collection_item_item",
        3: "collection_item_book",
        6: "collection_item_data",
        9: "collect_item_photo_item",
    }
    # 收藏类别对应 Level 表及等级条目；等级1起，按场景累计经验逐级扣除。
    COLLECTION_LEVEL_SHEETS = {
        1: "file_level",
        2: "collect_item_level",
        3: "book_level",
        4: "tape_level",
        5: "portal_level",
        6: "data_level",
        7: "photo_level",
        8: "crystal_level",
        9: "photo_item_level",
    }
    # 收藏ID的地区段：00教学、50舞台、51水晶球、52鸳鸯锅、53学园、99花园。
    COLLECTION_REGION_SCENES = {
        0: 100, 50: 1000, 51: 1001, 52: 1002, 53: 1003, 99: 9999,
    }
    # 图鉴类型 -> 客户端探索项目类型；10/11等额外收集不在探索分母中。
    COLLECTION_PROGRESS_TYPES = {1: 6, 2: 1, 3: 7, 4: 8, 5: 9, 6: 5, 7: 4, 8: 3, 9: 13}
    # 探索完成度包含的图鉴收集类型。
    EXPLORE_COLL_TYPES = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)
    # 探索收集子类型到成就条件类型。
    SUBTYPE_TO_TYPE = {
        "scenic": 11,
        "file": 12,  # 收集文件
        "collect": 13,  # 收集收藏品
        "book": 14,  # 收集书籍
        "tape": 15,  # 收集磁带
        "portal": 16,  # 激活传送点
        "data": 17,  # 收集资料
    }
    # 图鉴类型到收集子类型。
    COLL_TYPE_TO_SUB = {
        8: "crystal",
        1: "file",
        2: "collect",
        3: "book",
        4: "tape",
        5: "portal",
        6: "data",
        7: "photo",
    }
    # 收集子类型到星符成就类型。
    BADGE_SUB_TYPE = {
        "file": 91,
        "data": 92,
        "tape": 93,
        "book": 94,
        "crystal": 95,
        "scenic": 96,
        "photo": 97,
        "collect": 98,
    }
    # 考古图鉴类型到通用成就条件类型的映射。
    ARCHAEOLOGY_TYPE_TO_CONDITION = {
        0: 192,
        1: 188,
        2: 191,
        3: 190,
        4: 189,
    }
    TREASURE_ILLUSTRATION_INFO_ALL_TYPES = (
        EArchaeologyType.EArchaeologyType_Book,
        EArchaeologyType.EArchaeologyType_TreasureMap,
        EArchaeologyType.EArchaeologyType_Utensil,
        EArchaeologyType.EArchaeologyType_Furniture,
        EArchaeologyType.EArchaeologyType_Shovel,
    )
    # EArchaeologyType -> (资源文件, sheet)
    TREASURE_ILLUSTRATION_REWARD_TYPE_TABLES = {
        EArchaeologyType.EArchaeologyType_Book: ("Book", "book"),
        EArchaeologyType.EArchaeologyType_TreasureMap: ("Treasure", "treasure"),
        EArchaeologyType.EArchaeologyType_Utensil: ("Utensil", "utensil"),
        EArchaeologyType.EArchaeologyType_Furniture: ("Furniture", "furniture"),
        EArchaeologyType.EArchaeologyType_Shovel: ("Shovel", "shovel"),
    }
    # 藏宝图到挖掘奖励池的映射。
    DIG_POOLS = {
        5070001: (7000030, 7000040, 7000050, 7000060),
        5070002: (7000080, 7000090, 7000100),
    }
    FAIL_POOL = 7000010

    # 活动、月卡与战令
    # 本区服活动可见实例；不混入客户端表残留的其他区服活动。
    ACTIVITY_VISIBLE_IDS = (
        1001,
        4008,
        260830020,
        2001,
        260830103,
        2003,
        3001,
        260628074,
        260212013,
        260212014,
        260715017,
        260514010,
        260514011,
        260625012,
        260625013,
        260625014,
        260625015,
        260625016,
        260625017,
        260715010,
        260715011,
        7014,
        260715012,
        260715013,
        260212010,
        260715014,
        260715015,
        260715016,
        260715018,
        260715019,
        260514013,
        260715020,
        260715021,
        260730010,
        260815010,
        260815011,
    )
    INACTIVE_ACTIVITY_IDS = (4002,)
    # 活动实例与奖励模板映射。
    ACTIVITY_INSTANCES = {
        1001: (0, 1001, 1762376400000, 0),
        260830103: (1, 2027, 1792684800000, 1793894399000),
        260830020: (4, 5075, 1793257200000, 1794412799000),
        260628074: (3, 10180, 1793462400000, 1796054399000),
        # 活动扭蛋使用分支配置的统一开放窗口，并保留每个活动的奖池模板映射。
        260212013: (6, 7001, 1767196800000, 1924963199000),
        260212014: (6, 7002, 1767196800000, 1924963199000),
        260715017: (6, 7003, 1767196800000, 1924963199000),
        260514010: (6, 7004, 1767196800000, 1924963199000),
        260514011: (6, 7005, 1767196800000, 1924963199000),
        260625012: (6, 7006, 1767196800000, 1924963199000),
        260625013: (6, 7007, 1767196800000, 1924963199000),
        260625014: (6, 7008, 1767196800000, 1924963199000),
        260625015: (6, 7009, 1767196800000, 1924963199000),
        260625016: (6, 7010, 1767196800000, 1924963199000),
        260625017: (6, 7011, 1767196800000, 1924963199000),
        260715010: (6, 7012, 1767196800000, 1924963199000),
        260715011: (6, 7013, 1767196800000, 1924963199000),
        7014: (6, 7014, 1767196800000, 1924963199000),
        260715012: (6, 7016, 1767196800000, 1924963199000),
        260715013: (6, 7017, 1767196800000, 1924963199000),
        260212010: (6, 7018, 1767196800000, 1924963199000),
        260715014: (6, 7019, 1767196800000, 1924963199000),
        260715015: (6, 7020, 1767196800000, 1924963199000),
        260715016: (6, 7021, 1767196800000, 1924963199000),
        260715018: (6, 7022, 1767196800000, 1924963199000),
        260715019: (6, 7023, 1767196800000, 1924963199000),
        260514013: (6, 7024, 1767196800000, 1924963199000),
        260715020: (6, 7025, 1767196800000, 1924963199000),
        260715021: (6, 7026, 1767196800000, 1924963199000),
        260730010: (6, 7027, 1767196800000, 1924963199000),
        260815010: (6, 7028, 1767196800000, 1924963199000),
        260815011: (6, 7029, 1767196800000, 1924963199000),
    }
    MONTH_CARD_REWARD = resources.ResourceValue(resources.global_cost, "MoonCard_Rveryday_Currency")
    BATTLE_PASS_BUY_EXP = resources.ResourceValue(resources.global_cost, "BattlePass_BuyExp_Currency", 3)
    SANDBAG_MAX_HIT_PER_REQUEST = 100
    TURNTABLE_MAX_DRAW_TIMES = 10
    TURNTABLE_RECORD_PAGE_SIZE = 10

    # 小游戏与游戏币
    # 游戏币物品 ID。
    GAME_COIN_ITEM_ID = 117
    GAME_COIN_BUY = resources.ResourceValue(resources.global_ints, "GameCoinBuy")
    GAME_COIN_MAX = resources.ResourceValue(resources.global_int, "GameCoinMax")
    GAME_COIN_INITIAL = resources.ResourceValue(resources.global_int, "GameCoinIni")
    GAME_COIN_RECOVER_SECONDS = resources.ResourceValue(resources.global_int, "GameCoinTimeRecover")
    # 单人五子棋采用13×13棋盘，每局最多消耗3枚游戏币，按实际消耗量发游戏积分。
    GOMOKU_BOARD_SIZE = 13
    GOMOKU_MAX_GAME_COINS = 3
    GOMOKU_POINT_ITEM_ID = resources.ResourceValue(resources.global_int, "GameCredits_ItemId")
    GOMOKU_WIN_POINTS_PER_COIN = 1500
    GOMOKU_LOSE_POINTS_PER_COIN = 1200
    RESTAURANT_GAME_COIN_ITEM_ID = 1601

    # 社交、照片与外观
    CHAT_HISTORY_MAX = resources.ResourceValue(resources.global_int, "ChatMsgRecordLimit")
    PUBLIC_CHANNELS = (0, 1)
    # 推荐频道来自运营配置而非Chat静态分类；填写本服真实聊天室，默认无推荐。
    # 每项字段：channel_id、title、image_url、image_id。
    RECOMMENDED_CHAT_CHANNELS = ()
    DAILY_LIKE_LIMIT = resources.ResourceValue(resources.global_int, "HomeLikesNum")
    # 好友心愿单数量取 GlobalConfig.WishListsMaximumNumber。
    WISH_LIST_MAX = resources.ResourceValue(resources.global_int, "WishListsMaximumNumber")
    # 照片墙最多保存10张，不允许扩容；每张最多10MiB。
    PHOTO_UPLOAD_MAX_BASE = 10
    PHOTO_UPLOAD_GRID_INCREMENT = 0
    PHOTO_UPLOAD_MAX_BYTES = 10 * 1024 * 1024
    # 按真实来源IP共享上传计数，与登录限流相同：达到阈值即拒绝，拒绝请求也计数。
    # [拒绝阈值, 衰减周期秒数, 每周期减少次数]；0关闭此项限制。
    PHOTO_UPLOAD_RATE_LIMIT = [20, 600, 1]
    PHOTO_TODAY_UPLOAD_LIMIT = resources.ResourceValue(resources.global_int, "PhotoWall_Daily_Limit")
    MAX_DYE_SCHEME_NUM = resources.ResourceValue(resources.global_int, "Fashion_ColoringPlan_Count")
    # 允许更新的外观字段白名单。
    UPDATE_CHARACTER_APPEARANCE_FIELDS = [
        "badge",
        "umbrella_id",
        "insect_net_instance_id",
        "logging_axe_instance_id",
        "water_bottle_instance_id",
        "mining_hammer_instance_id",
        "collection_gloves_instance_id",
        "fishing_rod_instance_id",
        "vehicle_instance_id",
        "shovel_instance_id",
    ]
    CAMPFIRE_DURATIONS = resources.ResourceValue(resources.global_costs, "BonfireTime")

    # 邮件与掉落找回
    OPREATE_MAILS_INSTANCE_TAGS = (
        EBagItemTag.EBagItemTag_Weapon,
        EBagItemTag.EBagItemTag_Armor,
        EBagItemTag.EBagItemTag_Poster,
    )
    # 未拾取的地面掉落在切场景时回收，模板2，有效期30天。
    LOST_DROP_MAIL_MODEL = 2
    LOST_DROP_MAIL_DAYS = resources.ResourceValue(resources.table_int, "Mail", "mail", 2, "day")

    # 任务、成就与星云树
    # 视为已完成的任务状态。
    QUEST_TRACK_DONE = (
        QuestStatus.QuestStatus_Completed,
        QuestStatus.QuestStatus_Finish,
    )
    # 额外任务奖励与开放节点。
    QUEST_COMPLETION_EXTRA_ITEMS = {
        100088: ((100000044, 1),),
        101011: ((100000045, 1), (100000046, 1)),
    }
    # 已解锁手册标记的持久化命名空间。
    MANUAL_FLAGS_NS = "manual_flags"
    # 已解锁场景标记的持久化命名空间。
    SCENE_FLAGS_NS = "scene_flags"
    # 这些条件仍使用通用计数，但通过Quest tracker展示，不发永久成就通知。
    ACHIEVE_TRACKER_FUNCTIONS = (3, 5, 10, 12, 14, 18, 19, 25, 32)
    # 本区服没有展示的通用事件tracker。
    HIDDEN_EVENT_TRACKERS = (20010011, 20010017)
    # 按世界统计的成就条件类型到持久化计数键前缀的映射。
    ACHIEVE_TRACK_SCOPED_COUNTER_PREFIX = {
        3: "m3",
        11: "scenic",
        12: "file",
        13: "collect",
        14: "book",
        15: "tape",
        16: "portal",
        17: "data",
        91: "file",
        92: "data",
        93: "tape",
        94: "book",
        95: "crystal",
        96: "scenic",
        97: "photo",
        98: "collect",
        99: "m99",
        100: "portal",
        141: "portal",
        142: "scenic",
    }
    # 采集工具类型到成就条件类型。
    ACHIEVE_TRACK_GATHER_ACTION_TYPE = {
        4: 61,
        5: 62,
        6: 63,
        7: 64,
        8: 65,
        15: 66,
    }
    ACHIEVE_TRACK_LIFE_LEARN_TYPE = {1: 24, 2: 29, 3: 53, 4: 52, 5: 54}
    ACHIEVE_TRACK_GATHER_CAT_SCOPED = {4: 107, 7: 108, 6: 109, 5: 110, 8: 111}
    # 行为事件到成就计数操作的映射：(操作，条件类型，匹配字段，数量字段)。
    ACHIEVE_TRACK_EVENTS = {
        "kill": (
            ("add", 86, None, None),
            ("scoped", 106, None, None),
            ("add", 4, None, None),
            ("add", 6, None, None),
            ("add", 1, None, None),
        ),
        "gacha": (("add", 38, None, None),),
        "double_jump": (("add", 44, None, None),),
        "collect": (("add", 2, None, None),),
        "pickup": (("add", 72, None, None),),
        "pet_capture": (("add", 70, None, None),),
        "cook": (
            ("add", 22, None, None),
            ("add", 168, None, None),
            ("add", 20, "recipe", None),
            ("add", 21, "tool", None),
        ),
        "cook_fail": (("add", 23, None, None),),
        "fish": (
            ("add", 26, None, None),
            ("add", 28, "fish", None),
            ("add", 30, "day", None),
            ("add", 31, "classify", None),
        ),
        "fish_fail": (("add", 27, None, None),),
        "craft_handmade": (("add", 46, None, None), ("add", 55, None, None)),
        "craft_handmade_process": (("add", 49, None, None),),
        "craft_furniture": (
            ("add", 47, None, None),
            ("add", 56, None, None),
        ),
        "craft_sewing": (
            ("add", 48, None, None),
            ("add", 57, None, None),
        ),
        "craft_sewing_process": (("add", 51, None, None),),
        "treasure_box": (("add", 119, None, None), ("scoped", 3, None, None)),
        "dungeon_finish": (
            ("add", 6, None, None),
            ("add", 7, None, None),
            ("add", 32, None, None),
        ),
        "supply_box": (("add", 119, None, None), ("scoped", 3, None, None)),
        "encounter_done": (
            ("scoped", 103, None, None),
            ("add", 5, "scene", None),
            ("add", 4, None, None),
            ("add", 45, None, None),
            ("add", 115, None, None),
        ),
        # 地标18/19按关联点位同步；101/102按地图累计，105仅统计异变空间。
        "race_done": (),
        "riddle_done": (("add", 118, None, None),),
        "scene_enter": (("add", 39, None, None),),
        "channel_switch": (("add", 156, None, None),),
        "character_break": (("add", 90, None, None), ("add", 134, None, None)),
        "ability_level_up": (("add", 138, None, None),),
        "eat_food": (("add", 75, None, None),),
        "stamina_drink": (("add", 80, None, None),),
        "energy_drink": (("add", 81, None, None),),
        "vitality_restore": (("add", 146, None, None),),
        "energy_restore": (("add", 147, None, None),),
        "use_interact_item": (("add", 165, None, None),),
        "quest_complete": (("add", 136, None, None),),
        "social_action": (
            ("add", 165, None, None),
            ("add", 126, None, None),
            ("add", 130, None, None),
        ),
        "send_emoji": (("add", 74, None, None),),
        "wear_weapon": (("add", 145, None, None),),
        "wear_armor": (("add", 122, None, None),),
        "wear_poster": (("add", 155, None, None),),
        "skill_up": (
            ("add", 121, None, None),
            ("add", 157, None, None),
            ("add", 158, None, None),
        ),
        "sandbag_hit": (("add", 183, None, None),),
        "sandbag_day": (("add", 184, None, None),),
        "armor_enhance": (("add", 123, None, None), ("add", 149, None, None)),
        "weapon_enhance": (("add", 123, None, None), ("add", 151, None, None)),
        "disassemble": (
            ("add", 124, None, None),
            ("add", 148, None, "armor_n"),
            ("add", 150, None, "weapon_n"),
        ),
        "star_up": (("add", 120, None, None),),
        "badge_reward": (("add", 125, None, None),),
        "wear_outfit": (("add", 127, None, None),),
        "team_switch": (("add", 128, None, None),),
        "team_size": (("state", 135, "team_size", None),),
        "place_furniture": (("add", 129, None, None),),
        "character_dead": (("add", 131, None, None),),
        "change_umbrella": (("add", 144, None, None),),
        "appearance_change": (("add", 143, None, None),),
        "poster_starup": (("add", 160, None, None),),
        "poster_illustration_reward": (("add", 161, None, None),),
        "shop_collect_buy": (("add", 153, None, None),),
        "like_garden": (("add", 176, None, None),),
        "new_friend": (("add", 177, None, None),),
        "recall_player": (("add", 185, None, None),),
        "craft_furniture_process": (("add", 50, None, None),),
        "explore_reward": (("add", 83, None, None), ("add", 154, None, None)),
        "part_time_complete": (("add", 84, None, None),),
        "wish_quest_complete": (("add", 179, None, None),),
        "outfit_dye": (("add", 164, None, None),),
        "dungeon_rating": (("add", 58, None, None),),
        "area_unlock": (
            ("add", 139, None, None),
            ("scoped", 99, None, None),
            ("add", 43, "area_param", None),
        ),
        "area_level_up": (("add", 140, None, None),),
        # 中央归因(utils/item_mgr): 玩家等级状态 / 金币消耗 / 物品获得
        "player_level": (("state", 36, "level", None),),
        "character_level": (("state", 35, "level", None),),
        "spend_coin": (("add", 85, None, None),),
        "gain_item": (("add", 2, None, None), ("add", 44, None, None)),
    }
    # 星云树节点奖励：(世界page, box_id) -> ((物品ID, 数量), ...)。
    BADGE_NODE_REWARDS = {
        1: {
            1: ((1002001, 1), (100000013, 1)),
            2: ((100000016, 1),),
            4: ((1003001, 1), (100000015, 1)),
            5: ((100000018, 1),),
            8: ((5041901, 1),),
            9: ((5041902, 1),),
            10: ((5041903, 1),),
            11: ((120010001, 1),),
            12: ((120010002, 1),),
            14: ((120010003, 1),),
            15: ((120010004, 1),),
            18: ((120010005, 1),),
            19: ((120010006, 1),),
            21: ((100002112, 1),),
            22: ((190, 20),),
            24: ((100002113, 1),),
            25: ((101, 800),),
            26: ((104, 1),),
            28: ((100002114, 1),),
            29: ((100002101, 1),),
            30: ((104, 1),),
            31: ((101000000, 1),),
            32: ((101000005, 1),),
            33: ((100000023, 1),),
            34: ((100001001, 1),),
            35: ((100001002, 1),),
            38: ((110010701, 1),),
            39: ((110010702, 1),),
            40: ((110010703, 1),),
        },
        2: {
            1: ((1004001, 1),),
            4: ((1001001, 1), (100000014, 1)),
            5: ((100000017, 1),),
            8: ((5042101, 1),),
            9: ((5042102, 1),),
            10: ((5042103, 1),),
            11: ((120020001, 1),),
            12: ((120020002, 1),),
            14: ((120020003, 1),),
            15: ((120020004, 1),),
            18: ((120020005, 1),),
            19: ((120020006, 1),),
            21: ((100002212, 1),),
            22: ((1000, 6), (1030, 6)),
            24: ((100002213, 1),),
            25: ((1010, 6), (1020, 6)),
            26: ((104, 1),),
            28: ((100002214, 1),),
            29: ((100002201, 1),),
            30: ((104, 1),),
            31: ((101000004, 1),),
            32: ((100001502, 1),),
            34: ((100001003, 1),),
            35: ((100001004, 1),),
            38: ((110020701, 1),),
            39: ((110020702, 1),),
            40: ((110020703, 1),),
        },
        3: {
            1: ((120030001, 1),),
            2: ((120030002, 1),),
            4: ((120030003, 1),),
            5: ((120030004, 1),),
            8: ((5041904, 1),),
            9: ((5041905, 1),),
            10: ((5041906, 1),),
            11: ((120030005, 1),),
            12: ((120030006, 1),),
            14: ((120030007, 1),),
            15: ((120030008, 1),),
            18: ((120030009, 1),),
            19: ((120030010, 1),),
            21: ((100002312, 1),),
            22: ((100002313, 1),),
            24: ((100002314, 1),),
            25: ((1011, 4), (1031, 4)),
            26: ((104, 1),),
            28: ((1021, 4), (1001, 4)),
            29: ((100002301, 1),),
            30: ((102, 100),),
            31: ((100001005, 1),),
            32: ((100001006, 1),),
            33: ((100001503, 1),),
            34: ((120030011, 1),),
            35: ((120030012, 1),),
            38: ((110031301, 1),),
            39: ((110031302, 1),),
            40: ((110031303, 1),),
        },
        4: {
            1: ((120040001, 1),),
            2: ((120040002, 1),),
            4: ((120040003, 1),),
            5: ((120040004, 1),),
            8: ((5042104, 1),),
            9: ((5042105, 1),),
            10: ((5042106, 1),),
            11: ((120040005, 1),),
            12: ((120040006, 1),),
            14: ((120040007, 1),),
            15: ((120040008, 1),),
            18: ((120040009, 1),),
            19: ((120040010, 1),),
            21: ((100002412, 1),),
            22: ((100002413, 1),),
            24: ((100002414, 1),),
            25: ((1022, 4), (1032, 4)),
            26: ((104, 1),),
            28: ((1002, 4), (1012, 4)),
            29: ((100002401, 1),),
            30: ((102, 100),),
            31: ((100001007, 1),),
            32: ((100001008, 1),),
            34: ((120040011, 1),),
            35: ((120040012, 1),),
            38: ((110041301, 1),),
            39: ((110041302, 1),),
            40: ((110041303, 1),),
        },
        5: {
            1: ((120050001, 1),),
            2: ((120050002, 1),),
            4: ((120050003, 1),),
            5: ((120050004, 1),),
            8: ((5043205, 1),),
            9: ((5043215, 1),),
            10: ((5043327, 1),),
            11: ((120050005, 1),),
            12: ((120050006, 1),),
            13: ((120050007, 1),),
            14: ((120050008, 1),),
            15: ((120050009, 1),),
            16: ((120050010, 1),),
            18: ((120050011, 1),),
            19: ((120050012, 1),),
            20: ((120050013, 1),),
            21: ((100002512, 1),),
            22: ((100002513, 1),),
            24: ((100002514, 1),),
            25: ((100002501, 1),),
            28: ((104, 1),),
            29: ((102, 100),),
            30: ((110, 1),),
            31: ((100001013, 1),),
            32: ((100001014, 1),),
            34: ((120050014, 1),),
            35: ((120050015, 1),),
            38: ((110051601, 1),),
            39: ((110051602, 1),),
            36: ((110051603, 1),),
        },
        1001: {
            1: ((120510001, 1),),
            2: ((120510002, 1),),
            3: ((5043102, 1),),
            4: ((120510003, 1),),
            5: ((120510004, 1),),
            6: ((5043103, 1),),
            8: ((5043104, 1),),
            11: ((120510005, 1),),
            12: ((120510006, 1),),
            14: ((120510007, 1),),
            15: ((120510008, 1),),
            18: ((120510009, 1),),
            19: ((120510010, 1),),
            21: ((100010112, 1),),
            22: ((100010113, 1),),
            23: ((102, 100),),
            24: ((100010114, 1),),
            25: ((100010101, 1),),
            28: ((104, 1),),
            31: ((100001009, 1),),
            32: ((100001010, 1),),
        },
        1002: {
            1: ((120520001, 1),),
            2: ((120520002, 1),),
            4: ((120520003, 1),),
            5: ((120520004, 1),),
            8: ((5043423, 1),),
            9: ((5043424, 1),),
            10: ((5043430, 1),),
            11: ((120520005, 1),),
            12: ((120520006, 1),),
            14: ((120520007, 1),),
            15: ((120520008, 1),),
            16: ((120520009, 1),),
            18: ((120520010, 1),),
            21: ((100010212, 1),),
            22: ((100010213, 1),),
            24: ((100010214, 1),),
            25: ((100010201, 1),),
            28: ((102, 100),),
            29: ((104, 1),),
            31: ((100001011, 1),),
            34: ((100001012, 1),),
            35: ((110521101, 1),),
        },
        1003: {
            1: ((5043911, 1),),
            2: ((5043912, 1),),
            4: ((5043913, 1),),
            11: ((120530001, 1),),
            12: ((120530002, 1),),
            14: ((120530003, 1),),
            15: ((120530004, 1),),
            21: ((102, 100),),
            22: ((104, 1),),
            31: ((110530501, 1),),
        },
    }
