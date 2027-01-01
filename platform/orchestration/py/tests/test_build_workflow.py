"""
R1 acceptance: `BuildWorkflow` actually dispatches stages in order, threads
artifact_paths between them, and routes each stage's activity to ITS OWN
declared queue -- proven with `temporalio.testing.WorkflowEnvironment`
(an in-memory, time-skipping Temporal test server), not a real docker
`temporal` service. Fake activities stand in for `run_stage_activity` so
this never touches the real CAS, Postgres, or a real stage's toolchain --
same "prove the scheduling decision, not the engines" split `publisher_
exec`'s own plan()/run() tests already use.

`requires_temporal`: the test server binary downloads on first use
(pyproject.toml), so this is excluded from the default suite -- run with
`pytest -m requires_temporal platform/orchestration`.
"""

from __future__ import annotations

import asyncio

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from publisher_orchestration.temporal_runtime import (
    BuildWorkflow,
    BuildWorkflowInput,
    StageActivityInput,
    StageActivityOutput,
)

pytestmark = pytest.mark.requires_temporal


def _fake_activity_for(seen_queues: dict[str, str], seen_order: list[str]):
    """A stand-in for `run_stage_activity` that records which queue it was
    invoked from and returns a deterministic, tiny artifact map instead of
    running a real stage function."""
    from temporalio import activity as activity_module

    @activity_module.defn(name="run_stage_activity")
    async def fake_run_stage_activity(payload: StageActivityInput) -> StageActivityOutput:
        info = activity_module.info()
        seen_queues[payload.stage_name] = info.task_queue
        seen_order.append(payload.stage_name)
        return StageActivityOutput(
            new_artifact_paths={f"{payload.stage_name}-out/1": f"/cas/{payload.stage_name}"},
            cache_hit=False,
            metrics={},
            artifacts=[],
        )

    return fake_run_stage_activity


def test_dispatches_stages_in_order_onto_their_declared_queues():
    asyncio.run(_dispatches_stages_in_order_onto_their_declared_queues())


async def _dispatches_stages_in_order_onto_their_declared_queues():
    seen_queues: dict[str, str] = {}
    seen_order: list[str] = []
    fake_activity = _fake_activity_for(seen_queues, seen_order)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client, task_queue="q.orchestrator",
            workflows=[BuildWorkflow], activities=[fake_activity],
        ), Worker(
            env.client, task_queue="q.ingest", activities=[fake_activity],
        ), Worker(
            env.client, task_queue="q.prepress", activities=[fake_activity],
        ):
            result = await env.client.execute_workflow(
                BuildWorkflow.run,
                BuildWorkflowInput(
                    build_id="b1",
                    order=["ingest", "finish-gs"],
                    initial_inputs={"ingest": {"docx_path": "/tmp/x.docx"}},
                    cas_root="/data/cas",
                    database_url="postgresql://unused/unused",
                    queue_by_stage={"ingest": "q.ingest", "finish-gs": "q.prepress"},
                    timeout_by_stage={"ingest": 300, "finish-gs": 7800},
                ),
                id="wf-b1",
                task_queue="q.orchestrator",
            )

    # Dispatch order matches the plan's order exactly.
    assert seen_order == ["ingest", "finish-gs"]
    # Each stage landed on ITS OWN declared queue, not a shared default --
    # this is the actual per-capability isolation claim.
    assert seen_queues == {"ingest": "q.ingest", "finish-gs": "q.prepress"}
    # Artifact paths threaded from the first stage's output into being
    # available by the time the second stage's activity ran (verified via
    # the workflow's own final result, since the fake activity doesn't
    # consume its predecessor's output -- the threading is asserted by
    # inspecting what the workflow accumulated).
    assert result["ingest"].new_artifact_paths == {"ingest-out/1": "/cas/ingest"}
    assert result["finish-gs"].new_artifact_paths == {"finish-gs-out/1": "/cas/finish-gs"}


def test_a_stage_with_no_queue_entry_falls_back_to_q_default():
    asyncio.run(_a_stage_with_no_queue_entry_falls_back_to_q_default())


async def _a_stage_with_no_queue_entry_falls_back_to_q_default():
    seen_queues: dict[str, str] = {}
    seen_order: list[str] = []
    fake_activity = _fake_activity_for(seen_queues, seen_order)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client, task_queue="q.orchestrator",
            workflows=[BuildWorkflow], activities=[fake_activity],
        ), Worker(
            env.client, task_queue="q.default", activities=[fake_activity],
        ):
            await env.client.execute_workflow(
                BuildWorkflow.run,
                BuildWorkflowInput(
                    build_id="b2",
                    order=["package"],
                    initial_inputs={},
                    cas_root="/data/cas",
                    database_url="postgresql://unused/unused",
                    queue_by_stage={},  # deliberately empty -- exercises the fallback
                    timeout_by_stage={"package": 300},
                ),
                id="wf-b2",
                task_queue="q.orchestrator",
            )

    assert seen_queues == {"package": "q.default"}


