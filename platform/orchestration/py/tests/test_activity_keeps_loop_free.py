"""
A stage is blocking code, and `worker_temporal` runs the claim loop (lease
renewal, live progress polling) on the same event loop as the stage activities.
`StageActivities.run_stage` must not hold that loop while a stage runs.

No Temporal server: the activity is a plain coroutine, called directly with a
stand-in for `run_single_stage` that blocks.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
import stages  # noqa: F401 -- registers the stages
from publisher_orchestration.temporal_runtime import (
    STAGE_ERROR, StageActivities, StageActivityInput, run_workers)
from publisher_stages import get_registry
from temporalio.exceptions import ApplicationError


def test_the_loop_keeps_running_while_a_stage_blocks(monkeypatch):
    import publisher_cache
    import publisher_exec

    def blocking_stage(*_a, **_k):
        time.sleep(0.6)
        return SimpleNamespace(cache_hit=False, metrics={}, artifacts=[], warnings=[]), {}

    monkeypatch.setattr(publisher_exec, "run_single_stage", blocking_stage)
    monkeypatch.setattr(publisher_cache, "PostgresCacheStore", lambda _url: object())
    stage = get_registry().names()[0]
    payload = StageActivityInput(stage_name=stage, build_id="b", cas_root="/x",
                                 artifact_paths={}, explicit_inputs={}, allow_stub_engines=False)

    async def scenario() -> int:
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.05)
                ticks += 1

        task = asyncio.create_task(ticker())
        await StageActivities("x").run_stage(payload)
        task.cancel()
        return ticks

    # On the loop, the stage would block it for the full 0.6 s: no ticks at all.
    assert asyncio.run(scenario()) >= 5


def test_a_stage_gets_its_credential_from_this_process(monkeypatch):
    """DH34: the payload names the input; only the environment holds its value."""
    import publisher_cache
    import publisher_exec

    seen = {}

    def stage(*_a, resolved_inputs, **_k):
        seen.update(resolved_inputs)
        return SimpleNamespace(cache_hit=False, metrics={}, artifacts=[], warnings=[]), {}

    monkeypatch.setattr(publisher_exec, "run_single_stage", stage)
    monkeypatch.setattr(publisher_cache, "PostgresCacheStore", lambda _url: object())
    payload = StageActivityInput(stage_name="structure-infer", build_id="b", cas_root="/x", artifact_paths={},
                                 explicit_inputs={}, credential_inputs=["api_key"])

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    asyncio.run(StageActivities("x").run_stage(payload))
    assert seen == {"api_key": "sk-test"}

    monkeypatch.delenv("OPENROUTER_API_KEY")
    with pytest.raises(ApplicationError, match="OPENROUTER_API_KEY") as refused:
        asyncio.run(StageActivities("x").run_stage(payload))
    assert refused.value.type == STAGE_ERROR and refused.value.details[0]["kind"] == "infra"


@pytest.mark.parametrize("ends", ["stopped", "crashed", "never started"])
def test_workers_are_shut_down_when_the_process_is_to_stop(monkeypatch, ends):
    """They were cancelled, or not told at all, and the process hung until it
    was killed."""
    from publisher_orchestration import temporal_runtime

    class FakeWorker:
        def __init__(self):
            self.stop = asyncio.Event()

        async def run(self):
            if ends == "never started":
                raise RuntimeError("never started")
            await self.stop.wait()

        async def shutdown(self):
            self.stop.set()
            if ends == "never started":
                await asyncio.Event().wait()    # as the SDK's does

    hosted = []

    def build_worker(_client, queue, _activities, *, host_workflow):
        hosted.append((queue, host_workflow, FakeWorker()))
        return hosted[-1][2]

    async def until():
        if ends == "crashed":
            raise RuntimeError("the claim loop crashed")
        if ends == "never started":
            await asyncio.Event().wait()

    monkeypatch.setattr(temporal_runtime, "build_worker", build_worker)
    run = run_workers(None, ["q.a", "q.a"], StageActivities("x"), until(), host_orchestrator=True)
    if ends != "stopped":
        with pytest.raises(RuntimeError, match=ends):
            asyncio.run(asyncio.wait_for(run, 10))
    else:
        asyncio.run(asyncio.wait_for(run, 10))
    assert [(queue, orchestrator) for queue, orchestrator, _ in hosted] == [
        ("q.a", False), ("q.orchestrator", True)]
    assert all(worker.stop.is_set() for *_, worker in hosted)
