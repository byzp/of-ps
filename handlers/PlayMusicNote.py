import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    PlayMusicNoteReq,
    PlayMusicNoteRsp,
    StatusCode,
)
from utils.res_loader import res
from server.scene_data import broadcast_scene, in_scene
from network.remote_link import rsend


@packet_handler(MsgId.PlayMusicNoteReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PlayMusicNoteReq()
        req.ParseFromString(data)

        start_time = int(time.time() * 1000) if req.music_note_id else 0

        rsp = PlayMusicNoteRsp()

        # 音符须在 MusicNote.music_note 配置内
        _notes = {
            m["i_d"]
            for m in res.get("MusicNote", {}).get("music_note", {}).get("datas", [])
            if isinstance(m, dict)
        }
        if _notes and req.music_note_id and req.music_note_id not in _notes:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.PlayMusicNoteRsp, rsp, packet_id)
            return
        rsp.status = StatusCode.StatusCode_OK
        rsp.player_id = session.player_id
        rsp.music_note_id = req.music_note_id
        rsp.start_time = start_time
        session.send(MsgId.PlayMusicNoteRsp, rsp, packet_id)  # 2673,2674
        broadcast_scene(session.scene_id, session.channel_id, MsgId.PlayMusicNoteRsp, rsp,
                        source=session, exclude=session.player_id)
        if in_scene(session, session.scene_id, session.channel_id):
            rsend(MsgId.PlayMusicNoteRsp, rsp, [session.scene_id, session.channel_id])

        # 乐谱播放通过2674广播；23号场景动作只用于更换乐器。
        if req.music_note_id:
            session.scene_player.playing_music_note.music_note_id = req.music_note_id
            session.scene_player.playing_music_note.start_time = start_time
        else:
            session.scene_player.ClearField("playing_music_note")
