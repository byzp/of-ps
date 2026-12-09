"""完整数据库定义；仅创建新库，不含迁移、版本或运行时访问逻辑。"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password TEXT NOT NULL,
    user_token TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS players (
    player_id INTEGER PRIMARY KEY,
    player_name TEXT,
    level INTEGER DEFAULT 10,
    exp INTEGER DEFAULT 200,
    sex INTEGER DEFAULT 0,
    world_level INTEGER DEFAULT 0,
    head INTEGER DEFAULT 41101,
    team_leader_badge INTEGER DEFAULT 5000,
    is_online INTEGER DEFAULT 0,
    sign TEXT DEFAULT '',
    guild_name TEXT DEFAULT '',
    character_id INTEGER DEFAULT 101001,
    register_time INTEGER,
    create_time INTEGER,
    region_name TEXT DEFAULT 'cn_prod_main',
    client_log_server_token TEXT DEFAULT '',
    server_time_zone INTEGER DEFAULT 28800,
    phone_background INTEGER DEFAULT 8000,
    phone_case INTEGER NOT NULL DEFAULT 0,
    rename_count INTEGER NOT NULL DEFAULT 0,
    last_ach_login_day TEXT,
    drop_sequence INTEGER NOT NULL DEFAULT 0,
    dynamic_chest_sequence INTEGER NOT NULL DEFAULT 0,
    supply_box_next INTEGER,
    game_coin_recover_ts INTEGER,
    hot_channel_skip INTEGER NOT NULL DEFAULT 0,
    selected_colorant INTEGER NOT NULL DEFAULT 0,
    dye_guarantee INTEGER NOT NULL DEFAULT 0,
    birthday TEXT DEFAULT '1992-02-25',
    is_hide_birthday INTEGER DEFAULT 0,
    hide_value INTEGER DEFAULT 0,
    account_type INTEGER DEFAULT 9999,
    unlock_functions BLOB,
    team BLOB,
    avatar_frame INTEGER DEFAULT 0,
    pendant INTEGER DEFAULT 0,
    pet_instance_id INTEGER DEFAULT 0,
    last_login_time INTEGER DEFAULT 1700000000000
);

CREATE TABLE IF NOT EXISTS characters (
    player_id INTEGER NOT NULL,
    character_id INTEGER NOT NULL,
    character_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, character_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS items (
    player_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    item_detail_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, item_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS stamina_recovery (
    player_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL CHECK(item_id IN (10,11)),
    recover_time_ms INTEGER NOT NULL,
    PRIMARY KEY (player_id, item_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS items_s (
    player_id INTEGER NOT NULL,
    instance_id INTEGER NOT NULL,
    item_detail_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, instance_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS quests (
    player_id INTEGER NOT NULL,
    quest_id INTEGER NOT NULL,
    quest_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, quest_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS chapters (
    player_id INTEGER NOT NULL,
    chapter_id INTEGER NOT NULL,
    chapter_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, chapter_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS treasure_box (
    player_id INTEGER NOT NULL,
    box_id TEXT NOT NULL,
    box_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, box_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS month_card (
    player_id INTEGER PRIMARY KEY,
    over_due_time INTEGER DEFAULT 0,
    reward_days INTEGER DEFAULT 0,
    last_claim_day TEXT,
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS garden_info (
    player_id INTEGER PRIMARY KEY,
    like_num INTEGER DEFAULT 0,
    access_num INTEGER DEFAULT 0,
    furniture_num INTEGER DEFAULT 0,
    furniture_limit_num INTEGER DEFAULT 50000,
    is_open INTEGER DEFAULT 1,
    password TEXT NOT NULL DEFAULT '',
    password_expire_time INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS life_info (
    player_id INTEGER NOT NULL,
    life_type INTEGER NOT NULL CHECK (life_type BETWEEN 1 AND 6),
    life_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, life_type),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS mail (
    player_id INTEGER NOT NULL,
    mail_id INTEGER NOT NULL,
    mail_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, mail_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS friend (
    player_id INTEGER NOT NULL,
    friend_id INTEGER NOT NULL,
    friend_status INTEGER DEFAULT 0,
    alias TEXT DEFAULT '',
    friend_tag INTEGER DEFAULT 0,
    friend_intimacy INTEGER DEFAULT 0,
    friend_background INTEGER DEFAULT 0,
    PRIMARY KEY (player_id, friend_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE,
    FOREIGN KEY(friend_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS achieve (
    player_id INTEGER NOT NULL,
    achieve_id INTEGER NOT NULL,
    achieve_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, achieve_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS instance (
    player_id INTEGER NOT NULL,
    instance_id INTEGER NOT NULL,
    PRIMARY KEY (player_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bless_tree (
    player_id INTEGER NOT NULL,
    def_id INTEGER NOT NULL,
    tree_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, def_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS ability_tree (
    player_id INTEGER NOT NULL,
    scene_id INTEGER NOT NULL,
    tree_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, scene_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS collections (
    player_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    collection_type INTEGER NOT NULL,
    item_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, item_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS gacha_record (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL,
    gacha_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    gacha_time INTEGER NOT NULL,
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS gacha_guarantee (
    player_id INTEGER NOT NULL,
    gacha_id INTEGER NOT NULL,
    guarantee INTEGER DEFAULT 0,
    four_count INTEGER NOT NULL DEFAULT 0,
    up_guaranteed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (player_id, gacha_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS furnitures (
    scene_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    player_id INTEGER NOT NULL,
    furniture_id INTEGER NOT NULL,
    furniture_detail_blob BLOB NOT NULL,
    PRIMARY KEY (scene_id, channel_id, player_id, furniture_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_furnitures_player ON furnitures(player_id);

CREATE TABLE IF NOT EXISTS areas (
    player_id INTEGER NOT NULL,
    scene_id INTEGER NOT NULL,
    area_id INTEGER NOT NULL,
    area_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, scene_id, area_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS challenges (
    player_id INTEGER NOT NULL,
    scene_id INTEGER NOT NULL,
    challenge_id INTEGER NOT NULL,
    challenge_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, scene_id, challenge_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS dungeons (
    player_id INTEGER NOT NULL,
    dungeon_id INTEGER NOT NULL,
    dungeon_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, dungeon_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS abyss_best_times (
    player_id INTEGER NOT NULL,
    dungeon_id INTEGER NOT NULL,
    bonus_type INTEGER NOT NULL CHECK(bonus_type BETWEEN 0 AND 3),
    best_time_ms INTEGER NOT NULL CHECK(best_time_ms > 0),
    PRIMARY KEY (player_id, dungeon_id, bonus_type),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_abyss_best_times_board
    ON abyss_best_times(bonus_type, dungeon_id, player_id);

CREATE TABLE IF NOT EXISTS boss_rush_info (
    player_id INTEGER NOT NULL,
    season_id INTEGER NOT NULL,
    info_blob BLOB NOT NULL DEFAULT X'',
    battle_start_time INTEGER NOT NULL DEFAULT 0,
    battle_blob BLOB,
    PRIMARY KEY (player_id, season_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS claimed_rewards (
    player_id INTEGER NOT NULL,
    system TEXT NOT NULL,
    key TEXT NOT NULL,
    claim_time INTEGER DEFAULT 0,
    PRIMARY KEY (player_id, system, key),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS photo_shares (
    share_code TEXT PRIMARY KEY NOT NULL,
    player_id INTEGER NOT NULL,
    title TEXT DEFAULT '',
    camera_param BLOB NOT NULL,
    player_name TEXT NOT NULL DEFAULT '',
    head INTEGER NOT NULL DEFAULT 0,
    tag1 TEXT NOT NULL DEFAULT '',
    tag2 TEXT NOT NULL DEFAULT '',
    tag3 TEXT NOT NULL DEFAULT '',
    is_activity INTEGER NOT NULL DEFAULT 0,
    activity_id INTEGER NOT NULL DEFAULT 0,
    dye_download_total INTEGER NOT NULL DEFAULT 0,
    character_id INTEGER NOT NULL DEFAULT 0,
    weapon_id INTEGER NOT NULL DEFAULT 0,
    create_time INTEGER DEFAULT 0,
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS photo_appearances (
    share_code TEXT PRIMARY KEY NOT NULL,
    appearance_blob BLOB NOT NULL,
    FOREIGN KEY(share_code) REFERENCES photo_shares(share_code) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS photo_dye_downloads (
    share_code TEXT NOT NULL,
    player_id INTEGER NOT NULL,
    outfit_id INTEGER NOT NULL,
    PRIMARY KEY(share_code, player_id, outfit_id),
    FOREIGN KEY(share_code) REFERENCES photo_shares(share_code) ON DELETE CASCADE,
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS redeem_codes (
    code TEXT PRIMARY KEY NOT NULL,
    code_type TEXT DEFAULT 'redeem',
    rewards TEXT DEFAULT '',
    max_uses INTEGER DEFAULT 0,
    used INTEGER DEFAULT 0,
    expire_time INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS redeem_code_uses (
    code TEXT NOT NULL,
    player_id INTEGER NOT NULL,
    use_time INTEGER DEFAULT 0,
    PRIMARY KEY (code, player_id),
    FOREIGN KEY(code) REFERENCES redeem_codes(code) ON DELETE CASCADE,
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS turntable_record (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id INTEGER NOT NULL,
    activity_id INTEGER NOT NULL,
    "index" INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    item_num INTEGER NOT NULL,
    draw_time INTEGER NOT NULL,
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_gacha_record_player_pool
    ON gacha_record(player_id, gacha_id, gacha_time DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_gacha_record_player
    ON gacha_record(player_id, id);
CREATE INDEX IF NOT EXISTS idx_turntable_record_player_activity
    ON turntable_record(player_id, activity_id, draw_time DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_photo_shares_player_time
    ON photo_shares(player_id, create_time DESC);
CREATE INDEX IF NOT EXISTS idx_photo_shares_time
    ON photo_shares(create_time DESC);

INSERT OR IGNORE INTO users (id, username, password, user_token) VALUES (1000000, "", "", "");

CREATE TABLE IF NOT EXISTS player_abilities (
    player_id INTEGER NOT NULL,
    ability_id INTEGER NOT NULL,
    level INTEGER NOT NULL,
    PRIMARY KEY (player_id, ability_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS archaeology_progress (
    player_id INTEGER NOT NULL,
    reward_pool_id INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, reward_pool_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS battle_pass_progress (
    player_id INTEGER NOT NULL,
    battle_pass_id INTEGER NOT NULL,
    total_exp INTEGER NOT NULL,
    PRIMARY KEY (player_id, battle_pass_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS riddle_progress (
    player_id INTEGER NOT NULL,
    riddle_id INTEGER NOT NULL,
    completed INTEGER NOT NULL,
    PRIMARY KEY (player_id, riddle_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS player_world_levels (
    player_id INTEGER NOT NULL,
    world_level INTEGER NOT NULL CHECK(world_level > 0),
    PRIMARY KEY (player_id, world_level),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS player_tutorials (
    player_id INTEGER NOT NULL,
    tutorial_id INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, tutorial_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS achievement_completions (
    player_id INTEGER NOT NULL,
    achieve_id INTEGER NOT NULL,
    finish_time INTEGER NOT NULL,
    PRIMARY KEY (player_id, achieve_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS explored_flags (
    player_id INTEGER NOT NULL,
    flag_id INTEGER NOT NULL,
    PRIMARY KEY (player_id, flag_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS flag_battles (
    player_id INTEGER NOT NULL,
    battle_id INTEGER NOT NULL,
    PRIMARY KEY (player_id, battle_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS achievement_scope_counts (
    player_id INTEGER NOT NULL,
    metric TEXT NOT NULL,
    scope_id INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, metric, scope_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS scene_exploration (
    player_id INTEGER NOT NULL,
    scene_id INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, scene_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS player_actions (
    player_id INTEGER NOT NULL,
    action_id INTEGER NOT NULL,
    expire_time INTEGER NOT NULL,
    PRIMARY KEY (player_id, action_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS player_collectibles (
    player_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('moon','emotion_moon','voice_region')),
    collectible_id INTEGER NOT NULL,
    PRIMARY KEY (player_id, kind, collectible_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS emotion_moon_daily (
    player_id INTEGER NOT NULL,
    day INTEGER NOT NULL,
    moon_id INTEGER NOT NULL,
    PRIMARY KEY(player_id, day, moon_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS player_flags (
    player_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('scene_flags','manual_flags')),
    flag_id INTEGER NOT NULL,
    PRIMARY KEY (player_id, kind, flag_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS archive_entries (
    player_id INTEGER NOT NULL,
    archive_key TEXT NOT NULL,
    archive_value TEXT NOT NULL,
    PRIMARY KEY (player_id, archive_key),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS activity_counter_baselines (
    player_id INTEGER NOT NULL,
    condition_id INTEGER NOT NULL,
    period TEXT NOT NULL,
    baseline INTEGER NOT NULL,
    PRIMARY KEY (player_id, condition_id, period),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS life_quest_baselines (
    player_id INTEGER NOT NULL,
    day INTEGER NOT NULL,
    condition_id INTEGER NOT NULL,
    baseline INTEGER NOT NULL,
    PRIMARY KEY (player_id, day, condition_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS battle_pass_weekly (
    player_id INTEGER NOT NULL,
    week TEXT NOT NULL,
    exp INTEGER NOT NULL,
    PRIMARY KEY (player_id, week),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS purchase_counts (
    player_id INTEGER NOT NULL,
    resource TEXT NOT NULL CHECK(resource IN ('energy','vitality')),
    day INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, resource, day),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS daily_exchange_counts (
    player_id INTEGER NOT NULL,
    day INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, day),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS gather_counts (
    player_id INTEGER NOT NULL,
    collection_type INTEGER NOT NULL,
    day INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, collection_type, day),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS shop_purchase_counts (
    player_id INTEGER NOT NULL,
    pool_id INTEGER NOT NULL,
    period TEXT NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, pool_id, period),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS intimacy_daily (
    player_id INTEGER NOT NULL,
    friend_id INTEGER NOT NULL,
    day INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, friend_id, day),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS life_craft_counts (
    player_id INTEGER NOT NULL,
    life_type INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, life_type, item_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS life_skills (
    player_id INTEGER NOT NULL,
    life_type INTEGER NOT NULL,
    skill_id INTEGER NOT NULL,
    level INTEGER NOT NULL,
    start_time INTEGER NOT NULL,
    PRIMARY KEY (player_id, life_type, skill_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS activity_sign_ins (
    player_id INTEGER NOT NULL,
    activity_id INTEGER NOT NULL,
    last_day TEXT NOT NULL,
    days INTEGER NOT NULL,
    init_time INTEGER NOT NULL,
    PRIMARY KEY (player_id, activity_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS activity_wishes (
    player_id INTEGER NOT NULL,
    activity_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (player_id, activity_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS activity_koi_codes (
    player_id INTEGER NOT NULL,
    activity_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    code TEXT NOT NULL,
    PRIMARY KEY (player_id, activity_id, position),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS gacha_selections (
    player_id INTEGER NOT NULL,
    gacha_id INTEGER NOT NULL,
    chosen_pool INTEGER,
    item_id INTEGER NOT NULL DEFAULT 0,
    optional_pool INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (player_id, gacha_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS dungeon_preferences (
    player_id INTEGER NOT NULL,
    dungeon_id INTEGER NOT NULL,
    multiple INTEGER NOT NULL,
    PRIMARY KEY (player_id, dungeon_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS dynamic_chests (
    player_id INTEGER NOT NULL,
    chest_index INTEGER NOT NULL,
    box_id INTEGER NOT NULL,
    PRIMARY KEY (player_id, chest_index),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS dungeon_chests (
    player_id INTEGER NOT NULL,
    dungeon_id INTEGER NOT NULL,
    chest_index INTEGER NOT NULL,
    multiple INTEGER NOT NULL DEFAULT 1,
    paid INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (player_id, dungeon_id, chest_index),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS daily_task_groups (
    player_id INTEGER NOT NULL,
    day INTEGER NOT NULL,
    PRIMARY KEY (player_id, day),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS player_drop_counts (
    player_id INTEGER PRIMARY KEY NOT NULL,
    day INTEGER NOT NULL,
    kill_count INTEGER NOT NULL DEFAULT 0,
    treasure_count INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS map_event_quests (
    player_id INTEGER NOT NULL,
    scene_id INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    quest_id INTEGER NOT NULL,
    day INTEGER NOT NULL,
    PRIMARY KEY (player_id, scene_id, slot),
    UNIQUE (player_id, quest_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS part_time_quests (
    player_id INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    quest_id INTEGER NOT NULL,
    week INTEGER NOT NULL,
    PRIMARY KEY (player_id, slot),
    UNIQUE (player_id, quest_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS part_time_bonus_counts (
    player_id INTEGER NOT NULL,
    week INTEGER NOT NULL,
    multiplier INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, week, multiplier),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS daily_task_entries (
    player_id INTEGER NOT NULL,
    day INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    quest_id INTEGER NOT NULL,
    PRIMARY KEY (player_id, day, slot),
    FOREIGN KEY(player_id,day) REFERENCES daily_task_groups(player_id,day) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS garden_like_daily (
    player_id INTEGER NOT NULL,
    target_player_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    used INTEGER NOT NULL,
    PRIMARY KEY (player_id, target_player_id, day),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE,
    FOREIGN KEY (target_player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS garden_like_records (
    player_id INTEGER NOT NULL,
    liker_id INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, liker_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS garden_placements (
    player_id INTEGER NOT NULL,
    furniture_id INTEGER NOT NULL,
    seat_id INTEGER NOT NULL,
    character_id INTEGER NOT NULL,
    PRIMARY KEY (player_id, furniture_id, seat_id),
    UNIQUE(player_id,character_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS garden_schemes (
    player_id INTEGER NOT NULL,
    scheme_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (player_id, scheme_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS garden_scheme_furniture (
    player_id INTEGER NOT NULL,
    scheme_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    furniture_id INTEGER NOT NULL,
    furniture_blob BLOB NOT NULL,
    PRIMARY KEY (player_id, scheme_id, position),
    FOREIGN KEY(player_id,scheme_id) REFERENCES garden_schemes(player_id,scheme_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS explores (
    player_id INTEGER NOT NULL,
    explore_id INTEGER NOT NULL,
    times INTEGER NOT NULL DEFAULT 0,
    start_time INTEGER NOT NULL DEFAULT 0,
    is_quick_finish INTEGER NOT NULL DEFAULT 0,
    collect_reward INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (player_id, explore_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS explore_collections (
    player_id INTEGER NOT NULL,
    explore_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    PRIMARY KEY (player_id, explore_id, item_id),
    FOREIGN KEY (player_id, explore_id) REFERENCES explores(player_id, explore_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS activity_explores (
    player_id INTEGER NOT NULL,
    activity_id INTEGER NOT NULL,
    times INTEGER NOT NULL DEFAULT 0,
    start_time INTEGER NOT NULL DEFAULT 0,
    is_quick_finish INTEGER NOT NULL DEFAULT 0,
    collectable INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (player_id, activity_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS interval_runs (
    player_id INTEGER NOT NULL,
    interval_id INTEGER NOT NULL,
    finish_time INTEGER NOT NULL,
    create_time INTEGER NOT NULL,
    PRIMARY KEY (player_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS interval_members (
    player_id INTEGER NOT NULL,
    member_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    nick_name TEXT NOT NULL,
    head INTEGER NOT NULL,
    join_time INTEGER NOT NULL,
    is_reward INTEGER NOT NULL,
    PRIMARY KEY (player_id, member_id),
    FOREIGN KEY(player_id) REFERENCES interval_runs(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS encounters (
    player_id INTEGER NOT NULL,
    encounter_id INTEGER NOT NULL,
    state INTEGER NOT NULL,
    box_id INTEGER NOT NULL,
    PRIMARY KEY (player_id, encounter_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS restaurant_progress (
    player_id INTEGER NOT NULL,
    activity_id INTEGER NOT NULL,
    dungeon_id INTEGER NOT NULL,
    special_weight INTEGER NOT NULL,
    PRIMARY KEY (player_id, activity_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS restaurant_completed (
    player_id INTEGER NOT NULL,
    activity_id INTEGER NOT NULL,
    dungeon_id INTEGER NOT NULL,
    PRIMARY KEY (player_id, activity_id, dungeon_id),
    FOREIGN KEY(player_id,activity_id) REFERENCES restaurant_progress(player_id,activity_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS restaurant_rewards (
    player_id INTEGER NOT NULL,
    activity_id INTEGER NOT NULL,
    quest_id INTEGER NOT NULL,
    PRIMARY KEY (player_id, activity_id, quest_id),
    FOREIGN KEY(player_id,activity_id) REFERENCES restaurant_progress(player_id,activity_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS restaurant_grids (
    player_id INTEGER NOT NULL,
    activity_id INTEGER NOT NULL,
    grid_id INTEGER NOT NULL,
    food_id INTEGER NOT NULL,
    PRIMARY KEY (player_id, activity_id, grid_id),
    FOREIGN KEY(player_id,activity_id) REFERENCES restaurant_progress(player_id,activity_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS restaurant_customers (
    player_id INTEGER NOT NULL,
    activity_id INTEGER NOT NULL,
    customer_index INTEGER NOT NULL,
    food_id INTEGER NOT NULL,
    remain INTEGER NOT NULL,
    status INTEGER NOT NULL,
    PRIMARY KEY (player_id, activity_id, customer_index),
    FOREIGN KEY(player_id,activity_id) REFERENCES restaurant_progress(player_id,activity_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS restaurant_runtime (
    player_id INTEGER NOT NULL,
    activity_id INTEGER NOT NULL,
    customer_version INTEGER NOT NULL,
    refresh_day INTEGER NOT NULL,
    refresh_clears INTEGER NOT NULL,
    refresh_rewards INTEGER NOT NULL,
    login_reward_day INTEGER NOT NULL,
    PRIMARY KEY (player_id, activity_id),
    FOREIGN KEY(player_id,activity_id) REFERENCES restaurant_progress(player_id,activity_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS invite_bindings (
    player_id INTEGER NOT NULL,
    code TEXT NOT NULL UNIQUE,
    PRIMARY KEY (player_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS scene_campfires (
    scene_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    fire_id INTEGER NOT NULL,
    data_blob BLOB NOT NULL,
    PRIMARY KEY (scene_id, channel_id, fire_id)
);

CREATE TABLE IF NOT EXISTS scene_moon_spots (
    scene_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    instance_id INTEGER NOT NULL,
    data_blob BLOB NOT NULL,
    PRIMARY KEY (scene_id, channel_id, instance_id)
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_type INTEGER NOT NULL,
    pair_low INTEGER NOT NULL DEFAULT 0,
    pair_high INTEGER NOT NULL DEFAULT 0,
    scene_id INTEGER NOT NULL DEFAULT 0,
    channel_id INTEGER NOT NULL DEFAULT 0,
    player_id INTEGER NOT NULL,
    head INTEGER NOT NULL,
    badge INTEGER NOT NULL,
    name TEXT NOT NULL,
    text TEXT NOT NULL,
    expression INTEGER NOT NULL,
    send_time INTEGER NOT NULL,
    avatar_frame INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_chat_stream ON chat_messages(chat_type,pair_low,pair_high,scene_id,channel_id,id);

CREATE TABLE IF NOT EXISTS sandbag_progress (
    player_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    next_seq INTEGER NOT NULL,
    PRIMARY KEY (player_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sandbag_drops (
    player_id INTEGER NOT NULL,
    period TEXT NOT NULL,
    pool_index INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, period, pool_index),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sandbag_chests (
    player_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    pool_id INTEGER NOT NULL,
    create_time INTEGER NOT NULL,
    used INTEGER NOT NULL,
    PRIMARY KEY (player_id, seq),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sandbag_server_claims (
    player_id INTEGER NOT NULL,
    reward_id INTEGER NOT NULL,
    PRIMARY KEY (player_id, reward_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS photo_settings (
    player_id INTEGER NOT NULL,
    extra_upload_grid INTEGER NOT NULL,
    PRIMARY KEY (player_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS express_addresses (
    player_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    address TEXT NOT NULL,
    order_no TEXT NOT NULL,
    PRIMARY KEY (player_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS express_items (
    player_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    num INTEGER NOT NULL,
    PRIMARY KEY (player_id, position),
    FOREIGN KEY(player_id) REFERENCES express_addresses(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS wish_lists (
    player_id INTEGER NOT NULL,
    shop_id INTEGER NOT NULL,
    grid_id INTEGER NOT NULL,
    pool_id INTEGER NOT NULL,
    create_time INTEGER NOT NULL,
    PRIMARY KEY (player_id, shop_id, grid_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS wish_weekly_counts (
    player_id INTEGER NOT NULL,
    week TEXT NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (player_id, week),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS secondary_passwords (
    player_id INTEGER NOT NULL,
    password TEXT NOT NULL,
    is_open INTEGER NOT NULL,
    PRIMARY KEY (player_id),
    FOREIGN KEY (player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS photo_likes (
    share_code TEXT NOT NULL,
    player_id INTEGER NOT NULL,
    PRIMARY KEY (share_code, player_id),
    FOREIGN KEY(share_code) REFERENCES photo_shares(share_code) ON DELETE CASCADE,
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS photo_favorites (
    share_code TEXT NOT NULL,
    player_id INTEGER NOT NULL,
    PRIMARY KEY (share_code, player_id),
    FOREIGN KEY(share_code) REFERENCES photo_shares(share_code) ON DELETE CASCADE,
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS mp_teams (
    team_id INTEGER NOT NULL,
    team_name TEXT NOT NULL,
    leader INTEGER NOT NULL,
    mode_id INTEGER NOT NULL,
    sub_mode_id INTEGER NOT NULL,
    game_mode INTEGER NOT NULL,
    gameplay_id INTEGER NOT NULL,
    max_members INTEGER NOT NULL,
    PRIMARY KEY (team_id)
);

CREATE TABLE IF NOT EXISTS mp_team_members (
    team_id INTEGER NOT NULL,
    player_id INTEGER NOT NULL UNIQUE,
    position INTEGER NOT NULL,
    character_id INTEGER NOT NULL,
    is_ready INTEGER NOT NULL,
    PRIMARY KEY (team_id, player_id),
    FOREIGN KEY(team_id) REFERENCES mp_teams(team_id) ON DELETE CASCADE,
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS mp_beacons (
    team_id INTEGER NOT NULL,
    status INTEGER NOT NULL,
    position_blob BLOB NOT NULL,
    rotation_blob BLOB NOT NULL,
    scene_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    owner_id INTEGER NOT NULL,
    PRIMARY KEY (team_id),
    FOREIGN KEY(team_id) REFERENCES mp_teams(team_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS mp_rooms (
    team_id INTEGER NOT NULL,
    game_start_time INTEGER NOT NULL,
    started INTEGER NOT NULL DEFAULT 0,
    ended INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (team_id),
    FOREIGN KEY(team_id) REFERENCES mp_teams(team_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS mp_room_members (
    team_id INTEGER NOT NULL,
    player_id INTEGER NOT NULL,
    is_ready INTEGER NOT NULL,
    exited INTEGER NOT NULL,
    fg_bytes BLOB NOT NULL,
    PRIMARY KEY (team_id, player_id),
    FOREIGN KEY(team_id,player_id) REFERENCES mp_team_members(team_id,player_id) ON DELETE CASCADE,
    FOREIGN KEY(team_id) REFERENCES mp_rooms(team_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS player_buffs (
    player_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('life','global')),
    buff_id INTEGER NOT NULL,
    end_time INTEGER NOT NULL,
    PRIMARY KEY(player_id,kind,buff_id),
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS outfit_dye_pending (
    player_id INTEGER PRIMARY KEY,
    is_paid INTEGER NOT NULL,
    outfit_id INTEGER NOT NULL,
    scheme_index INTEGER NOT NULL,
    color_blob BLOB NOT NULL,
    FOREIGN KEY(player_id) REFERENCES players(player_id) ON DELETE CASCADE
);
"""
