"""二级密码操作；状态只保存在secondary_passwords表。"""

from proto.net_pb2 import SPOperateRsp, SPOperateType, StatusCode
from utils import db
from utils.res_loader import table_rows


def password_length():
    for row in table_rows("GlobalConfig", "config"):
        if isinstance(row, dict) and row.get("key") == "SecondaryVerificationPasswordLength":
            values = row.get("values")
            if isinstance(values, (list, tuple)) and values:
                return int(values[0])
    return 6


@db.operation
def operate(player_id, req):
    state = db.get_secondary_password(player_id)
    rsp = SPOperateRsp(status=StatusCode.StatusCode_OK, operate_type=req.operate_type)
    match req.operate_type:
        case SPOperateType.SPOperateType_Open:
            if len(req.password) != password_length():
                rsp.status = StatusCode.StatusCode_FAIL
            else:
                state.update(password=req.password, open=True)
                rsp.sp_check_status = True
        case SPOperateType.SPOperateType_Change:
            if state["password"] and req.old_password != state["password"]:
                rsp.status = StatusCode.StatusCode_FAIL
            else:
                state["password"] = req.password
                rsp.sp_check_status = True
        case SPOperateType.SPOperateType_Check:
            rsp.sp_check_status = req.password == state["password"]
            if not rsp.sp_check_status:
                rsp.status = StatusCode.StatusCode_FAIL
        case SPOperateType.SPOperateType_Close:
            if state["password"] and req.password != state["password"]:
                rsp.status = StatusCode.StatusCode_FAIL
            else:
                state.update(password="", open=False)
                rsp.sp_check_status = True
    rsp.sp_open_status = state["open"]
    db.set_secondary_password(player_id, state)
    return rsp
