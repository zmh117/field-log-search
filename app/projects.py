"""Editable shared names. Batches, log origins, OpenSearch and SVN use the original key."""

from . import settings as s


def resolve(db, project, *, active=False):
    row = db.execute(
        "SELECT project_key, deleted FROM projects WHERE project_key=? OR name=?",
        (project, project),
    ).fetchone()
    if active and (not row or row["deleted"]):
        raise ValueError("项目不存在或已删除，请重新选择或在「管理项目」中恢复")
    return row["project_key"] if row else project


def key(project):
    with s.database() as db:
        return resolve(db, project)


def names():
    with s.database() as db:
        return dict(db.execute("SELECT project_key, name FROM projects"))


def catalog(db, include_deleted=False):
    config = s.projects()
    shops = {}
    for key, shop in db.execute(
        "SELECT DISTINCT project_key,shop FROM locations WHERE shop<>'' ORDER BY shop"
    ):
        shops.setdefault(key, []).append(shop)
    return {
        name: {
            "project_key": project_key,
            "deleted": bool(deleted),
            "workshops": shops.get(project_key, []),
            "sources": list(config.get(project_key, {}).get("sources", {})),
        }
        for project_key, name, deleted in db.execute(
            "SELECT project_key, name, deleted FROM projects WHERE deleted=0 OR ? ORDER BY rowid",
            (include_deleted,),
        )
    }


def available_name(db, name, own_key=None):
    name = name.strip()
    if not name or len(name) > 80 or not name.isprintable():
        raise ValueError("项目名请填写 1 至 80 个可显示字符")
    existing = db.execute(
        "SELECT project_key, deleted FROM projects WHERE project_key=? OR name=?",
        (name, name),
    ).fetchone()
    if existing and existing["project_key"] != own_key:
        if existing["deleted"]:
            raise ValueError("项目已删除，请在「已删除」中恢复")
        raise ValueError("项目名已存在或被用作其他项目的固定标识")
    return name


def create(db, name):
    db.execute("BEGIN IMMEDIATE")
    name = available_name(db, name)
    db.execute("INSERT INTO projects(project_key, name) VALUES(?, ?)", (name, name))


def update(db, project_key, name, *, new_name=None, deleted=None):
    db.execute("BEGIN IMMEDIATE")
    # Match the name and state the editor saw, so stale dialogs cannot overwrite a colleague.
    if new_name is not None:
        new_name = available_name(db, new_name, project_key)
        result = db.execute(
            "UPDATE projects SET name=? WHERE project_key=? AND name=? AND deleted=0",
            (new_name, project_key, name),
        )
    elif deleted is not None:
        result = db.execute(
            "UPDATE projects SET deleted=? WHERE project_key=? AND name=? AND deleted=?",
            (deleted, project_key, name, not deleted),
        )
    else:
        raise ValueError("未指定项目变更")
    if not result.rowcount:
        raise ValueError("项目已变更，请刷新后重试")
