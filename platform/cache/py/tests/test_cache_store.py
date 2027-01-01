"""DH27: a second put() repairs an entry. `PostgresCacheStore`'s half is in
tests/integration/test_worker_durability.py."""

from publisher_cache import SqliteCacheStore


def test_a_second_put_replaces_the_entry(tmp_path):
    """put() follows a miss, so an entry already there points at a lost blob.
    Kept, it would make the stage run again on every build."""
    store = SqliteCacheStore(tmp_path / "index.sqlite")
    store.put("k", "ingest", 1, {"source": "lost"})
    store.put("k", "ingest", 1, {"source": "new"}, {"warnings": ["w"]})
    assert store.get("k") == {"output_refs": {"source": "new"}, "diagnostics": {"warnings": ["w"]}}
