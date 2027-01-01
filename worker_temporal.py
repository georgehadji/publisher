#!/usr/bin/env python3
"""
R1 orchestration path -- Temporal-backed alternative to worker.py's
in-process DagExecutor.run(), for docs/ARCHITECTURE_ROADMAP.md R1's stated
gap: per-capability worker pools that scale independently.

ADDITIVE, OPT-IN, FLAG-GATED. Nothing here changes worker.py's behavior, and
worker.py does not import this module. The default `docker compose up -d`
still starts the Postgres/in-process path unchanged. This path starts only
via `docker compose --profile temporal up -d` (docker-compose.yml).

Reuses worker.py's Postgres claim/lease/record functions directly (imported,
not duplicated) so the two paths cannot drift on lease semantics, error
recording, or the terminal-`package`-stage hard-gate check. What differs is
ONLY how a claimed build's stages are executed: instead of one process
running `publisher_exec.run()` in-order in-place, `_run_build_via_temporal`
starts a `BuildWorkflow` that dispatches each stage as an activity on that
stage's OWN capability queue (`decl.queue` -- see `platform/orchestration`'s
own docstring for the finding that this queue taxonomy already existed,
declared on every stage, unread until now), so a separate process --
potentially a separate host -- can host just `q.composition`'s workers and
scale independently of `q.prepress`'s.

PUBLISHER_TEMPORAL_ROLE selects what this process does:
  all (default)  -- runs the claim loop AND hosts every discovered queue's
                     activities AND the orchestrator queue. One container
                     that completes a whole build alone -- the
                     lowest-friction way to try this path.
  orchestrator   -- runs the claim loop and hosts q.orchestrator, plus
                     whatever PUBLISHER_TEMPORAL_QUEUES additionally lists
                     (default: none -- a pure dispatcher).
  worker         -- hosts ONLY the queues in PUBLISHER_TEMPORAL_QUEUES
                     (required, comma-separated). No claim loop, no
                     workflow. THIS is the per-capability pool: run N of
                     these with different queue sets, scaled independently.

KNOWN, DOCUMENTED FIRST-CUT GAPS (not hidden):
- Per-stage build_stages/artifacts rows are recorded by polling the workflow's
  `completed` query every PROGRESS_POLL_S (5 s), not the moment a stage ends,
  so GET /v1/builds/:id/events (SSE) trails a Temporal-path build by up to that.
  A stage's duration is recorded as 0 (the workflow does not time it).
- A failure that is not a StageError (a crash, a lost worker) is recorded
  as error_kind='INTERNAL'. A StageError keeps its kind, its diagnostics and a
  gate's verdict: the activity raises it as an ApplicationError carrying them
  (`temporal_runtime.STAGE_ERROR`), and `_stage_failure` reads them back.
The first gap does not affect correctness of the build itself or of queue
routing -- it is about how much detail this path surfaces back to Postgres/the
API while the build is in flight.

WHAT IS NOT A GAP: build lease renewal. `_run_build_via_temporal` polls the
workflow handle with a bounded timeout in a loop specifically so it can call
`worker._renew_lease` periodically WHILE a long build is still running --
without this, a build that runs longer than PUBLISHER_WORKER_LEASE_SECONDS
(600s default) would have its lease expire mid-flight and get reclaimed by
another worker (Temporal-path or Postgres-path) while the original workflow
was still genuinely in progress, which is exactly the double-processing
`FOR UPDATE SKIP LOCKED` + leasing exists to prevent.
"""

from __future__ import annotations

import asyncio
import os
import random
import signal
import sys
import time
from pathlib import Path

import psycopg2
import psycopg2.extras

REPO_ROOT = Path(__file__).resolve().parent
for sub in ("platform/stages/py", "platform/cas/py", "platform/cache/py",
            "platform/exec/py", "platform/orchestration/py"):
    sys.path.insert(0, str(REPO_ROOT / sub))

