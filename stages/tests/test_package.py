"""The build report is a function of its inputs: a cached one is served to other builds."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from publisher_stages import StageCtx
from stages.package_stage import package


def test_two_builds_of_the_same_inputs_share_one_report(tmp_path):
    """DH42: it held the id of the build that first made it."""
    report = tmp_path / "preflight.json"
    report.write_text(json.dumps({"status": "pass", "summary": {}}), encoding="utf-8")

    def build(build_id: str) -> str:
        ctx = StageCtx(build_id=build_id, deterministic_seed="s", deadline=datetime.now(timezone.utc),
                       memory_budget_mb=64, work_dir=str(tmp_path), cas_root=str(tmp_path / "cas"))
        return package(ctx, preflight_report=str(report)).artifacts[0].hash

    assert build("bld-one") == build("bld-two")
