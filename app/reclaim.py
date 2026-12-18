"""Coalesce index cleanup requests and run them on the idle log writer."""

from . import index, settings as s, storage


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
    if not pending():
        return
    path = "/" + index.INDEX
    index.request("POST", path + "/_flush?wait_if_ongoing=true")
    required = rewrite_bytes()
    if any(free <= required for _, _, free in storage.search_disks()):
        with s.database() as db:
            db.execute("UPDATE index_reclaim SET needs_space=1")
        return

    index.request(
        "POST", path + "/_forcemerge?only_expunge_deletes=true&flush=true", timeout=600
    )
    index.request("POST", path + "/_refresh")
    stats = index.request("GET", path + "/_stats/docs")
    with s.database() as db:
        # A successful merge can still retain recent deletes for shard recovery.
        # Leave the request queued for the next idle pass in that case.
        if stats["_all"]["total"]["docs"]["deleted"]:
            db.execute("UPDATE index_reclaim SET needs_space=0")
        else:
            db.execute("DELETE FROM index_reclaim")
