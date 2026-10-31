"""Archive the verified harness and read settled account availability once; no model API."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import time

from worker import load
from extraction.bird_sql.data import sha256


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'runs/upgrade_bird_sql_20261029_r1'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def main():
    closed = read(OUTPUT / 'closed.json')
    if not closed.get('complete') or closed.get('stop_reason'):
        raise ValueError('Only finalize a closed complete run.')
    if (OUTPUT / 'final_account_snapshot.json').exists():
        raise ValueError('Final account read already recorded; do not repeatedly poll.')
    plan = read(OUTPUT / 'manifest.json')
    for relative, digest in plan['harness_sha256'].items():
        source, destination = ROOT / relative, OUTPUT / 'frozen-harness' / relative
        if sha256(source) != digest:
            raise ValueError('Harness changed before archival.')
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists() and sha256(destination) != digest:
            raise ValueError('Archive mismatch; do not overwrite.')
        if not destination.exists():
            shutil.copy2(source, destination)
    checked = datetime.fromisoformat(read(OUTPUT / 'last_quota.json')['checked_utc'])
    age = (datetime.now(timezone.utc) - checked).total_seconds()
    if age < 122:
        time.sleep(122 - age)
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    quota = load('final_upgrade_quota', ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py')
    initial = read(Path(plan['shared_initial_quota_path']))
    try:
        current = quota.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
        final = {'quota': current, 'observed_shared_delta_usd':
                 (initial['total_available'] - current['total_available']) / 500000,
                 'observed_remaining_usd': current['total_available'] / 500000,
                 'provider_invoice': False, 'actual_model_calls': 0}
    except Exception as error:
        final = {'account_read_failed': True, 'error_type': type(error).__name__,
                 'http_status': getattr(getattr(error, 'response', None), 'status_code', None),
                 'retry': False, 'actual_model_calls': 0}
    final['checked_utc'] = datetime.now(timezone.utc).isoformat()
    (OUTPUT / 'final_account_snapshot.json').write_text(json.dumps(final, indent=2), encoding='utf-8')
    print(json.dumps(final))


if __name__ == '__main__':
    main()
