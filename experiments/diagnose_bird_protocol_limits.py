"""Offline, content-free evidence for final JSON failures in a frozen BIRD run."""

import argparse
from collections import Counter
from pathlib import Path

import resume_bird_formal as recovery

formal = recovery.formal
auditor = recovery.auditor


def classify(receipt, snapshot):
    choices = snapshot.get('choices') or []
    if len(choices) != 1 or snapshot.get('saved_text_truncated'):
        raise ValueError('A complete, single-choice response snapshot is required.')
    choice = choices[0]
    return {'last_request_max_tokens': receipt.get('max_tokens'),
            'finish_reason': choice.get('finish_reason'),
            'content_characters': choice.get('content_characters'),
            'usage_known': receipt.get('usage_known') is True,
            'http_status': receipt.get('http_status'),
            'reported_model': receipt.get('reported_model')}


def diagnose(root, output):
    if output.exists():
        raise ValueError('A new diagnostic artifact path is required.')
    plan = formal.read(root / 'manifest.json')
    cohort = formal.read(root / 'bird/runtime.json')['task_ids']
    rows = recovery.retained_records(root, set(cohort))
    paths = {}
    for segment in auditor.linked_roots(root):
        for path in (segment / 'bird/trials').rglob('receipts.jsonl'):
            if path.parent.name == 'agent':
                paths[path.parent.parent.parent.name] = path
    witnesses, counters = [], Counter()
    for task, row in rows.items():
        record = row['record']
        if 'valid JSON action object' not in str(record.get('error')):
            continue
        path = paths.get(task)
        if path is None:
            raise ValueError('Missing original failed-attempt ledger.')
        if path.parent.parent.name != f"attempt-{row['attempt']:02}":
            raise ValueError('Snapshot does not belong to the accepted attempt.')
        malformed = []
        receipts = auditor.events(path, malformed)
        if malformed or not receipts:
            raise ValueError('Malformed or empty failed-attempt ledger.')
        receipt = receipts[-1]
        if receipt['task_id'] != task or receipt['requested_model'] != plan['model']:
            raise ValueError('Response model/task differs from the frozen run.')
        snapshot_path = (path.parent / receipt['response_snapshot']).resolve()
        if (not snapshot_path.is_relative_to(path.parent.resolve())
                or formal.digest(snapshot_path) != receipt['response_snapshot_sha256']):
            raise ValueError('Response snapshot location or digest changed.')
        evidence = classify(receipt, formal.read(snapshot_path))
        counters['format_failures'] += 1
        counters['max_tokens_' + str(evidence['last_request_max_tokens'])] += 1
        counters['finish_' + str(evidence['finish_reason'])] += 1
        counters['empty_content' if evidence['content_characters'] == 0 else 'nonempty_content'] += 1
        witnesses.append({'task_id': task, 'attempt': row['attempt'],
            'attempt_id': receipt['attempt_id'], 'phase1_already_passed': bool(record.get('phase1_passed')),
            'response_sha256': formal.digest(snapshot_path), **evidence})
    result = {'model': plan['model'], 'replicate': plan['replicate'],
        'valid_outcomes_inspected': len(rows), 'counts': dict(counters), 'witnesses': witnesses,
        'model_calls_by_diagnostic': 0, 'historical_scores_changed': False,
        'limitation': 'Observed final-response truncation, not a counterfactual accuracy gain. '
                      'The frozen product repair-plan cap is unchanged; no alternate answer was generated. '
                      'Agent protocol failures must not be described as solely SQL reasoning failures.'}
    formal.write(output, result)
    print(dict(counters))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    diagnose(args.root.resolve(), args.output.resolve())
