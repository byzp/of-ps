# 跨服好友、资料、私聊与送礼

## 概述

上游的 `network/remote_link.py` 只把在线玩家同步为临时的场景参与者：远端玩家 ID 是
本服内存里分配的别名，好友关系、好友主页、私聊和送礼都只查本服 `friend` / `players`
表，所以跨服玩家无法建立好友关系。本实现新增一层基于现有互联拓扑的跨服社交 RPC，
两端都运行本版本即可跨服使用：

- 好友搜索、申请、同意/拒绝、删除、拉黑/解除拉黑
- 好友列表（含亲密度、标签、底图）与实时在线状态
- 好友主页资料：昵称、签名、头像、头像框、性别、等级、生日、称号/徽章、
  手机背景/手机壳、花园点赞等完整 `PlayerBriefInfo`
- 跨服私聊（双向、历史记录、离线消息落地到对方服历史）
- 亲密度道具（双方亲密度同步）
- 心愿单：查看跨服好友心愿单、按商品查询想买的好友、替跨服好友购买并送礼
- 好友名片昵称显示为 `[服务器名]玩家昵称`，例如 `[Little Busters]神崎爱实`
- 好友申请、同意、删除、拉黑等已有协议完全不变，客户端无需更新

## 稳定身份与显示名

- `Config.LINK_SERVER_ID`：稳定服务器 UID，进程重启不变。留空时首次启动生成并保存到
  `Config.LINK_SERVER_ID_PATH`（默认 `./link_server_id.txt`，已加入 `.gitignore`）。
- `Config.SERVER_NAME`：服务器显示名，好友列表用它生成 `[SERVER_NAME]昵称` 前缀。
  例如把某服的 `SERVER_NAME` 配成 `beef`，该服玩家在别服好友列表里显示
  `[beef]神崎爱实`。
- 远端玩家仍使用本服分配的临时别名与客户端通信；别名现在按
  `(稳定服务器 UID, 原始玩家 UID)` 分配并复用，来源服重启/重连（临时 `_name` 变化）
  后同一远端玩家的别名不变，跨服好友和私聊历史不会失联。

## 互联协议

`proto/net.proto` 的互联消息只做向后兼容的字段追加：

- `LinkNegotiate` / `LinkMessage` / `PlayerInfo` 增加 `server_uid`、
  `server_label`、`origin_uid`、`origin_label`、`brief_info`。
- `LinkMessage.Type` 增加 `SOCIAL = 5`；`LinkMessage.social` 为 `SocialEnvelope`。
- `SocialEnvelope.Op`：`PROFILE`、`FRIEND_ADD`、`FRIEND_ACCEPT`、`FRIEND_DELETE`、
  `FRIEND_BLACK`、`PRIVATE_CHAT`、`WISH_LIST`、`WISH_WANTERS`、`WISH_GRANT`、
  `INTIMACY_SET`。
- 新增 `SocialItemCount`、`SocialWishQuery`、`SocialWishWanted`、
  `SocialWishGrant`、`SocialIntimacySet` 作为载荷。
- `SOCIAL` 消息按 `SocialEnvelope.to_server_uid` 沿现有最短路径树定向转发，
  支持 A—B—C 多跳中转；回复使用 `request_id` 关联，超时由
  `Config.SOCIAL_RPC_TIMEOUT`（默认 5 秒）控制。

旧版本节点会忽略新增字段，仍可维持原有的同频道互动；跨服好友/私聊/送礼需要
好友所属双方服务器都升级到本版本。

## 数据

- 新表 `cross_friend`：本服玩家对远端玩家的关系行，主键
  `(player_id, peer_server_uid, peer_player_id)`，保存状态、亲密度、标签、底图、
  服务器显示名缓存和对方名片缓存。
- 本地 `friend`、`players` 表结构不变，本地好友逻辑不变。
- 跨服私聊复用 `chat_messages`，双方各自在本服历史表存一份：
  本服消息 `player_id` 为原始 UID，远端消息为本服分配的稳定远端别名。
- 在线状态来自互联 PLAYER 目录里的远端会话（`RemoteSession.running/logged_in`）；
  来源服不可达或玩家离线时为离线。好友主页打开时额外向来源服发 `PROFILE`
  实时拉取完整名片并刷新缓存，离线时回退到最近一次缓存。

## 实现位置

- `network/remote_link.py`：稳定服务器 UID、`SOCIAL` 路由/转发、稳定别名字典、
  玩家名片随目录同步。
- `network/social_link.py`：`SocialEnvelope` 请求/应答封装、等待应答、超时清理。
- `server/social_service.py`：好友关系、资料、私聊、心愿单送礼、亲密度业务。
- `handlers/Friend*.py`、`OtherPlayerInfo.py`、`PrivateChatMsgRecord.py`、
  `SendChatMsg.py`、`SetFriendExtInfo.py`、`UseItemFriendIntimacy.py`、
  `WishList*.py`：按远端别名分流到 `social_service`。
- `handlers/Change*.py`、`UpdatePlayerAppearance.py`：资料变更后 `sync_player`
  刷新其他服的在线玩家名片缓存。

## 本地测试

测试不连接公网或线上服务器，启动 3 个隔离的本机 of-ps 实例（端口随机、临时数据库）：
A ↔ B ↔ C，其中 A 与 C 只通过 B 中转。

```bash
# 先按 README 生成 proto/net_pb2.py，并准备本地 resources/data（仓库不跟踪）
python -m unittest discover -s tests -p "test_cross_server_social.py" -v
```

用例覆盖：跨服搜索/申请/同意/拒绝、列表 `[服务器名]昵称` 与在线状态、完整主页名片
（改签名/头像/头像框/手机背景/手机壳后仍与本服一致）、双向私聊与历史、离线状态与
离线留言、亲密度道具双向同步、心愿单查询/送礼/礼包通知/心愿单消费、删除好友与拉黑，
以及 A—B—C 多跳下的好友、主页和私聊。

## 已知边界

- 跨服好友排行（深渊/挑战/首领rush 好友榜）、好友间隙加速、花园好友通知等仍使用
  本服好友数据，不在本次改动范围内。
- 历史离线消息只保证来源服与目标服可达时落地到对方历史；若目标服断网期间发送，
  消息会留在发送端历史，不会自动补投。
- 跨服亲密度/心愿单送礼需要目标服在线可达；失败时发送端会回滚已扣道具/亲密度。
