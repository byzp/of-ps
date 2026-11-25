import asyncio
import logging
import sys

from config import Config
from network.game_session import GameSession
from network.packet_factory import PacketFactory
from server.scene_data import _session_list as session_list, lock_session
import server.notice_sync as notice_sync

logger = logging.getLogger(__name__)


class GameServer:
    def __init__(self):
        self.port = Config.GAME_SERVER_PORT
        self.running = True
        self.server_socket = None
        self._server = None
        self._loop = None
        self._stop_event = None
        self._client_tasks = set()
        self._sessions = set()

    def start(self):
        """Run the single asyncio loop that owns all client socket IO."""
        loop = self._new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._serve())
        except Exception:
            logger.exception("Game server loop failed")
        finally:
            if not loop.is_closed():
                loop.run_until_complete(self._shutdown())
                loop.close()
            self._loop = None

    @staticmethod
    def _new_event_loop():
        if sys.platform.startswith("linux"):
            try:
                import uvloop

                logger.info("Using uvloop for the game server")
                return uvloop.new_event_loop()
            except ImportError:
                logger.info("uvloop is unavailable, using asyncio event loop")
        return asyncio.new_event_loop()

    async def _serve(self):
        PacketFactory.initialize_handlers(Config.HANDLERS_PACKAGE)
        self._stop_event = asyncio.Event()
        self._server = await asyncio.start_server(
            self._accept_client,
            Config.GAME_SERVER_IP,
            self.port,
            backlog=1024,
            limit=64 * 1024,
            reuse_address=True,
            reuse_port=sys.platform.startswith("linux"),
        )
        sockets = self._server.sockets or ()
        self.server_socket = sockets[0] if sockets else None
        logger.info("Game server started on port %s", self.port)
        logger.info('For help, type "help"')
        notice_sync.init()

        try:
            await self._stop_event.wait()
        finally:
            await self._shutdown()

    async def _accept_client(self, reader, writer):
        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        address = writer.get_extra_info("peername")
        session = GameSession(reader, writer, address)
        self._sessions.add(session)
        with lock_session:
            session_list.append(session)
        logger.debug("New connection from %s", address)
        try:
            await session.run()
        finally:
            self._sessions.discard(session)
            if task is not None:
                self._client_tasks.discard(task)

    async def _shutdown(self):
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            self.server_socket = None

        sessions = list(self._sessions)
        for session in sessions:
            session.close()
        tasks = list(self._client_tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._sessions.clear()
        PacketFactory.shutdown(wait=False, cancel_futures=True)

    def _request_stop(self):
        if self._stop_event is not None:
            self._stop_event.set()

    def stop(self):
        self.running = False
        notice_sync.sync_stop = True
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._request_stop)
