"""Posthoc aggregate diagnostics only; no model generation or score merging."""

import hashlib
import json
from pathlib import Path

import profile_fresh_failures as diagnosis

ROOT = Path(__file__).resolve().parents[2]


def main():
    source = ROOT / 'runs/spider33_20261025/asana_transport600_one_r1'
    output = source / 'posthoc_aggregate_diagnostic.json'
    if output.exists():
        raise ValueError('Do not rerun a closed diagnostic.')
    run = json.loads((source / 'paid_execution/report.json').read_text(encoding='utf-8'))
    if run['state'] != 'completed' or len(run['jobs']) != 1 or run['jobs'][0]['http_errors']:
        raise ValueError('One closed transport-valid candidate required.')
    trial = source / 'trials/contract_first'
    candidate = trial / 'submission/asana001/asana.duckdb'
    before = hashlib.sha256(candidate.read_bytes()).hexdigest()
    diagnosis.SOURCE = trial / 'summary.json'
    row = {'task_id': 'asana001', 'success': run['jobs'][0]['score']['correct'],
           'submission_count': run['jobs'][0]['score']['submitted'], 'trial_directory': str(trial)}
    result = diagnosis.profile(row)
    if hashlib.sha256(candidate.read_bytes()).hexdigest() != before:
        raise ValueError('Closed candidate changed during diagnostics.')
    result.update(reference_values_exported=False, model_inputs_modified=False,
                  original_candidate_sha256=before, historical_scores_merged=False)
    output.write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
