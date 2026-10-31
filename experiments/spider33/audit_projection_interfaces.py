"""Observe explicit caller/module column drift without treating drafts as truth."""

import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from tableflow.extraction.core.output_contract import declared_projection_columns


def audit(trials):
    rows = []
    for trial in sorted(trials):
        path = trial / 'summary.json'
        if not path.is_file():
            continue
        summary = json.loads(path.read_text(encoding='utf-8'))
        calls = summary['record'].get('metadata', {}).get('extraction_module_calls') or []
        for index, call in enumerate(calls):
            receipt = call.get('module_request') or {}
            name = receipt.get('snapshot_path')
            if not name:
                continue
            packet_file = (trial / 'module-artifacts' / name.replace('\\', '/')).resolve()
            if not packet_file.is_relative_to((trial / 'module-artifacts').resolve()):
                raise ValueError('Unowned module request snapshot.')
            raw = packet_file.read_bytes()
            if hashlib.sha256(raw).hexdigest() != receipt['sha256']:
                raise ValueError('Original request capture changed.')
            packet = json.loads(raw)
            context = json.loads(packet['semantic_context'])
            expected = declared_projection_columns(context.get('untrusted_sql_proposal'))
            observed = declared_projection_columns(call.get('last_sql'))
            if packet.get('required_columns') or not expected or not observed:
                continue
            rows.append({'task_id': summary['task_id'], 'call_index': index,
                'model_path': call['model_path'], 'caller_projection': expected, 'module_projection': observed,
                'missing_caller_columns': sorted(set(expected) - set(observed)),
                'capture_sha256': receipt['sha256'],
                'drift': not {name.casefold() for name in expected}.issubset(
                    {name.casefold() for name in observed})})
    return {'kind': 'posthoc_explicit_projection_drift_not_correctness', 'model_calls': 0, 'api_cost_usd': 0,
        'comparable_no_public_column_calls': len(rows), 'calls_with_drift': sum(row['drift'] for row in rows),
        'tasks_with_drift': sorted({row['task_id'] for row in rows if row['drift']}), 'rows': rows,
        'scope': 'Caller drafts can be wrong. Shape drift is observed, not proof of business error. '
                 'Wildcard or unparseable outputs are unknown, never assumed conforming.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trials-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = audit(args.trials_root.glob('*/trial') if list(args.trials_root.glob('*/trial'))
                   else args.trials_root.iterdir())
    destination = args.output.resolve()
    if destination.exists() or not destination.is_relative_to(ROOT / 'runs'):
        raise SystemExit('Fresh owned output required.')
    destination.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))
