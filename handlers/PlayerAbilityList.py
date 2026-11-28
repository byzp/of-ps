from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import PlayerAbilityListRsp, StatusCode

from utils import player_ability


@packet_handler(MsgId.PlayerAbilityListReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):

        rsp = PlayerAbilityListRsp()
        rsp.status = StatusCode.StatusCode_OK

        for ability_id, level in player_ability.unlocked_levels(session.player_id).items():
            rsp.ability_list.add(ability_id=ability_id, level=level)

        session.send(MsgId.PlayerAbilityListRsp, rsp, packet_id)  # 1611,1612