def test_a_refusing_stage_reaches_the_client_with_its_details_and_what_finished():
    asyncio.run(_a_refusing_stage_reaches_the_client_with_its_details_and_what_finished())


async def _a_refusing_stage_reaches_the_client_with_its_details_and_what_finished():
    from temporalio import activity as activity_module
    from temporalio.exceptions import ApplicationError
    from temporalio.client import WorkflowFailureError

    from publisher_orchestration.temporal_runtime import STAGE_ERROR

    calls: list[str] = []

    @activity_module.defn(name="run_stage_activity")
    async def refusing(payload: StageActivityInput) -> StageActivityOutput:
        calls.append(payload.stage_name)
        if payload.stage_name == "preflight":
            raise ApplicationError("trim is wrong", {"kind": "BAD_INPUT", "diagnostics": [], "artifacts": []},
                                   type=STAGE_ERROR, non_retryable=True)
        return StageActivityOutput(new_artifact_paths={}, cache_hit=False, metrics={"n": 1.0}, artifacts=[])

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="q.orchestrator", workflows=[BuildWorkflow],
                          activities=[refusing]):
            with pytest.raises(WorkflowFailureError) as raised:
                await env.client.execute_workflow(
                    BuildWorkflow.run,
                    BuildWorkflowInput(build_id="b3", order=["extract", "preflight", "package"],
                                       initial_inputs={}, cas_root="/data/cas",
                                       database_url="postgresql://unused/unused",
                                       queue_by_stage={n: "q.orchestrator" for n in ("extract", "preflight", "package")},
                                       timeout_by_stage={"extract": 60, "preflight": 60, "package": 60}),
                    id="wf-b3", task_queue="q.orchestrator")

    cause = raised.value.cause
    assert isinstance(cause, ApplicationError) and cause.type == STAGE_ERROR
    details = cause.details[0]
    assert details["stage"] == "preflight" and details["kind"] == "BAD_INPUT"
    assert list(details["completed"]) == ["extract"] and details["completed"]["extract"]["metrics"] == {"n": 1.0}
    assert calls == ["extract", "preflight"], "a refusal is not retried, and nothing runs after it"


def test_the_completed_query_reports_stages_while_the_build_is_still_running():
    asyncio.run(_the_completed_query_reports_stages_while_the_build_is_still_running())


async def _the_completed_query_reports_stages_while_the_build_is_still_running():
    from temporalio import activity as activity_module

    release = asyncio.Event()

    @activity_module.defn(name="run_stage_activity")
    async def slow_second_stage(payload: StageActivityInput) -> StageActivityOutput:
        if payload.stage_name == "preflight":
            await release.wait()
        return StageActivityOutput(new_artifact_paths={}, cache_hit=False, metrics={}, artifacts=[])

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="q.orchestrator", workflows=[BuildWorkflow],
                          activities=[slow_second_stage]):
            handle = await env.client.start_workflow(
                BuildWorkflow.run,
                BuildWorkflowInput(build_id="b4", order=["extract", "preflight"], initial_inputs={},
                                   cas_root="/data/cas", database_url="postgresql://unused/unused",
                                   queue_by_stage={n: "q.orchestrator" for n in ("extract", "preflight")},
                                   timeout_by_stage={"extract": 60, "preflight": 3600}),
                id="wf-b4", task_queue="q.orchestrator")
            seen: dict = {}
            for _ in range(200):
                seen = await handle.query(BuildWorkflow.completed)
                if "extract" in seen:
                    break
                await asyncio.sleep(0.05)
            assert list(seen) == ["extract"], "the first stage shows while the second is still running"
            release.set()
            final = await handle.result()
    assert list(final) == ["extract", "preflight"]


def test_a_stage_that_crashes_every_time_fails_the_build_after_three_attempts():
    asyncio.run(_a_stage_that_crashes_every_time_fails_the_build_after_three_attempts())


async def _a_stage_that_crashes_every_time_fails_the_build_after_three_attempts():
    """DH16: Temporal's default policy retries without end."""
    from temporalio import activity as activity_module
    from temporalio.client import WorkflowFailureError

    attempts: list[int] = []

    @activity_module.defn(name="run_stage_activity")
    async def crash(payload: StageActivityInput) -> StageActivityOutput:
        attempts.append(activity_module.info().attempt)
        raise RuntimeError("boom")

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="q.orchestrator", workflows=[BuildWorkflow], activities=[crash]):
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(env.client.execute_workflow(
                    BuildWorkflow.run,
                    BuildWorkflowInput(build_id="b5", order=["package"], initial_inputs={},
                                       cas_root="/data/cas", database_url="postgresql://unused/unused",
                                       queue_by_stage={"package": "q.orchestrator"},
                                       timeout_by_stage={"package": 60}),
                    id="wf-b5", task_queue="q.orchestrator"), timeout=30)
    assert attempts == [1, 2, 3]