import stages  # noqa: F401 -- registration side effect
import worker  # reuse claim/lease/record/fail helpers -- see module docstring
from publisher_exec import plan
from publisher_stages import Diagnostic, ErrorKind, StageError, build_registry
from publisher_orchestration import discover_queues, ORCHESTRATOR_TASK_QUEUE
from publisher_orchestration.temporal_runtime import (
    CREDENTIAL_ENV, STAGE_ERROR, BuildWorkflow, BuildWorkflowInput, StageActivities,
    StageActivityOutput, run_workers)
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import ApplicationError

# Same env-parsed flag worker.py's own module scope reads -- both entry
# points must agree on whether idml is registered, since they may run
# against the SAME registry-derived queue set in a mixed deployment.
stages.import_idml_if_requested(
    os.environ.get("PUBLISHER_EMIT_IDML", "").strip().lower() in ("1", "true", "yes")
)

TEMPORAL_ADDRESS = os.environ.get("PUBLISHER_TEMPORAL_ADDRESS", "temporal:7233")
TEMPORAL_NAMESPACE = os.environ.get("PUBLISHER_TEMPORAL_NAMESPACE", "default")
# How often a running build's finished stages are recorded (and, every
# worker.LEASE_RENEW_S, its lease renewed).
PROGRESS_POLL_S = float(os.environ.get("PUBLISHER_TEMPORAL_PROGRESS_POLL_S", "5"))

ROLE = os.environ.get("PUBLISHER_TEMPORAL_ROLE", "all").strip().lower()
_QUEUES_ENV = os.environ.get("PUBLISHER_TEMPORAL_QUEUES", "").strip()

# How often to poll the in-flight workflow's handle so a long build renews its
# Postgres lease: worker.LEASE_RENEW_S, the plain worker's heartbeat interval.


def _queues_from_env() -> list[str]:
    return [q.strip() for q in _QUEUES_ENV.split(",") if q.strip()]


def _stage_failure(exc: BaseException) -> dict | None:
    """What a refusing stage's `ApplicationError` carried (`publisher_orchestration.
    temporal_runtime.StageActivities.run_stage`), with its stage name, message and the
    outputs of the stages before it; None for any other failure."""
    while exc is not None:
        if isinstance(exc, ApplicationError) and exc.type == STAGE_ERROR and exc.details:
            return {**exc.details[0], "message": exc.message}
        exc = exc.__cause__
    return None


def _record_outputs(conn, lease: worker.Lease, tenant_id: str, registry, order: list[str], results: dict,
                    recorded: set[str] | None = None) -> None:
    """Record each finished stage not yet in `recorded` (and add it there)."""
    recorded = set() if recorded is None else recorded
    for stage_name in order:
        output = results.get(stage_name)
        if output is None or stage_name in recorded:
            continue
        recorded.add(stage_name)
        decl = registry.get(stage_name)
        with conn:
            worker._renew_lease(conn, lease)
            worker._record_stage(
                conn, lease.build_id, tenant_id, stage_name, decl.version,
                "completed", output.cache_hit, 0, output.metrics,
                [Diagnostic.from_dict(w) for w in output.warnings],
            )
            for art in output.artifacts:
                worker._record_artifact(
                    conn, lease.build_id, tenant_id, art["kind"],
                    decl.outputs.get(art["kind"], ""), art["hash"],
                    art["media_type"], art["size"],
                )


def _record_failure(conn, lease: worker.Lease, tenant_id: str, registry, order: list[str], failure: dict,
                    recorded: set[str] | None = None) -> None:
    _record_outputs(conn, lease, tenant_id, registry, order,
                    {k: StageActivityOutput(**v) for k, v in failure["completed"].items()}, recorded)
    decl = registry.get(failure["stage"])
    with conn:
        worker._renew_lease(conn, lease)
        worker._record_stage(
            conn, lease.build_id, tenant_id, failure["stage"], decl.version, "failed", False, 0,
            {"error_kind": failure["kind"], "error": failure["message"]},
            [Diagnostic.from_dict(d) for d in failure["diagnostics"]],
        )
        for art in failure["artifacts"]:
            worker._record_artifact(conn, lease.build_id, tenant_id, art["kind"],
                                    decl.outputs.get(art["kind"], ""), art["hash"],
                                    art["media_type"], art["size"])


