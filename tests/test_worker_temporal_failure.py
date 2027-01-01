"""
A stage that refuses a build keeps its kind, diagnostics and verdict on the
Temporal path, as on the Postgres path (`worker._on_stage_error`).

No Temporal server and no database: the activity's `ApplicationError` is built
by hand, and a fake connection records what is stored.
"""

from __future__ import annotations

import asyncio

import pytest
from temporalio.exceptions import ApplicationError

import stages  # noqa: F401 -- registers the stages
import worker_temporal
from publisher_orchestration.temporal_runtime import (
    ORCHESTRATOR_TASK_QUEUE, STAGE_ERROR, BuildWorkflow, BuildWorkflowInput, StageActivityInput,
    StageActivityOutput)
from publisher_stages import Diagnostic, get_registry
from tests.test_worker_stage_diagnostics import _Conn, _Cursor

LEASE = worker_temporal.worker.Lease("b1", 1)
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
    worker_temporal._record_failure(conn, LEASE, "t1", registry, ["extract", "preflight"], failure)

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
    worker_temporal._record_failure(conn, LEASE, "t1", get_registry(), ["preflight"], failure)
    assert [p[4] for s, p in conn.statements if "INSERT INTO build_stages" in s] == ["failed"]
    assert not any("INSERT INTO artifacts" in s for s, _ in conn.statements)


def test_progress_records_each_finished_stage_once():
    conn, registry = _Conn(), get_registry()
    recorded: set[str] = set()
    order = ["extract", "preflight"]
    outputs = {"extract": worker_temporal.StageActivityOutput(**FINISHED)}
    worker_temporal._record_outputs(conn, LEASE, "t1", registry, order, outputs, recorded)
    worker_temporal._record_outputs(conn, LEASE, "t1", registry, order, outputs, recorded)
    assert recorded == {"extract"}
    assert [p[2] for s, p in conn.statements if "INSERT INTO build_stages" in s] == ["extract"]

    # the failure path then adds only what progress had not recorded
    worker_temporal._record_failure(conn, LEASE, "t1", registry, order,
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
    asyncio.run(worker_temporal._record_progress(conn, LEASE, "t1", registry, ["extract"], _Handle(done), recorded))
    assert recorded == {"extract"}
    asyncio.run(worker_temporal._record_progress(conn, LEASE, "t1", registry, ["extract"],
                                                 _Handle(error=RuntimeError("busy")), recorded))
    assert recorded == {"extract"}


def test_a_build_another_worker_took_over_is_left_to_it(monkeypatch):
    """DH23: the workflow goes on for its new owner, and nothing is recorded."""
    from types import SimpleNamespace

    class Running(_Handle):
        result = staticmethod(asyncio.Event().wait)   # never ends

    async def start_workflow(*args, **kwargs):
        return Running({"extract": worker_temporal.StageActivityOutput(**FINISHED)})

    monkeypatch.setattr(worker_temporal, "plan", lambda *_: SimpleNamespace(order=["extract", "package"]))
    monkeypatch.setattr(worker_temporal, "PROGRESS_POLL_S", 0.01)
    monkeypatch.setattr(worker_temporal.worker, "_initial_inputs_for", lambda *_: {})
    monkeypatch.setattr(_Cursor, "rowcount", 0)
    conn = _Conn()
    with pytest.raises(worker_temporal.worker.LeaseLost):
        asyncio.run(asyncio.wait_for(worker_temporal._run_build_via_temporal(
            conn, {"id": "b1", "tenant_id": "t1", "attempt": 1},
            SimpleNamespace(start_workflow=start_workflow)), 10))
    assert [sql.split()[:2] for sql, _ in conn.statements] == [["UPDATE", "builds"]]


def test_no_secret_reaches_the_workflow_history(monkeypatch):
    """DH34: Temporal keeps the workflow's input in readable form."""
    from types import SimpleNamespace

    from temporalio.converter import default as converter

    key = {"api_key": "sk-secret-key"}
    monkeypatch.setenv("OPENROUTER_API_KEY", key["api_key"])
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret-password@db/p")
    inputs = {"ingest": {"docx_path": "/cas/book", "title": "Book"},
              "design-compile": {"designspec_path": None, "profile_name": "Generic 6x9"},
              "finish-gs": {"profile_name": "Generic 6x9"}, "preflight": {"profile_name": "Generic 6x9"},
              "structure-infer": key, "structure-propose": key, "layout-review": key}
    monkeypatch.setattr(worker_temporal.worker, "_initial_inputs_for", lambda *_: inputs)
    sent = []

    class Sent(Exception):
        pass

    async def start_workflow(_run, wf_input, **_kwargs):
        sent.append(wf_input)
        raise Sent

    with pytest.raises(Sent):
        asyncio.run(worker_temporal._run_build_via_temporal(
            _Conn(), {"id": "b1", "tenant_id": "t1", "attempt": 1}, SimpleNamespace(start_workflow=start_workflow)))

    payload = b"".join(p.data for p in converter().payload_converter.to_payloads(sent))
    assert b"/cas/book" in payload and b"secret" not in payload
    named = {stage: names for stage, names in sent[0].credentials_by_stage.items() if names}
    assert named == {stage: ["api_key"] for stage in ("structure-infer", "structure-propose", "layout-review")}
    assert set(named) <= set(sent[0].order), "the key's stages still run"


@pytest.mark.requires_temporal
def test_a_reclaimed_build_attaches_to_its_running_workflow(monkeypatch):
    """DH17: after a restart the build's workflow may still be running;
    starting it again was an error that failed a healthy build."""
    from types import SimpleNamespace

    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    order, registry = ["extract", "package"], get_registry()
    queues = {name: registry.get(name).queue for name in order}
    monkeypatch.setattr(worker_temporal, "build_registry", lambda config: registry)
    monkeypatch.setattr(worker_temporal, "plan", lambda registry, inputs: SimpleNamespace(order=order))
    monkeypatch.setattr(worker_temporal.worker, "_initial_inputs_for", lambda conn, build, registry: {})

    async def scenario():
        ran, started, release = [], asyncio.Event(), asyncio.Event()

        @activity.defn(name="run_stage_activity")
        async def stage(payload: StageActivityInput) -> StageActivityOutput:
            ran.append(payload.stage_name)
            started.set()
            await release.wait()
            return StageActivityOutput(new_artifact_paths={}, cache_hit=False, metrics={}, artifacts=[])

        conn = _Conn()
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(env.client, task_queue=ORCHESTRATOR_TASK_QUEUE, workflows=[BuildWorkflow]), \
                    Worker(env.client, task_queue=queues["extract"], activities=[stage]), \
                    Worker(env.client, task_queue=queues["package"], activities=[stage]):
                await env.client.start_workflow(
                    BuildWorkflow.run,
                    BuildWorkflowInput(build_id="attach", order=order, initial_inputs={}, cas_root="/data/cas",
                                       queue_by_stage=queues,
                                       timeout_by_stage={name: 60 for name in order}),
                    id="build-attach", task_queue=ORCHESTRATOR_TASK_QUEUE)
                await asyncio.wait_for(started.wait(), 30)
                reclaimed = asyncio.create_task(worker_temporal._run_build_via_temporal(
                    conn, {"id": "attach", "tenant_id": "t1", "attempt": 2}, env.client))
                await asyncio.sleep(0.5)
                release.set()
                await asyncio.wait_for(reclaimed, 30)
        return ran, conn

    ran, conn = asyncio.run(scenario())
    assert ran == order, "each stage ran once"
    assert any("status = 'completed'" in sql for sql, _ in conn.statements)
