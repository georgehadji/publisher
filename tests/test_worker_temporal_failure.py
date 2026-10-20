"""
A stage that refuses a build keeps its kind, diagnostics and verdict on the
Temporal path, as on the Postgres path (`worker._on_stage_error`).

No Temporal server and no database: the activity's `ApplicationError` is built
by hand, and a fake connection records what is stored.
"""

from __future__ import annotations

import pytest
from temporalio.exceptions import ApplicationError

import stages  # noqa: F401 -- registers the stages
import worker_temporal
from publisher_orchestration.temporal_runtime import STAGE_ERROR
from publisher_stages import Diagnostic, get_registry
from tests.test_worker_stage_diagnostics import _Conn

DIAG = Diagnostic(code="trim-size", severity="error", human_message="trim is 5x8, the profile needs 6x9")
VERDICT = {"kind": "report", "hash": "ab" * 32, "media_type": "application/json", "size": 12}
FINISHED = {"new_artifact_paths": {}, "cache_hit": False, "metrics": {"pages": 3.0}, "artifacts": [],
            "warnings": []}


def _details(**over):
    return {"kind": "BAD_INPUT", "diagnostics": [DIAG.to_dict()], "artifacts": [VERDICT],
            "stage": "preflight", "completed": {"extract": FINISHED}, **over}


def test_a_stage_failure_is_read_through_temporals_wrapping():
    inner = ApplicationError("preflight refused", _details(), type=STAGE_ERROR, non_retryable=True)
    outer = RuntimeError("Workflow execution failed")
    outer.__cause__ = RuntimeError("Activity task failed")
    outer.__cause__.__cause__ = inner
    found = worker_temporal._stage_failure(outer)
    assert found["kind"] == "BAD_INPUT" and found["stage"] == "preflight"
    assert found["message"] == "preflight refused" and found["artifacts"] == [VERDICT]


@pytest.mark.parametrize("exc", [
    RuntimeError("boom"),
    ApplicationError("not ours", {"kind": "x"}, type="Other"),
    ApplicationError("no details", type=STAGE_ERROR),
])
def test_any_other_failure_stays_internal(exc):
    assert worker_temporal._stage_failure(exc) is None


def test_the_failed_stage_its_diagnostics_and_its_verdict_are_recorded_with_what_finished():
    conn, registry = _Conn(), get_registry()
    failure = {**_details(), "message": "preflight refused"}
    worker_temporal._record_failure(conn, "b1", "t1", registry, ["extract", "preflight"], failure)

    written = [p for s, p in conn.statements if "INSERT INTO build_stages" in s]
    assert [(p[2], p[4]) for p in written] == [("extract", "completed"), ("preflight", "failed")]
    failed = written[1]
    assert failed[7].adapted == {"error_kind": "BAD_INPUT", "error": "preflight refused"}
    assert failed[8].adapted == [DIAG.to_dict()]

    artifacts = [p for s, p in conn.statements if "INSERT INTO artifacts" in s]
    assert len(artifacts) == 1 and "ab" * 32 in artifacts[0] and "preflight/1" in artifacts[0]


def test_a_failure_with_no_finished_stages_records_only_the_failed_one():
    conn = _Conn()
    failure = {**_details(artifacts=[], completed={}), "message": "bad"}
    worker_temporal._record_failure(conn, "b1", "t1", get_registry(), ["preflight"], failure)
    assert [p[4] for s, p in conn.statements if "INSERT INTO build_stages" in s] == ["failed"]
    assert not any("INSERT INTO artifacts" in s for s, _ in conn.statements)


def test_progress_records_each_finished_stage_once():
    conn, registry = _Conn(), get_registry()
    recorded: set[str] = set()
    order = ["extract", "preflight"]
    outputs = {"extract": worker_temporal.StageActivityOutput(**FINISHED)}
    worker_temporal._record_outputs(conn, "b1", "t1", registry, order, outputs, recorded)
    worker_temporal._record_outputs(conn, "b1", "t1", registry, order, outputs, recorded)
    assert recorded == {"extract"}
    assert [p[2] for s, p in conn.statements if "INSERT INTO build_stages" in s] == ["extract"]

    # the failure path then adds only what progress had not recorded
    worker_temporal._record_failure(conn, "b1", "t1", registry, order,
                                    {**_details(), "message": "refused"}, recorded)
    assert [p[2] for s, p in conn.statements if "INSERT INTO build_stages" in s] == ["extract", "preflight"]


class _Handle:
    def __init__(self, result=None, error=None):
        self._result, self._error = result, error

    async def query(self, _query):
        if self._error:
            raise self._error
        return self._result


def test_a_progress_poll_records_what_the_workflow_reports_and_survives_a_failed_query():
    import asyncio
    conn, registry, recorded = _Conn(), get_registry(), set()
    done = {"extract": worker_temporal.StageActivityOutput(**FINISHED)}
    asyncio.run(worker_temporal._record_progress(conn, "b1", "t1", registry, ["extract"], _Handle(done), recorded))
    assert recorded == {"extract"}
    asyncio.run(worker_temporal._record_progress(conn, "b1", "t1", registry, ["extract"],
                                                 _Handle(error=RuntimeError("busy")), recorded))
    assert recorded == {"extract"}