async def _record_progress(conn, lease: worker.Lease, tenant_id: str, registry, order: list[str], handle,
                           recorded: set[str]) -> None:
    """Record the stages the running workflow has finished since the last look,
    so the SSE feed and GET /v1/builds/:id follow the build. Best effort: a
    query that fails (the workflow is between tasks, the server is busy) only
    means the next poll, or the end of the build, records them."""
    try:
        done = await handle.query(BuildWorkflow.completed)
    except Exception as e:
        worker._log_info("progress query failed", error=f"{type(e).__name__}: {e}")
        return
    _record_outputs(conn, lease, tenant_id, registry, order, done, recorded)


def _workflow_input(build_id: str, registry, order: list[str], initial_inputs: dict) -> BuildWorkflowInput:
    """What Temporal stores in its history, so it names credentials and never
    holds one (CREDENTIAL_ENV)."""
    credentials = {
        stage: [name for name in inputs if registry.get(stage).inputs.get(name) in CREDENTIAL_ENV]
        for stage, inputs in initial_inputs.items() if stage in order
    }
    return BuildWorkflowInput(
        build_id=build_id,
        order=list(order),
        initial_inputs={stage: {name: value for name, value in initial_inputs[stage].items() if name not in names}
                        for stage, names in credentials.items()},
        credentials_by_stage=credentials,
        cas_root=str(worker.CAS_ROOT),
        queue_by_stage={name: registry.get(name).queue for name in order},
        timeout_by_stage={name: registry.get(name).timeout_s for name in order},
    )


async def _run_build_via_temporal(conn, build: dict, client: Client) -> None:
    """Raises worker.LeaseLost once another worker has claimed the build. The
    workflow is left running: its new owner attaches to it."""
    build_id = build["id"]
    lease = worker.Lease(build_id, build["attempt"])
    tenant_id = build["tenant_id"]
    worker._CURRENT_BUILD.clear()
    worker._CURRENT_BUILD["build_id"] = build_id
    if build.get("correlation_id"):
        worker._CURRENT_BUILD["correlation_id"] = build["correlation_id"]

    registry = build_registry(worker._registry_config_from_env())
    try:
        initial_inputs = worker._initial_inputs_for(conn, build, registry)
    except StageError as e:
        worker._fail(conn, lease, e.kind.value, e.message)
        return

    execution_plan = plan(registry, initial_inputs)
    # Same hard-gate check worker.run_build makes post-hoc -- doing it before
    # ever starting a workflow is strictly cheaper and just as correct.
    if "package" not in execution_plan.order:
        worker._fail(
            conn, lease, ErrorKind.ENGINE_BUG.value,
            f"terminal stage 'package' did not appear in the execution plan "
            f"({len(execution_plan.order)} stages planned) -- refusing to "
            "run without a preflight verdict and package report",
        )
        return

    handle = await client.start_workflow(
        BuildWorkflow.run, _workflow_input(build_id, registry, execution_plan.order, initial_inputs),
        id=f"build-{build_id}", task_queue=ORCHESTRATOR_TASK_QUEUE,
        # A build reclaimed after this process restarted may still be running.
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )

    recorded: set[str] = set()
    last_renewal = time.monotonic()
    try:
        while True:
            try:
                results = await asyncio.wait_for(
                    asyncio.shield(handle.result()), timeout=PROGRESS_POLL_S,
                )
                break
            except asyncio.TimeoutError:
                if time.monotonic() - last_renewal >= worker.LEASE_RENEW_S:
                    with conn:
                        worker._renew_lease(conn, lease)
                    last_renewal = time.monotonic()
                await _record_progress(conn, lease, tenant_id, registry, execution_plan.order,
                                       handle, recorded)
    except worker.LeaseLost:
        raise
    except Exception as e:
        failure = _stage_failure(e)
        if failure is None:
            worker._fail(conn, lease, worker.INTERNAL, f"{type(e).__name__}: {e}")
            worker._log_info("build failed via temporal workflow", error=str(e))
            return
        # A stage refused or failed: record what the Postgres path does -- the
        # stages that finished, a failed row for this one with its diagnostics,
        # and a gate's verdict (preflight's report) -- then the build's own kind.
        _record_failure(conn, lease, tenant_id, registry, execution_plan.order, failure, recorded)
        worker._fail(conn, lease, failure["kind"], failure["message"])
        worker._log_info("build failed", error_kind=failure["kind"], error=failure["message"])
        return

    _record_outputs(conn, lease, tenant_id, registry, execution_plan.order, results, recorded)

    worker._complete(conn, lease)
    worker._log_info("build completed via temporal", stages=len(results))


