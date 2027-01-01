"""The Temporal workflow + activity that make R1's per-capability dispatch
real (docs/ARCHITECTURE_ROADMAP.md). See `queues.py` for why the capability
taxonomy this dispatches by (`decl.queue`) needed no new design -- it was
already declared on every stage, unread until this module.

Kept deliberately free of any `publisher_stages`/`publisher_exec`/`publisher_
cache` import AT MODULE TOP LEVEL: this file defines `BuildWorkflow`, and
Temporal's default sandboxed workflow runner re-executes whatever a
workflow-defining module imports at load time, on every worker start, under
restrictions meant to catch non-determinism (real time, threads, unvetted
I/O). None of those packages need to run inside that sandbox -- only
`StageActivities.run_stage` (a plain activity, NOT sandboxed -- activities may do
real I/O) needs them, so it imports them lazily, inside its own function
body, exactly where `worker.py` already does `import stages` for the same
"registration side effect" reason.
"""

from __future__ import annotations

import asyncio
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Any, Coroutine

from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.worker import Worker

ORCHESTRATOR_TASK_QUEUE = "q.orchestrator"

# `ApplicationError.type` of a stage that refused or failed: its details carry
# what `StageError` held (kind, diagnostics, artifacts), so the build's record is
# the same as on the Postgres path. `worker_temporal._stage_failure` reads it.
STAGE_ERROR = "StageError"

# A credential never travels in a payload: Temporal stores every payload in its
# history, readable by anyone who can open its web page. The payload names the
# input, and the process that runs the stage reads the value from its own
# environment. Schema ID of the input -> environment variable.
CREDENTIAL_ENV = {"openrouter-credential/1": "OPENROUTER_API_KEY"}

# Stages in this process run one at a time, in a thread (StageActivities.run_stage).
_ONE_STAGE_AT_A_TIME = threading.Lock()


@dataclass
class StageActivityInput:
    stage_name: str
    build_id: str
    explicit_inputs: dict[str, Any]
    artifact_paths: dict[str, str]
    cas_root: str
    allow_stub_engines: bool = False
    # Names of the inputs to read from the environment (CREDENTIAL_ENV).
    credential_inputs: list[str] = field(default_factory=list)


@dataclass
class StageActivityOutput:
    new_artifact_paths: dict[str, str]
    cache_hit: bool
    metrics: dict[str, float]
    artifacts: list[dict[str, Any]]
    # Diagnostic.to_dict() of each warning: the same wire form worker.py
    # stores in build_stages.diagnostics.
    warnings: list[dict[str, Any]] = field(default_factory=list)


