"""Close a balance-read interrupted probe using durable ledgers, not a new API call."""

from pathlib import Path

import prepare_worklist_validation as prep
import run_contract_pair as pair

ROOT = prep.ROOT
RUN = ROOT / 'runs/spider33_20261025/app_reporting_declared_dependencies_one_r1'


def close():
    report = prep.read(RUN / 'paid_execution/report.json')
    if report.get('state') != 'stopped_with_error' or report.get('error_type') != 'HTTPError':
        raise ValueError('Only the observed stopped balance-read diagnostic is covered.')
    trial = RUN / 'trials/contract_first'
    starts, ends = pair.events(trial, 'attempt-starts'), pair.events(trial, 'usage-ledger')
    missing = sorted({row['attempt_id'] for row in starts} - {row['attempt_id'] for row in ends})
    baseline = prep.read(ROOT / 'runs/spider33_20261025/worklist_validation_unstarted_continuation_r1/paid_controller/app_reporting001__enhanced/trial/summary.json')
    baseline_calls = baseline['record']['metadata']['extraction_module_calls'][:len(ends)]
    tokens = lambda name: sum((row.get('usage') or {}).get(name, 0) for row in ends)
    result = {'state': 'inconclusive_balance_endpoint_rate_limited', 'model_calls_started': len(starts),
        'model_calls_terminal': len(ends), 'missing_attempt_ids': missing,
        'known_usage_responses': sum(bool(row.get('usage_known')) for row in ends),
        'model_http_statuses': [row.get('http_status') for row in ends],
        'input_tokens': tokens('prompt_tokens'), 'output_tokens': tokens('completion_tokens'),
        'official_submission_and_score_available': (trial / 'summary.json').is_file(),
        'no_model_error_inferred_from_balance_http429': True,
        'no_paid_retry_or_automatic_expansion': True,
        'cached_account_delta_in_old_report_is_not_final_cost': report.get('observed_account_delta_usd'),
        'per_request_dollar_cost': None, 'account_scope_includes_concurrent_formal_tasks': True,
        'same_first_module_calls_baseline_input_tokens': sum(row.get('input_tokens', 0) for row in baseline_calls),
        'same_first_module_calls_baseline_output_tokens': sum(row.get('output_tokens', 0) for row in baseline_calls),
        'scope': 'Three completed module generations only. No full task score, accuracy improvement or latency gain inferred.'}
    prep.write(RUN / 'interruption_accounting.json', result)
    print(__import__('json').dumps(result))


if __name__ == '__main__':
    close()
