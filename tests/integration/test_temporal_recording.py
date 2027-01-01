"""
The Temporal path's recording (`worker_temporal._record_*`) against a real
Postgres: tests/test_worker_temporal_failure.py checks the same calls against a
fake connection, which cannot see a column, a constraint or a row-level policy.

No Temporal server: the workflow's results are built by hand.
"""

from __future__ import annotations

import psycopg2.extras

import stages  # noqa: F401 -- registers the stages
import worker_temporal
from conftest import insert_build
from publisher_stages import get_registry
from tests.test_worker_temporal_failure import DIAG, FINISHED, VERDICT, _details

TENANT = "test-tenant-temporal"
ORDER = ["extract", "preflight"]


def _rows(db, table: str, build_id: str) -> list[dict]:
    with db.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(f"SELECT * FROM {table} WHERE build_id = %s ORDER BY 1", (build_id,))  # noqa: S608
        return list(cur.fetchall())


def test_progress_then_a_refusal_are_recorded_once_each(db, require_postgres):
    build_id = "test-temporal-recording"
    insert_build(db, build_id, "test-doc-temporal", TENANT, status="running", attempt=1)
    lease = worker_temporal.worker.Lease(build_id, 1)
    registry, recorded = get_registry(), set()

    finished = {"extract": worker_temporal.StageActivityOutput(**FINISHED)}
    worker_temporal._record_outputs(db, lease, TENANT, registry, ORDER, finished, recorded)
    worker_temporal._record_outputs(db, lease, TENANT, registry, ORDER, finished, recorded)
    db.commit()
    assert [(r["stage_name"], r["status"]) for r in _rows(db, "build_stages", build_id)] == [("extract", "completed")]

    worker_temporal._record_failure(db, lease, TENANT, registry, ORDER,
                                    {**_details(), "message": "preflight refused"}, recorded)
    db.commit()
    stages_ = {r["stage_name"]: r for r in _rows(db, "build_stages", build_id)}
    assert set(stages_) == {"extract", "preflight"}
    assert stages_["preflight"]["status"] == "failed"
    assert stages_["preflight"]["diagnostics"] == [DIAG.to_dict()]
    assert stages_["preflight"]["metrics"]["error_kind"] == "BAD_INPUT"
    assert [r["sha256"] for r in _rows(db, "artifacts", build_id)] == [VERDICT["hash"]]
