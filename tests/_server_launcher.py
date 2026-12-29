"""Integration-test-only launcher for an isolated local of-ps server.

Never used by production ``main.py``. Run as a subprocess from
``tests/test_cross_server_social.py``; all state lives under OFPS_TEST_DIR.
"""

import json
import os
import sys
import threading
from pathlib import Path

REPO = str(Path(__file__).resolve().parents[1])
run_dir = os.environ["OFPS_TEST_DIR"]
os.makedirs(run_dir, exist_ok=True)
os.chdir(REPO)
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from config import Config

Config.SERVER_NAME = os.environ.get("OFPS_TEST_NAME", "test")
Config.LINK_SERVER_ID = os.environ.get("OFPS_TEST_UID", "uid-" + Config.SERVER_NAME)
Config.LINK_SERVER_ID_PATH = os.path.join(run_dir, "link_server_id.txt")
Config.GAME_SERVER_IP = "127.0.0.1"
Config.GAME_SERVER_PORT = int(os.environ["OFPS_TEST_GAME_PORT"])
Config.GAME_SERVER_GADGET_IP = "127.0.0.1"
Config.GAME_SERVER_GADGET_PORT = Config.GAME_SERVER_PORT
Config.HTTP_HOST = "127.0.0.1"
Config.HTTP_PORT = [int(os.environ["OFPS_TEST_HTTP_PORT"])]
Config.RES_URL = f"http://127.0.0.1:{Config.HTTP_PORT[0]}/Resources"
Config.LINK_OTHER_SERVER = True
Config.LINK_LISTEN = ("127.0.0.1", int(os.environ["OFPS_TEST_LINK_PORT"]))
Config.SELF_ADDR = ("127.0.0.1", int(os.environ["OFPS_TEST_LINK_PORT"]))
Config.SELF_ADDR_IS_PUBLIC = False
peers = os.environ.get("OFPS_TEST_PEER_LINK_PORTS") or os.environ.get(
    "OFPS_TEST_PEER_LINK_PORT", ""
)
Config.LINK_POOL = [
    ("127.0.0.1", int(port.strip()))
    for port in peers.split(",")
    if port.strip()
]
Config.LINK_POOL_CACHE = os.path.join(run_dir, "link_pool.json")
Config.DB_PATH = os.path.join(run_dir, "player.db")
Config.IN_MEMORY = False
Config.VERIFY_TOKEN = False
Config.SKIP_QUESTS = True
Config.HTTP_RATE_LIMIT = [0, 3, 1]
Config.GAME_IP_CONNECTION_LIMIT = [0]
Config.CLIENT_PACKET_RATE_LIMIT = [100000, 1, 20]
Config.PHOTO_STORAGE_DIR = os.path.join(run_dir, "photos")
Config.SOCIAL_RPC_TIMEOUT = 3.0
Config.OPEN_GM = False

import utils.res_loader as res_loader

res_loader.data_dir = os.path.join(REPO, "resources", "data")
res_loader.img_dir = os.path.join(REPO, "resources", "swirlnoisetexture")

# Upstream targets Python >= 3.11 (sqlite3.Connection.getlimit). The test
# machine may only have 3.10; supply the identical batching behaviour here.
if sys.version_info < (3, 11):
    import utils.db as dbmod

    def _execute_values_compat(self, prefix, rows, suffix="", parameters=()):
        rows = tuple(tuple(row) for row in rows)
        if not rows:
            return dbmod.db_result([], 0)
        width = len(rows[0])
        if not width or any(len(row) != width for row in rows):
            raise ValueError("batch rows must have the same nonzero width")
        parameters = tuple(parameters)

        def run_batches():
            batch_size = max(1, (999 - len(parameters)) // width)
            group = "(" + ",".join("?" for _ in range(width)) + ")"
            result, affected = [], 0
            for start in range(0, len(rows), batch_size):
                batch = rows[start : start + batch_size]
                values = tuple(value for row in batch for value in row)
                current = self.execute(
                    prefix + ",".join(group for _ in batch) + suffix,
                    parameters + values,
                )
                result.extend(current.fetchall())
                affected += current.rowcount
            return dbmod.db_result(result, affected)

        return self.run(run_batches)

    dbmod.db_warp.execute_values = _execute_values_compat


def _seed():
    import utils.db as db
    from utils import item_mgr

    res_loader.init()
    db.init()
    try:
        for record in json.loads(os.environ.get("OFPS_TEST_SEED", "[]")):
            player_id = int(record["player_id"])
            db.get_player_id(player_id)
            if record.get("name"):
                db.set_players_info(player_id, "player_name", record["name"])
            items = [(int(item), int(count)) for item, count in record.get("items", [])]
            if items:
                item_mgr.grant_items(player_id, items)
        db.save()
    finally:
        db.exit()


if os.environ.get("OFPS_TEST_SEED_ONLY") == "1":
    _seed()
    sys.exit(0)

import main

# The upstream console expects an interactive terminal; integration tests are headless.
main.cmd.start = lambda: threading.Event()
main.main()
