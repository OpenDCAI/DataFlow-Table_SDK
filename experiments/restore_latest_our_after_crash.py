"""Recover the same R2 from immutable task evidence, never overwrite damaged files."""

import argparse
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys

import audit_claude_our_formal as auditor
import run_claude_our_formal as formal
import run_latest_our_claude_repeats as repeats
from eval_quota import spent_usd


def stopped():
    command = "@(Get-CimInstance Win32_Process | Where-Object {$_.Name -eq 'python.exe' -and $_.CommandLine -match 'latest_our_claude_repeats_20261105' -and $_.CommandLine -notmatch 'restore_latest_our_after_crash.py'}).Count"
    count = subprocess.check_output(['powershell.exe', '-NoProfile', '-Command', command], text=True)
    if int(count.strip()) != 0:
        raise ValueError('An old evaluation process is still alive; no recovery admission.')


def classify_summary(data):
    return (not data.get('unknown_usage') and not data.get('errors')
            and data['record'].get('error_class') != 'infra_failure'
            and not data['score'].get('scorer_error')
            and not any(row.get('error') for row in data['score'].get('rows', [])))


def prepare(campaign, output, kind=None):
    stopped()
    if output.exists():
        raise ValueError('Fresh recovery directory required.')
    origin = campaign / 'replicate-02'
    last = campaign / 'replicate-02-bird-recovery01'
    campaign_plan = formal.read(campaign / 'campaign.json')
    expected = campaign_plan['product_fingerprint']
    current = repeats.source_fingerprint(formal.ROOT / 'src')
    if any(current.get(k) != v for k, v in expected.items()):
        raise ValueError('Frozen product changed.')
    allowed = {'experiments/run_claude_our_formal.py',
               'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py'}
    changes = {}
    for name, digest in formal.read(origin / 'runtime_lock.json').items():
        actual = formal.digest(formal.ROOT / name)
        if actual != digest:
            if name not in allowed:
                raise ValueError('Unexpected runtime change: ' + name)
            changes[name] = {'before': digest, 'after': actual}
    old_spider = formal.read(origin / 'spider/progress.json')
    jobs, evidence = [], {}
    for old in old_spider['jobs']:
        job = dict(old)
        summary = origin / 'spider' / job['id'] / 'trial/summary.json'
        if summary.exists():
            data = formal.read(summary)
            if data['record']['task_id'] != job['task_id']:
                raise ValueError('Task summary identity changed.')
            evidence[str(summary)] = formal.digest(summary)
            job.update(state='completed', quality_valid=classify_summary(data),
                score=data['score']['correct'], submitted=data['score']['submitted'],
                error_class=data['record'].get('error_class'),
                scorer_error=bool(data['score'].get('scorer_error') or
                    any(r.get('error') for r in data['score'].get('rows', []))))
        elif job['state'] != 'preflight_blocked':
            job.update(state='interrupted_unscored', quality_valid=False)
        jobs.append(job)
    spider_state = {**old_spider, 'state': 'crash_reconstructed', 'jobs': jobs,
                    'workers_active': 0, 'reconstructed_from_task_summaries': True}
    overrides = {}
    for path, value in ((origin / 'progress.json', {'state': 'controllers_closed',
        'closure_basis': 'all_old_processes_verified_absent_after_host_resource_failure'}),
        (origin / 'spider/progress.json', spider_state)):
        overrides[str(path.resolve())] = {'original_sha256': formal.digest(path), 'value': value}
    formal.common.credentials()
    quota = formal.query_quota()
    spent = spent_usd(campaign_plan['opening_quota'], quota)
    if spent >= campaign_plan['observed_stop_usd'] or quota['total_available'] <= 15000000:
        raise ValueError('Campaign budget or fresh-run reserve prevents dispatch.')
    plan = formal.prepare(output)
    bird = formal.read(output / 'bird/runtime.json')
    bird.update(service_ports=[10400, 10500, 10600, 10700],
                simulator_service_ports=[10401, 10501, 10601, 10701],
                continuation_startup_gate=True,
                observed_stop_usd=campaign_plan['observed_stop_usd'] - spent)
    formal.write(output / 'bird/runtime.json', bird)
    retained, infra, raw_extras = {}, {}, []
    for segment in (origin, last):
        rows = auditor.events(segment / 'bird/records.jsonl', [])
        journal_keys = {(row['task_id'], row['attempt']) for row in rows}
        for folder in (segment / 'bird/trials/current').glob('*/attempt-*'):
            task, attempt = folder.parent.name, int(folder.name.split('-')[-1])
            if (task, attempt) not in journal_keys:
                file = folder / 'record.json'
                record = formal.read(file) if file.exists() else {
                    'task_id': task, 'error_class': 'infra_failure',
                    'error': 'Local resource interruption; final scoring unavailable.'}
                row = {'arm': 'current', 'task_id': task, 'attempt': attempt,
                       'record': record, 'output': str(folder), 'crash_reconstructed': True}
                rows.append(row)
                if record.get('error_class') not in ('infra_failure', 'cleanup_failure'):
                    raw_extras.append(row)
        for row in rows:
            task = row['task_id']
            if row['record'].get('error_class') in ('infra_failure', 'cleanup_failure'):
                if row['attempt'] >= infra.get(task, {}).get('attempt', 0):
                    infra[task] = row
            elif task in retained:
                raise ValueError('Duplicate valid BIRD evidence, never choose by score.')
            else:
                retained[task] = row
    infra = {t: row for t, row in infra.items() if t not in retained}
    def journal(path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps(row, ensure_ascii=True) + '\n' for row in rows), encoding='utf-8')
    extra_ids = {row['task_id'] for row in raw_extras}
    journal(output / 'bird/retained-records.jsonl',
            [row for task, row in retained.items() if task not in extra_ids])
    journal(output / 'bird/records.jsonl', list(infra.values()) + raw_extras)
    valid_spider = [j for j in jobs if j.get('quality_valid')]
    excluded = {j['task_id'] for j in jobs if j['state'] == 'preflight_blocked' or j.get('scorer_error')}
    pending = [j['task_id'] for j in jobs if not j.get('quality_valid') and j['task_id'] not in excluded]
    formal.write(output / 'retained_spider_valid.json', valid_spider)
    formal.write(output / 'spider_jobs.json', [{'task_id': t, 'profile': 'enhanced'} for t in pending])
    plan.update(replicate=2, independent_replicate=False, continuation_from=str(last),
        recovery_launcher_sha256=formal.digest(Path(__file__)),
        metadata_read_overrides=overrides, recovered_summary_hashes=evidence,
        opening_quota=campaign_plan['opening_quota'], shared_budget_origin=None,
        runtime_guard_revisions=changes, trial_memory_limit_mib=8192,
        bird_prior_valid_retained=len(retained), spider_prior_valid_retained=len(valid_spider),
        spider_pending=len(pending), original_files_overwritten=False,
        billing_policy='Cumulative total_used, invariant to new credit grants')
    if kind:
        plan['active_benchmarks'] = [kind]
    formal.write(output / 'manifest.json', plan)
    formal.write(output / 'recovery_inventory.json', {
        'bird_retained': len(retained), 'spider_retained': len(valid_spider),
        'spider_correct': sum(j['score'] for j in valid_spider),
        'spider_pending': pending, 'spider_excluded': sorted(excluded),
        'available_usd': quota['total_available'] / 500000, 'campaign_spent_usd': spent})
    stopped()
    print(json.dumps(formal.read(output / 'recovery_inventory.json')))


