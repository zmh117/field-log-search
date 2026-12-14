"""Shared upload suggestions. Imported files keep their own shop and tag text."""

SHOP = "车间"


def setup(db, projects):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS label_groups(name TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS label_choices(
            name TEXT REFERENCES label_groups(name) ON DELETE CASCADE,
            value TEXT NOT NULL, PRIMARY KEY(name, value));
    """)
    # The required shop group is permanent. Seed once, even if all choices are deleted.
    if db.execute("INSERT OR IGNORE INTO label_groups VALUES(?)", (SHOP,)).rowcount:
        db.executemany("INSERT INTO label_groups VALUES(?)", [("环境",), ("基地",)])
        remember(
            db,
            {
                (SHOP, v.strip())
                for p in projects.values()
                for v in p.get("workshops", [])
                if v.strip()
            },
        )
        db.execute(
            """INSERT OR IGNORE INTO label_choices
                      SELECT ?, shop FROM files WHERE shop <> ''""",
            (SHOP,),
        )


def catalog(db):
    groups = {}
    for name, value in db.execute("""
        SELECT name, value FROM label_groups LEFT JOIN label_choices USING(name)
        ORDER BY label_groups.rowid, value"""):
        values = groups.setdefault(name, [])
        if value is not None:
            values.append(value)
    return groups


def remember(db, pairs):
    db.executemany("INSERT OR IGNORE INTO label_choices VALUES(?, ?)", pairs)


def clean_value(name, value):
    value = value.strip()
    limit = 80 if name == SHOP else 79 - len(name)
    if not value or len(value) > limit or not value.isprintable():
        raise ValueError(f"「{name}」请填写 1 至 {limit} 个可显示字符")
    return value


def edit(db, name, value, *, remove):
    name = name.strip()
    if (
        not name
        or len(name) > 32
        or not name.isprintable()
        or "=" in name
        or name in {"项目", "文件标签", "来源标识"}
    ):
        raise ValueError("请填 1 至 32 字的标签名，不能含等号或使用已有表单字段名")
    db.execute("BEGIN IMMEDIATE")
    if value is not None:
        if not db.execute(
            "SELECT 1 FROM label_groups WHERE name=?", (name,)
        ).fetchone():
            raise ValueError("标签已删除，请刷新后重试")
        pair = (name, clean_value(name, value))
        if remove:
            db.execute("DELETE FROM label_choices WHERE name=? AND value=?", pair)
        else:
            remember(db, [pair])
    elif remove:
        if name == SHOP:
            raise ValueError("车间用于区分日志来源，只能删除候选值")
        db.execute("DELETE FROM label_groups WHERE name=?", (name,))
    else:
        if not db.execute(
            "INSERT OR IGNORE INTO label_groups VALUES(?)", (name,)
        ).rowcount:
            raise ValueError("标签名已存在")


def prepare(item, groups):
    shop = clean_value(SHOP, item.shop)
    pairs = {(SHOP, shop)}
    tags = {t.strip() for t in item.tags if t.strip()}
    for name, raw in item.labels.items():
        if name == SHOP or name not in groups:
            raise ValueError(f"标签「{name}」不可用，请在标签管理中检查后重试")
        value = clean_value(name, raw)
        pairs.add((name, value))
        tags.add(f"{name}={value}")
    if len(tags) > 25:
        raise ValueError("每个文件最多 25 个标签")
    if any(len(tag) > 80 for tag in tags):
        raise ValueError("每个标签含名称最多 80 字")
    return shop, sorted(tags), pairs
