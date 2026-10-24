"""Monitor: periodic health checks on an active batch run.

Checks for each system:
- progress (records done / total) and stall detection (no new records in N min)
- infra-retry storms (>30% of finished tasks retried)
- empty-prediction storms (>50% of finished tasks produced no file)

Writes runs/<run_id>/monitor.json after every pass. Designed to run forever
(`python -m dataspace_pipeline.monitor <run_root> <total_tasks>`), typically
alongside the batch via the run_eval.py `watch` command.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

STALL_MIN = 40
RETRY_STORM_RATIO = 0.3
EMPTY_STORM_RATIO = 0.5


def scan_system(system_dir: Path, total: int) -> dict:
    records_dir = system_dir / "records"
    records = sorted(records_dir.glob("*.json")) if records_dir.is_dir() else []
    finished = len(records)
    ok = 0
    retried = 0
    infra_exhausted = 0
    if finished:
        for rec in records:
            try:
                data = json.loads(rec.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            ok += 1 if data.get("ok") else 0
            r = data.get("infra_retries") or 0
            retried += 1 if r > 0 else 0
            infra_exhausted += 1 if "infra exhausted" in str(data.get("error") or "") else 0
    newest_mtime = max((r.stat().st_mtime for r in records), default=0.0)
    alerts: list[str] = []
    if finished and finished < total and newest_mtime:
        idle_min = (time.time() - newest_mtime) / 60
        if idle_min > STALL_MIN:
            alerts.append(f"stalled: no new record for {idle_min:.0f}min ({finished}/{total})")
    if finished >= 10 and retried / finished > RETRY_STORM_RATIO:
        alerts.append(f"infra-retry storm: {retried}/{finished} tasks retried")
    if finished >= 10 and (finished - ok) / finished > EMPTY_STORM_RATIO:
        alerts.append(f"empty-prediction storm: {finished - ok}/{finished} produced no file")
    if infra_exhausted:
        alerts.append(f"{infra_exhausted} tasks exhausted infra retries")
    return {
        "finished": finished,
        "total": total,
        "ok": ok,
        "retried": retried,
        "progress_pct": round(100 * finished / max(1, total), 1),
        "alerts": alerts,
    }


def monitor_loop(run_root: Path, totals: dict[str, int], interval_sec: int = 300) -> None:
    while True:
        snapshot = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "systems": {}}
        for system, total in totals.items():
            snapshot["systems"][system] = scan_system(run_root / system, total)
        path = run_root / "monitor.json"
        path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        line = json.dumps(snapshot, ensure_ascii=False)
        print(f"[monitor] {line}", flush=True)
        time.sleep(interval_sec)
