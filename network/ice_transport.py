"""Standards-based STUN/TURN/ICE transport using aioice."""

from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

import aioice


class IceConfigurationError(ValueError):
    pass


@dataclass(frozen=True)
class IceServer:
    url: str
    username: str = ""
    credential: str = ""


def _server_parts(server):
    scheme, separator, address = server.url.partition(":")
    parsed = urlparse("//" + address) if separator else urlparse(server.url)
    if scheme not in {"stun", "stuns", "turn", "turns"}:
        raise IceConfigurationError("ICE server URL must use stun, turn or turns")
    if scheme == "stuns":
        raise IceConfigurationError("STUN over TLS is not supported by aioice")
    if not parsed.hostname or not parsed.port:
        raise IceConfigurationError("ICE server URL must include host and port")
    return parsed._replace(scheme=scheme)


class IceTransport:
    def __init__(self, servers, controlling=True, relay_only=False):
        servers = list(servers)
        parsed = [_server_parts(server) for server in servers]
        stun_servers = [item for item in parsed if item.scheme == "stun"]
        turn_servers = [item for item in parsed if item.scheme in {"turn", "turns"}]
        if len(stun_servers) > 1 or len(turn_servers) > 1:
            raise IceConfigurationError("aioice supports one STUN and one TURN server")
        stun = stun_servers[0] if stun_servers else None
        turn = turn_servers[0] if turn_servers else None
        if relay_only and turn is None:
            raise IceConfigurationError("relay-only mode requires a TURN server")
        self.controlling = bool(controlling)
        self.relay_only = relay_only
        self._stun = (stun.hostname, stun.port) if stun else None
        self._turn = (turn.hostname, turn.port) if turn else None
        self._turn_ssl = bool(turn and turn.scheme == "turns")
        transport_values = parse_qs(turn.query).get("transport", ["udp"]) if turn else ["udp"]
        self._turn_transport = transport_values[0]
        if self._turn_transport not in {"udp", "tcp"}:
            raise IceConfigurationError("TURN transport must be udp or tcp")
        turn_config = next(
            (
                server
                for server in servers
                if server.url.partition(":")[0] in {"turn", "turns"}
            ),
            None,
        )
        self._username = turn_config.username if turn_config else ""
        self._credential = turn_config.credential if turn_config else ""
        if turn and (not self._username or not self._credential):
            raise IceConfigurationError("TURN requires username and credential")
        self.connection = aioice.Connection(
            ice_controlling=self.controlling,
            stun_server=self._stun,
            turn_server=self._turn,
            turn_username=self._username if turn else None,
            turn_password=self._credential if turn else None,
            turn_ssl=self._turn_ssl,
            turn_transport=self._turn_transport,
            transport_policy=(
                aioice.TransportPolicy.RELAY
                if relay_only
                else aioice.TransportPolicy.ALL
            ),
        )

    @property
    def local_username(self):
        return self.connection.local_username

    @property
    def local_password(self):
        return self.connection.local_password

    async def gather(self):
        await self.connection.gather_candidates()
        candidates = [
            candidate.to_sdp() for candidate in self.connection.local_candidates
        ]
        if self.relay_only and not any(
            candidate.type == "relay" for candidate in self.connection.local_candidates
        ):
            raise IceConfigurationError("TURN did not produce a relay candidate")
        return candidates

    async def connect(self, remote_candidates, remote_username, remote_password):
        if not remote_username or not remote_password:
            raise IceConfigurationError("remote ICE username and password are required")
        self.connection.remote_username = remote_username
        self.connection.remote_password = remote_password
        for candidate in remote_candidates:
            await self.connection.add_remote_candidate(
                aioice.Candidate.from_sdp(candidate)
            )
        await self.connection.add_remote_candidate(None)
        await self.connection.connect()

    async def send(self, data, component=1):
        await self.connection.sendto(data, component)

    async def receive(self):
        return await self.connection.recvfrom()

    async def close(self):
        await self.connection.close()