class StageActivities:
    """The stage activity, holding what its process knows and history must not."""

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url

    @activity.defn(name="run_stage_activity")
    async def run_stage(self, payload: StageActivityInput) -> StageActivityOutput:
        """Runs exactly one stage -- what a `BuildWorkflow` step becomes on the
        wire. Registered only on the task queue(s) `worker_temporal.py` was
        started to host; Temporal's own queue routing is what makes a
        q.composition stage never land on a process polling only q.prepress --
        this function does not choose its queue, `BuildWorkflow.run` does (from
        `decl.queue`, via `workflow.execute_activity(..., task_queue=...)`).

        Plain, non-sandboxed activity code -- unlike the workflow, this may (and
        does) perform real I/O: opening the CAS, hitting Postgres for the cache
        index, running the actual stage function.
        """
        import stages  # noqa: F401 -- registration side effect, same as worker.py
        from publisher_cache import PostgresCacheStore
        from publisher_exec import run_single_stage
        from publisher_stages import ErrorKind, StageError, get_registry

        registry = get_registry()
        decl = registry.get(payload.stage_name)
        if decl is None:
            raise ValueError(f"activity asked to run unknown stage '{payload.stage_name}'")

        resolved: dict[str, Any] = dict(payload.explicit_inputs)
        for param_name, schema_id in decl.inputs.items():
            if param_name in resolved:
                continue
            if schema_id in payload.artifact_paths:
                resolved[param_name] = payload.artifact_paths[schema_id]

        cache_store = PostgresCacheStore(self._database_url)
        try:
            for param_name in payload.credential_inputs:
                variable = CREDENTIAL_ENV[decl.inputs[param_name]]
                value = os.environ.get(variable)
                if not value:
                    raise StageError(
                        kind=ErrorKind.INFRA,
                        message=f"stage '{payload.stage_name}' needs {variable}, which is not set "
                                "in the environment of the process that runs it",
                    )
                resolved[param_name] = value

            # A stage is blocking code. On the event loop it would stall everything
            # sharing it: the claim loop's lease renewal and progress polling
            # (worker_temporal hosts both in one process). One at a time, as the
            # loop made it, because stages were never written to overlap.
            def run():
                with _ONE_STAGE_AT_A_TIME:
                    return run_single_stage(
                        payload.stage_name, registry,
                        build_id=payload.build_id,
                        resolved_inputs=resolved,
                        cas_root=payload.cas_root,
                        cache_store=cache_store,
                        allow_stub_engines=payload.allow_stub_engines,
                    )
            result, new_paths = await asyncio.to_thread(run)
        except StageError as e:
            # Temporal would flatten this to its class name and message, and retry it
            # without end: the kind, the diagnostics and a gate's verdict (preflight's
            # report) are what the build's record needs, and the stage is
            # deterministic, so there is nothing to retry.
            raise ApplicationError(
                e.message,
                {"kind": e.kind.value,
                 "diagnostics": [d.to_dict() for d in e.diagnostics],
                 "artifacts": [{"kind": a.kind, "hash": a.hash, "media_type": a.media_type, "size": a.size}
                               for a in e.artifacts]},
                type=STAGE_ERROR, non_retryable=True,
            ) from e
        return StageActivityOutput(
            new_artifact_paths=new_paths,
            cache_hit=result.cache_hit,
            metrics=dict(result.metrics),
            artifacts=[
                {"kind": a.kind, "hash": a.hash, "media_type": a.media_type, "size": a.size}
                for a in result.artifacts
            ],
            warnings=[w.to_dict() for w in result.warnings],
        )


@dataclass
class BuildWorkflowInput:
    build_id: str
    order: list[str]
    initial_inputs: dict[str, dict[str, Any]]
    cas_root: str
    # decl.queue for every stage in `order`, computed by the caller
    # (worker_temporal.py, from the same FrozenRegistry it built the plan
    # from) rather than re-derived in here -- see this module's docstring on
    # why workflow code stays out of the publisher_stages import graph.
    queue_by_stage: dict[str, str] = field(default_factory=dict)
    # decl.timeout_s for every stage in `order`, from the same registry. A flat
    # 900 s here killed finish-gs (FINISH_TIMEOUT_S) and paginate (2400 s) on a
    # real book; each stage's own declaration is the one deadline.
    timeout_by_stage: dict[str, int] = field(default_factory=dict)
    # Stage -> names of its inputs that are credentials (CREDENTIAL_ENV).
    credentials_by_stage: dict[str, list[str]] = field(default_factory=dict)


# Temporal's own start-to-close is the stage's deadline plus this, so the
# executor's deadline middleware fires first and reports a TIMEOUT StageError.
ACTIVITY_TIMEOUT_MARGIN_S = 60


