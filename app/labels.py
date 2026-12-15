"""Team suggestions. A location belongs to one project and one parent path."""

import json

ENV, BASE, SHOP = LOCATION = ("环境", "基地", "车间")


def setup(db, projects):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS label_groups(name TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS label_choices(
            name TEXT REFERENCES label_groups(name) ON DELETE CASCADE,
            value TEXT NOT NULL, PRIMARY KEY(name, value));
    """)
    db.execute("BEGIN IMMEDIATE")
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='locations'"
    ).fetchone():
        return
    db.execute("""CREATE TABLE locations(
        project_key TEXT NOT NULL, environment TEXT NOT NULL, base TEXT NOT NULL, shop TEXT NOT NULL,
        PRIMARY KEY(project_key, environment, base, shop))""")
    fresh = db.execute("INSERT OR IGNORE INTO label_groups VALUES(?)", (SHOP,)).rowcount
    if fresh:
        db.executemany("INSERT INTO label_groups VALUES(?)", [(ENV,), (BASE,)])
    # Seed once. Only keep candidates that hadn't been removed from the flat list.
    old = set(
        map(
            tuple,
            db.execute(
                "SELECT name, value FROM label_choices WHERE name IN (?,?,?)", LOCATION
            ),
        )
    )
    for project, config in projects.items():
        for shop in config.get("workshops", []):
            shop = shop.strip()
            if shop and (fresh or (SHOP, shop) in old):
                remember(db, project, {SHOP: shop})
    for project, shop, tags in db.execute(
        """SELECT DISTINCT b.project, f.shop, f.tags FROM files f JOIN batches b ON b.id=f.batch
           WHERE f.shop<>''"""
    ):
        fields = {SHOP: shop}
        for tag in json.loads(tags):
            name, sep, value = tag.partition("=")
            if sep and name in (ENV, BASE):
                fields[name] = value
        remember(
            db, project, {n: v for n, v in fields.items() if fresh or (n, v) in old}
        )
    db.executemany("DELETE FROM label_choices WHERE name=?", [(n,) for n in LOCATION])


def paths(db, project):
    sql = "SELECT environment, base, shop FROM locations"
    args = ()
    if project:
        sql += " WHERE project_key=?"
        args = (project,)
    return [
        tuple(r) for r in db.execute(sql + " ORDER BY environment, base, shop", args)
    ]


def groups(db):
    result = {}
    for name, value in db.execute("""
        SELECT name, value FROM label_groups LEFT JOIN label_choices USING(name)
        ORDER BY CASE name WHEN '环境' THEN 1 WHEN '基地' THEN 2 WHEN '车间' THEN 3 ELSE 4 END,
                 label_groups.rowid, value"""):
        values = result.setdefault(name, [])
        if value is not None:
            values.append(value)
    return result


def catalog(db, project="", environment="", base=""):
    result = groups(db)
    options = {name: set() for name in LOCATION}
    for env, site, shop in paths(db, project):
        if env:
            options[ENV].add(env)
        if environment and env != environment:
            continue
        if site:
            options[BASE].add(site)
        if shop and (not base or base == site):
            options[SHOP].add(shop)
    for name in LOCATION:
        if name in result:
            result[name] = sorted(options[name])
    return result


def remember(db, project, fields):
    """Write every prefix, so removing the last child never removes its parent."""
    path = ["", "", ""]
    for i, name in enumerate(LOCATION):
        if value := fields.get(name):
            path[i] = value
            db.execute(
                "INSERT OR IGNORE INTO locations VALUES(?,?,?,?)", (project, *path)
            )
    db.executemany(
        "INSERT OR IGNORE INTO label_choices VALUES(?, ?)",
        [(n, v) for n, v in fields.items() if n not in LOCATION],
    )


def clean_value(name, value):
    value = value.strip()
    limit = 80 if name == SHOP else 79 - len(name)
    if not value or len(value) > limit or not value.isprintable():
        raise ValueError(f"「{name}」请填写 1 至 {limit} 个可显示字符")
    return value


def edit_location(db, project, name, value, environment, base, remove):
    if not project:
        raise ValueError("请先选择项目")
    env = environment.strip() if name != ENV else ""
    site = base.strip() if name == SHOP else ""
    if remove:
        if name == ENV:
            db.execute(
                "DELETE FROM locations WHERE project_key=? AND environment=?",
                (project, value),
            )
        elif name == BASE:
            db.execute(
                "DELETE FROM locations WHERE project_key=? AND environment=? AND base=?",
                (project, env, value),
            )
        else:
            db.execute(
                "DELETE FROM locations WHERE project_key=? AND environment=? AND base=? AND shop=?",
                (project, env, site, value),
            )
        return
    if (env or site) and not db.execute(
        "SELECT 1 FROM locations WHERE project_key=? AND environment=? AND base=? AND shop=''",
        (project, env, site),
    ).fetchone():
        raise ValueError("上级选项已变化，请刷新后重新选择")
    fields = {ENV: env, BASE: site}
    fields[name] = value
    remember(db, project, fields)


def edit(db, name, value, *, remove, project="", environment="", base=""):
    name = name.strip()
    if (
        not name
        or len(name) > 32
        or not name.isprintable()
        or "=" in name
        or name in {"项目", "文件标签", "来源标识"}
    ):
        raise ValueError("请填 1 至 32 字的标签名，不能含等号或使用已有表单字段名")
    if value is not None:
        if not db.execute(
            "SELECT 1 FROM label_groups WHERE name=?", (name,)
        ).fetchone():
            raise ValueError("标签已删除，请刷新后重试")
        value = clean_value(name, value)
        if name in LOCATION:
            edit_location(db, project, name, value, environment, base, remove)
        elif remove:
            db.execute(
                "DELETE FROM label_choices WHERE name=? AND value=?", (name, value)
            )
        else:
            remember(db, project, {name: value})
    elif remove:
        if name == SHOP:
            raise ValueError("车间用于区分日志来源，只能删除候选值")
        if name == ENV:
            db.execute("DELETE FROM locations WHERE environment<>''")
        elif name == BASE:
            db.execute("DELETE FROM locations WHERE base<>''")
        db.execute("DELETE FROM label_groups WHERE name=?", (name,))
    else:
        if not db.execute(
            "INSERT OR IGNORE INTO label_groups VALUES(?)", (name,)
        ).rowcount:
            raise ValueError("标签名已存在")


def prepare(item, groups):
    shop = (item.shop or "").strip()
    fields = {SHOP: clean_value(SHOP, shop)} if shop else {}
    tags = {t.strip() for t in item.tags if t.strip()}
    for name, raw in item.labels.items():
        if not raw.strip():
            continue
        if name == SHOP or name not in groups:
            raise ValueError(f"标签「{name}」不可用，请在标签管理中检查后重试")
        value = clean_value(name, raw)
        fields[name] = value
        tags.add(f"{name}={value}")
    if len(tags) > 25:
        raise ValueError("每个文件最多 25 个标签")
    if any(len(tag) > 80 for tag in tags):
        raise ValueError("每个标签含名称最多 80 字")
    return shop, sorted(tags), fields