async def _claim_loop(client: Client) -> int:
    """Same shape as worker.py's `main()` poll loop, reusing its claim/fail
    helpers directly -- only the "how a claimed build actually runs" step
    differs (`_run_build_via_temporal` instead of `worker.run_build`)."""
    dsn = worker._dsn()
    while True:
        if worker._stop_requested:
            worker._log_info("SIGTERM received -- exiting cleanly, no new claims")
            return 0
        try:
            conn = psycopg2.connect(dsn)
        except psycopg2.OperationalError as e:
            worker._log_info("database unavailable, retrying", error=str(e))
            await asyncio.sleep(worker.POLL_INTERVAL_S)
            continue
        try:
            build = worker._claim_build(conn)
            if build is not None:
                with conn.cursor() as cur:
                    cur.execute("SELECT set_config('app.tenant_id', %s, false)", (build["tenant_id"],))
                conn.commit()
                await _run_build_via_temporal(conn, build, client)
                continue
        except worker.LeaseLost as e:
            worker._log_info("another worker took over the build, leaving it", lease=str(e))
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
            worker._log_info("lost the database mid-poll, reconnecting", error=str(e))
        finally:
            worker._CURRENT_BUILD.clear()
            conn.close()
        if worker._stop_requested:
            worker._log_info("SIGTERM received after build -- exiting cleanly")
            return 0
        await asyncio.sleep(worker.POLL_INTERVAL_S * (0.5 + random.random()))


async def _until_stopped() -> None:
    while not worker._stop_requested:
        await asyncio.sleep(1)


async def main() -> int:
    signal.signal(signal.SIGTERM, worker._handle_sigterm)
    worker._log_info(
        "starting worker_temporal", role=ROLE,
        address=TEMPORAL_ADDRESS, namespace=TEMPORAL_NAMESPACE,
    )

    if ROLE not in ("all", "orchestrator", "worker"):
        raise RuntimeError(
            f"PUBLISHER_TEMPORAL_ROLE={ROLE!r} is not one of all|orchestrator|worker"
        )
    if ROLE == "all":
        queues = list(discover_queues(build_registry(worker._registry_config_from_env())))
    else:
        queues = _queues_from_env()
    if ROLE == "worker" and not queues:
        raise RuntimeError(
            "PUBLISHER_TEMPORAL_ROLE=worker requires PUBLISHER_TEMPORAL_QUEUES "
            "(comma-separated, e.g. 'q.composition,q.render.html')"
        )

    activities = StageActivities(worker._dsn())
    client = await Client.connect(TEMPORAL_ADDRESS, namespace=TEMPORAL_NAMESPACE)
    await run_workers(
        client, queues, activities,
        _until_stopped() if ROLE == "worker" else _claim_loop(client),
        host_orchestrator=ROLE != "worker",
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
