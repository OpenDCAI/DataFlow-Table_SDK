"""Close a terminal single-task pilot's observed account reconciliation."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import runpy
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).parent))
from run_portfolio_selection import read, write, load, SCRIPTS


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--controller', type=Path, required=True)
    args = parser.parse_args()
    controller = args.controller.resolve()
    if not controller.is_relative_to(ROOT / 'runs') or (controller / 'pilot_accounting.json').exists():
        raise SystemExit('Owned terminal pilot with no existing final reconciliation required.')
    progress = read(controller / 'progress.json')
    if (progress['state'] != 'completed' or progress['workers_active']
            or progress['usage'].get('requests_inflight_or_unfinished')):
        raise SystemExit('Pilot still active; do not infer final spending.')
    lines = (controller / 'quota_checks.jsonl').read_text().splitlines()
    latest = json.loads(lines[-1])
    now = datetime.now(timezone.utc)
    remaining = 60 - (now - datetime.fromisoformat(latest['checked_utc'])).total_seconds()
    if remaining > 0:
        time.sleep(remaining)
    runpy.run_path(str(ROOT / 'config.local.py'))
    quota_api = load('provided_pilot_final_quota', SCRIPTS / 'run_spider2_module_paired.py')
    final = quota_api.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
    initial = progress['initial_gateway_quota']
    unchanged_grant = initial['total_granted'] == final['total_granted']
    value = {'checked_utc': datetime.now(timezone.utc).isoformat(), 'initial': initial, 'final': final,
        'requests_started': progress['usage']['requests_started'],
        'requests_completed': progress['usage']['requests_completed'], 'grant_unchanged': unchanged_grant,
        'observed_account_delta_usd': (initial['total_available'] - final['total_available']) / 500000 if unchanged_grant else None,
        'scope': 'Observed account movement while this single pilot ran; not a verified per-token invoice.'}
    write(controller / 'pilot_accounting.json', value)
    print(json.dumps({key: value[key] for key in ('requests_started', 'requests_completed', 'observed_account_delta_usd')}))
