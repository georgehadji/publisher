"""
A stage is blocking code, and `worker_temporal` runs the claim loop (lease
renewal, live progress polling) on the same event loop as the stage activities.
`run_stage_activity` must not hold that loop while a stage runs.

No Temporal server: the activity is a plain coroutine, called directly with a
stand-in for `run_single_stage` that blocks.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import stages  # noqa: F401 -- registers the stages
from publisher_orchestration.temporal_runtime import StageActivityInput, run_stage_activity
from publisher_stages import get_registry


def test_the_loop_keeps_running_while_a_stage_blocks(monkeypatch):
    import publisher_cache
    import publisher_exec

    def blocking_stage(*_a, **_k):
        time.sleep(0.6)
        return SimpleNamespace(cache_hit=False, metrics={}, artifacts=[], warnings=[]), {}

    monkeypatch.setattr(publisher_exec, "run_single_stage", blocking_stage)
    monkeypatch.setattr(publisher_cache, "PostgresCacheStore", lambda _url: object())
    stage = get_registry().names()[0]
    payload = StageActivityInput(stage_name=stage, build_id="b", cas_root="/x", database_url="x",
                                 artifact_paths={}, explicit_inputs={}, allow_stub_engines=False)

    async def scenario() -> int:
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.05)
                ticks += 1

        task = asyncio.create_task(ticker())
        await run_stage_activity(payload)
        task.cancel()
        return ticks

    # On the loop, the stage would block it for the full 0.6 s: no ticks at all.
    assert asyncio.run(scenario()) >= 5