def run(output):
    stopped()
    with (output / 'recovery-admission.lock').open('x') as lock:
        lock.write(str(__import__('os').getpid()))
    plan = formal.read(output / 'manifest.json')
    if formal.digest(Path(__file__)) != plan['recovery_launcher_sha256']:
        raise ValueError('Recovery launcher changed after preparation.')
    for source, digest in plan['recovered_summary_hashes'].items():
        if formal.digest(Path(source)) != digest:
            raise ValueError('Recovered result evidence changed.')
    import os
    os.environ['TABLEFLOW_TRIAL_MEMORY_LIMIT_MIB'] = '8192'
    formal.common.credentials()
    if 'bird' in plan.get('active_benchmarks', ['bird', 'spider']):
        sys.path.insert(0, str(output / 'bird/runtime'))
        import run_comparison as bird
        bird.start_service(output / 'bird', 1, 10400)
        subprocess.run([sys.executable, str(output / 'bird/runtime/preflight_official.py'),
                        '--output', str(output / 'bird')], cwd=formal.ROOT, check=True)
    formal.run(output)
    auditor.audit(output)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--campaign', required=True, type=Path)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--kind', choices=['bird', 'spider'])
    args = parser.parse_args()
    (prepare(args.campaign.resolve(), args.output.resolve(), args.kind) if args.prepare_only
     else run(args.output.resolve()))
