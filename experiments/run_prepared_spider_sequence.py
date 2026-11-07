"""Run explicitly prepared same-model continuations once; never retry trials."""

import argparse
from pathlib import Path
import subprocess
import sys

import run_claude_our_formal as formal


def closed_sweep(root):
    parent = formal.read(root / 'progress.json')
    progress = formal.read(root / 'spider/progress.json')
    return (parent['state'] == 'controllers_closed'
            and parent.get('children', {}).get('spider', {}).get('exit_code') == 0
            and progress['state'] == 'completed' and not progress.get('circuit_breaker')
            and bool(progress.get('jobs'))
            and all(job['state'] in {'completed', 'preflight_blocked', 'resource_blocked', 'runtime_blocked'}
                    for job in progress['jobs']))


def run(roots, status):
    for root in roots:
        plan = formal.read(root / 'manifest.json')
        if (plan['model'] != 'gpt-5.6-terra' or plan['active_benchmarks'] != ['spider']
                or formal.read(root / 'progress.json')['state'] != 'prepared'
                or plan['shared_model_steps_per_task'] != 20):
            raise ValueError('Only the explicitly prepared frozen GPT Spider sequence is allowed.')
    for root in roots:
        formal.write(status, dict(state='running', root=str(root), updated_utc=formal.now()))
        result = subprocess.run([sys.executable, str(formal.ROOT / 'experiments/resume_spider_formal.py'),
                                 '--output', str(root)], cwd=formal.ROOT, check=False)
        if result.returncode or not closed_sweep(root):
            formal.write(status, dict(state='needs_review', root=str(root), exit_code=result.returncode,
                                      updated_utc=formal.now(), automatic_retry=False))
            return
    formal.write(status, dict(state='completed', updated_utc=formal.now(), automatic_retry=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--roots', nargs='+', type=Path, required=True)
    parser.add_argument('--status', type=Path, required=True)
    args = parser.parse_args()
    run([p.resolve() for p in args.roots], args.status.resolve())
