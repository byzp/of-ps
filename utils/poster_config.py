"""Validate poster resources and exclude known client crashes before issuing instances."""


POSTER_ITEM_TAG = 5
# 10360 的被动 SpellPassive_40360.OnBuffInit 会列表越界，导致客户端角色初始化失败。
BLOCKED_POSTER_ITEM_IDS = frozenset((10360,))

_cached = None


def _rows(resources, resource_name, table_name):
    if isinstance(resources, dict):
        resource = resources.get(resource_name)
    else:
        resource_getter = getattr(resources, "get", None)
        if not callable(resource_getter):
            raise ValueError("资源容器必须是对象")
        resource = resource_getter(resource_name)
    if not isinstance(resource, dict):
        raise ValueError(f"资源表 {resource_name} 缺失或类型无效")
    table = resource.get(table_name)
    if not isinstance(table, dict):
        raise ValueError(f"资源表 {resource_name}.{table_name} 缺失或类型无效")
    rows = table.get("datas")
    if not isinstance(rows, (list, tuple)) or not rows:
        raise ValueError(f"资源表 {resource_name}.{table_name}.datas 缺失、为空或类型无效")
    return rows


def _integer(row, key):
    if key not in row:
        return None
    value = row[key]
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    return int(value)


def _index(rows):
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("资源表含无效行")
        row_id = _integer(row, "i_d")
        if row_id is not None:
            result.setdefault(row_id, []).append(row)
    return result


def _one(index, row_id):
    matches = index.get(row_id, ())
    return matches[0] if len(matches) == 1 else None


def _has_name_and_description(text_row):
    if not isinstance(text_row, dict):
        return False
    text = text_row.get("text")
    if not isinstance(text, (list, tuple)) or len(text) < 2:
        return False
    return all(isinstance(value, str) and value.strip() for value in text[:2])


def _resource_rows(resources):
    return {
        ("Item", "item"): _rows(resources, "Item", "item"),
        ("Poster", "poster"): _rows(resources, "Poster", "poster"),
        ("Poster", "poster_property"): _rows(resources, "Poster", "poster_property"),
        ("Poster", "poster_illustration"): _rows(resources, "Poster", "poster_illustration"),
        ("String_Simplified", "string_item_text"): _rows(resources, "String_Simplified", "string_item_text"),
        ("String_Simplified", "string_poster"): _rows(resources, "String_Simplified", "string_poster"),
        ("PassiveSpell", "spell_passive"): _rows(resources, "PassiveSpell", "spell_passive"),
    }


def _poster_item_ids(resources):
    global _cached
    rows = _resource_rows(resources)
    cached = _cached
    if cached is not None and resources is cached[0]:
        return cached[1], cached[2]

    item_rows = rows[("Item", "item")]
    poster_rows = rows[("Poster", "poster")]
    item_text_index = _index(rows[("String_Simplified", "string_item_text")])
    poster_text_index = _index(rows[("String_Simplified", "string_poster")])
    poster_index = _index(poster_rows)
    property_index = _index(rows[("Poster", "poster_property")])
    illustration_index = _index(rows[("Poster", "poster_illustration")])
    passive_index = _index(rows[("PassiveSpell", "spell_passive")])

    item_by_id = {}
    for row in item_rows:
        if not isinstance(row, dict):
            raise ValueError("Item.item.datas 含无效行")
        item_tag = _integer(row, "new_bag_item_tag")
        if item_tag != POSTER_ITEM_TAG:
            continue
        item_id = _integer(row, "i_d")
        if item_id is not None:
            item_by_id.setdefault(item_id, []).append(row)

    valid_ids = set()
    for item_id, matching_items in item_by_id.items():
        if item_id in BLOCKED_POSTER_ITEM_IDS or len(matching_items) != 1:
            continue
        item = matching_items[0]
        poster = _one(poster_index, item_id)
        if poster is None:
            continue
        # make_item stores Item.i_d as PosterInstance.poster_id, so both IDs
        # must resolve to the same poster row for downstream client requests.
        if (_integer(poster, "item_i_d") != item_id
                or _integer(poster, "i_d") != item_id):
            continue

        illustration_id = _integer(poster, "illustration_i_d")
        property_id = _integer(poster, "property_i_d")
        illustration = _one(illustration_index, illustration_id)
        property_row = _one(property_index, property_id)
        if illustration is None or property_row is None:
            continue

        item_text_id = _integer(item, "text_i_d")
        poster_text_id = _integer(illustration, "text_i_d")
        item_text = _one(item_text_index, item_text_id)
        poster_text = _one(poster_text_index, poster_text_id)
        if not _has_name_and_description(item_text) or not _has_name_and_description(poster_text):
            continue

        groups = property_row.get("poster_property_group_info")
        if not isinstance(groups, (list, tuple)) or not groups:
            continue
        has_all_effects = True
        for group in groups:
            if not isinstance(group, dict):
                has_all_effects = False
                break
            passive_id = _integer(group, "spell_passive")
            if passive_id is None or passive_id <= 0 or _one(passive_index, passive_id) is None:
                has_all_effects = False
                break
        if has_all_effects:
            valid_ids.add(item_id)

    cached = (resources, frozenset(item_by_id), frozenset(valid_ids))
    _cached = cached
    return cached[1], cached[2]


def valid_poster_item_ids(resources):
    """Return safe poster IDs with complete descriptions and passive effects."""
    return _poster_item_ids(resources)[1]


def invalid_poster_item_ids(resources):
    """Return poster item IDs that must not be granted to clients."""
    item_ids, valid_ids = _poster_item_ids(resources)
    return (item_ids - valid_ids) | BLOCKED_POSTER_ITEM_IDS
