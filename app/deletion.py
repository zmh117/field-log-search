"""Durable, explicit file/batch selections consumed by the single import worker."""

from itertools import batched

import httpx

from . import index, ledger, reclaim, settings as s


class BatchBusy(Exception):
    pass


# Only the worker updates this hint. The durable queue is authoritative.
phase = "queued"


def status():
    with s.database() as db:
        pending = [r[0] for r in db.execute("SELECT batch FROM cleanup_batches")]
    return {"batches": pending, "phase": phase if pending else "idle"}


def enqueue(bids, *, file_id=None, cancel_pending=False):
    # Validate the complete selection before making it visible to the worker.
    with s.database() as db:
        db.execute("BEGIN IMMEDIATE")
        for bid in set(bids):
            rows = db.execute(
                """SELECT status FROM files WHERE batch=? AND (? IS NULL OR id=?)""",
                (bid, file_id, file_id),
            ).fetchall()
            if not rows:
                raise LookupError("批次或文件不存在，可能已被删除，请刷新列表")
            if not cancel_pending and any(
                r[0] in ("queued", "publishing") for r in rows
            ):
                raise BatchBusy("文件正在导入，请刷新后确认取消导入并删除")
            if file_id is None:
                db.execute("INSERT OR IGNORE INTO batch_deletions VALUES(?)", (bid,))
            else:
                db.execute("INSERT OR IGNORE INTO file_deletions VALUES(?)", (file_id,))


def delete_batch(bid):
    enqueue([bid])
    resume()


def resume():
    global phase
    with s.database() as db:
        if not db.execute("SELECT 1 FROM cleanup_batches LIMIT 1").fetchone():
            return False
        try:
            # Freeze the exact file IDs. Requests arriving during OpenSearch work
            # stay in the queue for the next pass, even within the same batch.
            db.execute(
                """CREATE TEMP TABLE removing(id TEXT PRIMARY KEY, batch TEXT)"""
            )
            db.execute("""INSERT INTO removing SELECT id,batch FROM files
                          WHERE batch IN (SELECT batch FROM batch_deletions)
                             OR id IN (SELECT file_id FROM file_deletions)""")
            db.commit()
            phase = "files"
            finish(db)
            db.commit()
        except BatchBusy:
            raise
        except httpx.HTTPStatusError as exc:
            phase = (
                "blocked" if "cluster_block_exception" in exc.response.text else "retry"
            )
            raise
        except Exception:
            phase = "retry"
            raise
    phase = "queued"
    return True


def remove_inputs(db):
    incoming = s.DATA / "incoming"
    packs = set()
    for file_id, pack_id in db.execute(
        """SELECT r.id,a.pack_id FROM removing r LEFT JOIN archive_inputs a ON a.file_id=r.id"""
    ):
        (incoming / file_id).unlink(missing_ok=True)
        if pack_id:
            packs.add(pack_id)
    for pack in packs:
        if not db.execute(
            """SELECT 1 FROM archive_inputs a JOIN files f ON f.id=a.file_id
               WHERE a.pack_id=? AND f.status NOT IN ('done','rejected')
                 AND f.id NOT IN (SELECT id FROM removing)""",
            (pack,),
        ).fetchone():
            (incoming / (pack + ".pack")).unlink(missing_ok=True)


def drop_empty_batches(db):
    db.execute("""DELETE FROM batches WHERE id IN (SELECT batch FROM removing)
                  AND NOT EXISTS (SELECT 1 FROM files WHERE batch=batches.id)""")


def clear_exclusive_index(db, obsolete):
    # Never drop the index on a partial selection. Check both the ledger and
    # the physical index (including retired documents outside the search alias).
    if not obsolete or len(obsolete) > 10000:
        return False
    if db.execute("SELECT count(*) FROM versions").fetchone()[0] != len(obsolete):
        return False
    path = "/" + index.INDEX
    if index.client.head(path).status_code != 404:
        index.request("POST", path + "/_refresh")
        outside = index.request(
            "POST",
            path + "/_count",
            json={"query": {"bool": {"must_not": [{"terms": {"version": obsolete}}]}}},
        )
        if outside["count"]:
            return False
        index.request("DELETE", path)
    # A crash between dropping and recreating the empty index is resumable.
    index.initialize()
    index.publish(db.execute("SELECT committed FROM publication").fetchone()[0])
    return True


def finish(db):
    global phase
    gens = db.execute(
        """SELECT DISTINCT v.gen FROM removing r JOIN files f ON f.id=r.id
           JOIN versions v ON v.id=f.version"""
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
                   WHERE v.gen=? AND f.status IN ('done','publishing') AND f.id NOT IN (SELECT id FROM removing)
                   ORDER BY f.rowid""",
                (gen,),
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

    # Release exclusive bytes even if disk pressure blocks index writes. Until
    # completion the persisted selection prevents retries/imports reusing them.
    remove_inputs(db)
    # Queued, preview and failed files have no index to wait for. Complete
    # them even if another selected batch is waiting for the disk block.
    db.execute(
        "DELETE FROM files WHERE version IS NULL AND id IN (SELECT id FROM removing)"
    )
    drop_empty_batches(db)
    db.commit()
    if not gens:
        return
    for vid in obsolete:
        (s.DATA / "pieces" / vid).unlink(missing_ok=True)
    phase = "index"
    # Publishing a pending alias is itself a write. It must not block removing
    # the entire selected index when OpenSearch still allows index deletion.
    reset = not shared and clear_exclusive_index(db, obsolete)
    if not reset:
        if index.read_only():
            phase = "blocked"
            raise BatchBusy("原文已清理，正在等待检索磁盘解除只读限制")
        ledger.synchronize()
        for ids in batched(obsolete, 2000):
            # Bound individual requests for very large batches.
            while True:
                response = index.request(
                    "POST",
                    f"/{index.INDEX}/_delete_by_query?refresh=true&max_docs=50000&scroll_size=4000",
                    json={"query": {"terms": {"version": ids}}},
                    timeout=300,
                )
                if response["deleted"] < 50000:
                    break
        phase = "shared"
        for group in batched(shared, 50):
            restore_shared({gen: shared[gen] for gen in group})

    phase = "ledger"
    db.execute("BEGIN IMMEDIATE")
    if reset:
        db.execute("UPDATE publication SET published=committed, preparing=0")
        db.execute("DELETE FROM index_reclaim")
    else:
        reclaim.schedule(db)
    db.executemany("DELETE FROM anchors WHERE gen=? AND pos>=?", cutoffs)
    db.executemany("DELETE FROM pieces WHERE id=?", [(vid,) for vid in obsolete])
    db.executemany("DELETE FROM versions WHERE id=?", [(vid,) for vid in obsolete])
    db.execute("DELETE FROM files WHERE id IN (SELECT id FROM removing)")
    drop_empty_batches(db)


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
