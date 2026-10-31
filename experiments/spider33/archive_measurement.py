"""Seal terminal evidence before changing shared runtime; never starts models."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import zipfile


ROOT = Path(__file__).resolve().parents[2]


def archive(output):
    manifest = json.loads((output / 'experiment_manifest.json').read_text(encoding='utf-8'))
    pilot = 'pilot_tasks' in manifest
    queue = output / ('pilot' if pilot else 'cohort')
    progress = json.loads((queue / 'progress.json').read_text(encoding='utf-8'))
    report = json.loads((output / ('pilot_report.json' if pilot else 'cohort_report.json')).read_text(encoding='utf-8'))
    if progress['state'] == 'running' or progress['workers_active']:
        raise ValueError('Do not seal a running measurement.')
    destination = output / 'terminal_runtime_evidence.zip'
    receipt = output / 'terminal_audit.json'
    if destination.exists() or receipt.exists():
        raise ValueError('Terminal evidence already exists; never overwrite.')
    for relative, expected in manifest['runtime_hashes'].items():
        path = (ROOT / relative).resolve()
        if not path.is_relative_to(ROOT) or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError('Runtime drift before terminal archival: ' + relative)
    for path in queue.glob('*/trial/summary.json'):
        summary = json.loads(path.read_text(encoding='utf-8'))
        hashes = {name.replace('\\', '/'): digest for name, digest in
                  summary['record']['metadata'].get('module_source_hashes', {}).items()}
        if summary['record'].get('error_class') != 'infra_failure' and hashes != manifest['source_hashes']:
            raise ValueError('Recorded product source differs from the archived snapshot: ' + str(path))
    with zipfile.ZipFile(destination, 'x', zipfile.ZIP_DEFLATED) as bundle:
        for relative in manifest['runtime_hashes']:
            bundle.write(ROOT / relative, relative)
    with zipfile.ZipFile(destination) as bundle:
        for relative, expected in manifest['runtime_hashes'].items():
            if hashlib.sha256(bundle.read(relative)).hexdigest() != expected:
                raise ValueError('Archive verification failed: ' + relative)
    result = {'sealed_utc': datetime.now(timezone.utc).isoformat(), 'model_calls': 0,
        'state': progress['state'], 'workers_active': 0,
        'comparison_scope': 'pilot' if pilot else 'fixed_cohort',
        'fixed_cohort': len(manifest['pilot_tasks']) if pilot else report['fixed_denominator'],
        'valid_outcomes': sum(not row['score_errors'] and row['agent_error'] != 'infra_failure'
                              for row in report['rows']) if pilot else report['valid_outcomes'],
        'official_correct': sum(row['correct'] for row in report['rows']) if pilot else report['official_correct'],
        'target_verified': False if pilot else report['target_verified'],
        'requests_within_budget': all(row['requests'] <= manifest['shared_request_limit'] for row in report['rows'])
                                 if pilot else report['requests_within_budget'],
        **({'official_correct_by_profile': {name: totals.get('correct', 0) for name, totals in report['totals'].items()}}
           if pilot else {}),
        'runtime_hashes_verified_in_archive': len(manifest['runtime_hashes']),
        'archive_sha256': hashlib.sha256(destination.read_bytes()).hexdigest(),
        'accounting': json.loads((output / 'pilot_accounting.json').read_text(encoding='utf-8')),
        'circuit_breaker': progress['circuit_breaker'], 'usage': progress['usage'],
        'conclusion': 'This receipt does not establish the full-cohort quality target. '
                      'No automatic completion, answer union or paid retry is authorized by this receipt.'}
    receipt.write_text(json.dumps(result, indent=2), encoding='utf-8')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'runs/spider33_20261022/frozen_cohort_r1')
    args = parser.parse_args()
    result = archive(args.output.resolve())
    print(json.dumps({key: result[key] for key in ('state', 'valid_outcomes', 'official_correct',
                                                'runtime_hashes_verified_in_archive', 'target_verified')}))
