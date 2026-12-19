"""Coalesce index cleanup requests and run them on the idle log writer."""

import logging
import shutil
import threading

from . import index, settings as s, storage

_merge = None


def merge(path):
    # Only the OpenSearch request runs here. The worker owns ledger state
    # and verifies the actual deleted-doc count on the next idle pass.
    try:
        index.request(
            "POST",
            path + "/_forcemerge?only_expunge_deletes=true&flush=true",
            timeout=600,
        )
        index.request("POST", path + "/_refresh")
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "索引合并未完成，稍后复查 %s", type(exc).__name__
        )


def compact_ledger():
    # Only rebuild a substantially empty ledger, with room for a temporary copy.
    with s.database() as db:
        page = db.execute("PRAGMA page_size").fetchone()[0]
        unused = db.execute("PRAGMA freelist_count").fetchone()[0] * page
        total = db.execute("PRAGMA page_count").fetchone()[0] * page
        if unused < 8 * 1024**2 or unused * 4 < total:
            return
        if shutil.disk_usage(s.DATA).free < 2 * total + 8 * 1024**2:
            return
        db.execute("VACUUM")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def schedule(db):
    db.execute("INSERT OR IGNORE INTO index_reclaim(id) VALUES(1)")


def pending():
    with s.database() as db:
        row = db.execute("SELECT needs_space FROM index_reclaim").fetchone()
    if row:
        return "needs_space" if row[0] else "pending"
    return None


def rewrite_bytes():
    # Fully deleted segments need no live content copied. Budget for the full
    # size of mixed segments, as log records can vary greatly in length.
    response = index.request("GET", f"/{index.INDEX}/_segments")
    shards = response["indices"][index.INDEX]["shards"]
    return sum(
        segment["size_in_bytes"]
        for copies in shards.values()
        for shard in copies
        for segment in shard["segments"].values()
        if segment["deleted_docs"] and segment["num_docs"]
    )


def run():
    global _merge
    if _merge and _merge.is_alive():
        return
    if not pending() or index.read_only():
        return
    path = "/" + index.INDEX
    index.request("POST", path + "/_flush?wait_if_ongoing=true")
    stats = index.request("GET", path + "/_stats/docs")
    if not stats["_all"]["total"]["docs"]["deleted"]:
        with s.database() as db:
            db.execute("DELETE FROM index_reclaim")
        return
    required = rewrite_bytes()
    if any(free <= required for _, _, free in storage.search_disks()):
        with s.database() as db:
            db.execute("UPDATE index_reclaim SET needs_space=1")
        return

    with s.database() as db:
        db.execute("UPDATE index_reclaim SET needs_space=0")
    _merge = threading.Thread(target=merge, args=(path,), daemon=True)
    _merge.start()
