"""Replay only saved request construction, never generation or answer selection."""

import json
from pathlib import Path

import prepare_worklist_validation as prep
import report_ordering_progress_audited as audit
from worklist_calculation_context import snapshot_supplied_calculations
from worklist_metric_index_context import bounded_index_packet

OUTPUT = prep.ROOT / 'runs/spider33_20261027/metric_index_observed_applicability_r1.json'


def classify_packet(packet, definitions):
    context = json.loads(packet['semantic_context'])
    reference = context.get('related_calculation_definitions')
    if not reference or not reference.get('documents'):
        return {'changed': False, 'reason': 'no_selected_reference'}
    indexed = bounded_index_packet(reference, packet.get('required_columns') or [], definitions)
    if indexed is None:
        return {'changed': False, 'reason': 'index_does_not_fit_or_is_unresolved'}
    result = {'changed': True, 'reason': 'bounded_index_would_enter_generation',
              'reference_characters_before': len(json.dumps(reference, ensure_ascii=False)),
              'reference_characters_after': len(json.dumps(indexed, ensure_ascii=False)),
              'full_reference_sql_retained': all(left['sql'] == right['sql']
                  for left, right in zip(reference['documents'], indexed['documents']))}
    if not result['full_reference_sql_retained']:
        raise ValueError('Index replay changed original supplied SQL.')
    return result


def main():
    source = audit.collect()
    rows = []
    public = prep.ROOT / 'external/spider2-upstream/spider2-dbt/examples'
    for job in source['jobs']:
        trial = Path(job['segment']) / 'paid_controller' / job['id'] / 'trial'
        row = {'task_id': job['task_id'], 'current_valid_outcome': job['valid_outcome'],
               'model_calls': 0, 'request_checks': []}
        summary_path = trial / 'summary.json'
        if not summary_path.is_file() or not job['valid_outcome']:
            row['classification'] = 'unknown_unfinished_or_infrastructure'
            rows.append(row)
            continue
        summary = prep.read(summary_path)
        calls = (summary.get('record', {}).get('metadata') or {}).get('extraction_module_calls') or []
        if not calls:
            row['classification'] = ('observed_unaffected_no_module_generation' if job.get('model_requests') == 0
                                     else 'unknown_no_module_request_receipts')
            rows.append(row)
            continue
        definitions, reason = snapshot_supplied_calculations(public / job['task_id'])
        if reason:
            row.update(classification='unknown_public_snapshot', reason=reason)
            rows.append(row)
            continue
        unknown = False
        for call in calls:
            receipt = call.get('module_request') or {}
            relative = receipt.get('snapshot_path')
            if not relative:
                unknown = True
                break
            path = (trial / 'module-artifacts' / relative).resolve()
            if (not path.is_relative_to((trial / 'module-artifacts').resolve()) or not path.is_file()
                    or prep.digest(path) != receipt['sha256']):
                raise ValueError('Saved module request identity mismatch: ' + job['task_id'])
            packet = prep.read(path)
            result = classify_packet(packet, definitions)
            row['request_checks'].append({'model_path': packet['model_path'],
                                         'original_request_sha256': receipt['sha256'], **result})
        row['classification'] = ('observed_changed' if any(r['changed'] for r in row['request_checks'])
                                 else 'unknown_missing_request_receipt' if unknown else 'observed_unaffected_requests')
        rows.append(row)
    report = {'checked_utc': audit.recovery.now(), 'model_calls': 0, 'api_cost_usd': 0,
        'candidate_source_hashes': {name: prep.digest(Path(__file__).with_name(name)) for name in (
            'supplied_metric_slices.py', 'worklist_metric_index_context.py')},
        'observed_affected_tasks': [r['task_id'] for r in rows if r['classification'] == 'observed_changed'],
        'observed_unaffected_tasks': [r['task_id'] for r in rows if r['classification'].startswith('observed_unaffected')],
        'unknown_tasks': [r['task_id'] for r in rows if r['classification'].startswith('unknown')],
        'scope': 'Only saved actual call paths. Not a guarantee about all future agent paths, '
                 'not a new accuracy result and not permission to cherry-pick historical answers.',
        'rows': rows}
    prep.write(OUTPUT, report)
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}, indent=2))


if __name__ == '__main__':
    main()
