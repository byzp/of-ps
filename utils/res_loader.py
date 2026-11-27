import os
import json
from PIL import Image

res = {}
data_dir = "./resources/data"
img_dir = "./resources/swirlnoisetexture"


def table_rows(resource_name, table_name):
    """返回资源表行；表缺失、空表或容器类型错误时返回空序列。"""
    resource = res.get(resource_name)
    if not isinstance(resource, dict):
        return ()
    table = resource.get(table_name)
    if not isinstance(table, dict):
        return ()
    rows = table.get("datas")
    if not isinstance(rows, (list, tuple)):
        return ()
    return rows


def find_row(resource_name, table_name, row_id):
    """按真实 i_d 查行；损坏的数字字符串由 int 向上传播。"""
    for row in table_rows(resource_name, table_name):
        if not isinstance(row, dict):
            continue
        value = row.get("i_d")
        if not isinstance(value, (int, str)):
            continue
        if int(value) == row_id:
            return row
    return None


def convert_lists_to_tuples(obj):
    if isinstance(obj, list):
        return tuple(convert_lists_to_tuples(item) for item in obj)
    elif isinstance(obj, dict):
        return {key: convert_lists_to_tuples(value) for key, value in obj.items()}
    else:
        return obj


def init():
    global res
    for f in os.listdir(data_dir):
        with open(os.path.join(data_dir, f), "r", encoding="UTF-8") as jf:
            res[f.split(".")[0]] = json.load(jf)
    for f in os.listdir(img_dir):
        res[f] = Image.open(os.path.join(img_dir, f)).convert("RGBA")
    for key in res:
        res[key] = convert_lists_to_tuples(res[key])