@workflow.defn
class BuildWorkflow:
    """The R1 replacement for `publisher_exec.run()`'s in-process loop: same
    ordered plan, same artifact-path threading between stages, but each
    stage dispatched as an activity on ITS OWN declared queue instead of
    called directly in this one process.

    Deterministic by construction: every decision this loop makes (which
    stage is next, what its inputs are) comes from `order` (fixed at
    workflow start) and `execute_activity` results (recorded in Temporal's
    event history and replayed identically on any retry/rehydration) --
    never a clock read, a random draw, or a registry re-lookup that could
    disagree between the original run and a later replay.
    """

    def __init__(self) -> None:
        self._results: dict[str, StageActivityOutput] = {}

    @workflow.query
    def completed(self) -> dict[str, StageActivityOutput]:
        """The stages finished so far, so the caller can record each as it
        completes instead of all at the end (live progress on the SSE feed)."""
        return self._results

    @workflow.run
    async def run(self, input: BuildWorkflowInput) -> dict[str, StageActivityOutput]:
        artifact_paths: dict[str, str] = {}
        results = self._results
        for stage_name in input.order:
            payload = StageActivityInput(
                stage_name=stage_name,
                build_id=input.build_id,
                explicit_inputs=input.initial_inputs.get(stage_name, {}),
                artifact_paths=dict(artifact_paths),
                cas_root=input.cas_root,
                credential_inputs=input.credentials_by_stage.get(stage_name, []),
            )
            queue = input.queue_by_stage.get(stage_name, "q.default")
            try:
                output: StageActivityOutput = await workflow.execute_activity_method(
                    StageActivities.run_stage,
                    payload,
                    task_queue=queue,
                    start_to_close_timeout=timedelta(
                        seconds=input.timeout_by_stage[stage_name] + ACTIVITY_TIMEOUT_MARGIN_S),
                    # Temporal's default retries without end: a stage that crashes
                    # every time would hold its build at `running` forever.
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            except ActivityError as e:
                cause = e.cause
                if not (isinstance(cause, ApplicationError) and cause.type == STAGE_ERROR):
                    raise
                # Name the stage and hand back what finished before it: the
                # caller records stages only from a workflow's result, which a
                # failed workflow does not have.
                raise ApplicationError(
                    cause.message,
                    {**cause.details[0], "stage": stage_name,
                     "completed": {k: asdict(v) for k, v in results.items()}},
                    type=STAGE_ERROR, non_retryable=True,
                ) from e
            results[stage_name] = output
            artifact_paths.update(output.new_artifact_paths)
        return results


def build_worker(client: Client, task_queue: str, activities: StageActivities, *,
                 host_workflow: bool) -> Worker:
    """One Temporal `Worker` polling exactly ONE task queue. `worker_temporal.py`
    starts one of these per queue it was configured to host (`PUBLISHER_
    TEMPORAL_QUEUES`) -- this IS the per-capability pool: point one set of
    replicas at `task_queue="q.composition"` and another at
    `task_queue="q.prepress"`, and each scales independently of the other,
    which `worker.py`'s single-process-runs-every-stage model cannot do.

    `host_workflow=True` also registers `BuildWorkflow` on this worker --
    exactly one queue needs it (`ORCHESTRATOR_TASK_QUEUE`); every stage
    queue hosts activities only, never the workflow.
    """
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[BuildWorkflow] if host_workflow else [],
        activities=[activities.run_stage],
    )


async def run_workers(
    client: Client, task_queues: list[str], activities: StageActivities,
    until: Coroutine[Any, Any, Any], *, host_orchestrator: bool
) -> None:
    """Runs one `Worker` per queue in `task_queues` (plus
    `ORCHESTRATOR_TASK_QUEUE` if `host_orchestrator`) until `until` returns,
    then shuts them down. An error in either is raised."""
    queues = list(dict.fromkeys(task_queues))  # de-dup, preserve order
    if host_orchestrator and ORCHESTRATOR_TASK_QUEUE not in queues:
        queues.append(ORCHESTRATOR_TASK_QUEUE)
    workers = [
        build_worker(client, q, activities, host_workflow=(q == ORCHESTRATOR_TASK_QUEUE))
        for q in queues
    ]
    running = [asyncio.create_task(w.run()) for w in workers]
    done, _ = await asyncio.wait([asyncio.create_task(until), *running],
                                 return_when=asyncio.FIRST_COMPLETED)
    # Not by cancelling run(): that can cancel the shutdown too, and the process
    # then hung until it was killed. Wait for run(), not shutdown(), which never
    # returns for a worker that failed to start.
    stopping = [asyncio.create_task(w.shutdown()) for w in workers]
    await asyncio.wait(running)
    for task in stopping:
        task.cancel()
    for task in done:
        task.result()


__all__ = [
    "ORCHESTRATOR_TASK_QUEUE",
    "STAGE_ERROR",
    "StageActivityInput",
    "StageActivityOutput",
    "CREDENTIAL_ENV",
    "StageActivities",
    "BuildWorkflowInput",
    "BuildWorkflow",
    "build_worker",
    "run_workers",
]
