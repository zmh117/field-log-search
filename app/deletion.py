from itertools import batched

from . import index, ledger, reclaim, settings as s


class BatchBusy(Exception):
    pass


def remove_files(db, bid):
    incoming = s.DATA / "incoming"
    packs = set()
    for file_id, pack_id in db.execute(
        """SELECT f.id, a.pack_id FROM files f
           LEFT JOIN archive_inputs a ON a.file_id=f.id WHERE f.batch=?""",
        (bid,),
    ):
        (incoming / file_id).unlink(missing_ok=True)
        if pack_id:
            # A cached pack is staged under a new ID for each upload.
            packs.add(pack_id)
    for pack_id in packs:
        (incoming / (pack_id + ".pack")).unlink(missing_ok=True)
    db.execute("DELETE FROM files WHERE batch=?", (bid,))
    db.execute("DELETE FROM batches WHERE id=?", (bid,))


def delete_batch(bid):
    with s.database() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM batches WHERE id=?", (bid,)).fetchone():
            return False
        if db.execute(
            "SELECT 1 FROM files WHERE batch=? AND status IN ('queued','publishing')",
            (bid,),
        ).fetchone():
            raise BatchBusy("批次正在导入，请在导入结束后删除")
        if db.execute(
            """SELECT 1 FROM publication WHERE (preparing OR committed<>published)
               AND EXISTS (SELECT 1 FROM files WHERE batch=? AND version IS NOT NULL)""",
            (bid,),
        ).fetchone():
            raise BatchBusy("索引正在恢复，请稍后再删除")
        # Persist intent before touching OpenSearch. A restart can repeat both steps.
        db.execute("INSERT OR IGNORE INTO batch_deletions VALUES(?)", (bid,))
    finish(bid)
    return True


def resume():
    with s.database() as db:
        pending = db.execute("SELECT batch FROM batch_deletions").fetchall()
    for (bid,) in pending:
        finish(bid)


def finish(bid):
    with s.database() as db:
        gens = db.execute(
            """SELECT DISTINCT v.gen FROM files f JOIN versions v ON v.id=f.version
               WHERE f.batch=?""",
            (bid,),
        ).fetchall()
        obsolete = []
        shared = {}
        cutoffs = []
        for (gen,) in gens:
            # A longer snapshot also owns the pieces of all of its prefixes.
            remaining = [
                {"size": r["size"], "delivery": ledger.delivery(r), "file": r["path"]}
                for r in db.execute(
                    """SELECT f.batch,f.tags,f.path,v.size FROM versions v
                       JOIN files f ON f.version=v.id
                       WHERE v.gen=? AND f.status='done' AND f.batch<>?
                       ORDER BY f.rowid""",
                    (gen, bid),
                )
            ]
            size = max((item["size"] for item in remaining), default=-1)
            cutoffs.append((gen, size))
            for vid, length in db.execute(
                "SELECT id,size FROM versions WHERE gen=?", (gen,)
            ):
                if length > size:
                    obsolete.append(vid)
                elif length == size:
                    shared[gen] = {"head": vid, "items": remaining}
        for ids in batched(obsolete, 2000):
            index.request(
                "POST",
                f"/{index.INDEX}/_delete_by_query?refresh=true",
                json={"query": {"terms": {"version": ids}}},
                timeout=300,
            )
        for group in batched(shared, 50):
            restore_shared({gen: shared[gen] for gen in group})

        db.execute("BEGIN IMMEDIATE")
        if gens:
            reclaim.schedule(db)
        db.executemany("DELETE FROM anchors WHERE gen=? AND pos>=?", cutoffs)
        db.executemany("DELETE FROM pieces WHERE id=?", [(vid,) for vid in obsolete])
        db.executemany("DELETE FROM versions WHERE id=?", [(vid,) for vid in obsolete])
        for vid in obsolete:
            (s.DATA / "pieces" / vid).unlink(missing_ok=True)
        remove_files(db, bid)


def restore_shared(groups):
    # An append may have superseded the last (possibly multiline) record.
    # Restore the retained head and rebuild memberships at each byte offset.
    script = """
        def doc = ctx._source;
        def group = params.groups[doc.gen];
        def deliveries = [];
        def batches = [];
        def tags = [];
        def file = null;
        for (def item : group.items) {
            if (item.size <= doc.offset) {continue;}
            if (file == null || item.file == doc.file) {file = item.file;}
            def d = item.delivery;
            if (deliveries.contains(d)) {continue;}
            deliveries.add(d);
            if (!batches.contains(d.batch)) {batches.add(d.batch);}
            for (def tag : d.tags) {if (!tags.contains(tag)) {tags.add(tag);}}
        }
        def retired = doc.version == group.head ? params.forever : doc.retired;
        if (doc.deliveries == deliveries && doc.retired == retired && doc.file == file) {
            ctx.op = 'noop';
            return;
        }
        doc.file = file;
        doc.deliveries = deliveries;
        doc.batches = batches;
        doc.tags = tags;
        doc.retired = retired;
    """
    index.request(
        "POST",
        f"/{index.INDEX}/_update_by_query?refresh=true",
        timeout=300,
        json={
            "query": {"terms": {"gen": list(groups)}},
            "script": {
                "source": script,
                "params": {"groups": groups, "forever": index.FOREVER},
            },
        },
    )
