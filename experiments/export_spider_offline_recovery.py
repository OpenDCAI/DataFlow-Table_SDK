"""Export closed zero-inference recovery checks, never benchmark correctness."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import run_claude_our_formal as formal


def trial_evidence(directory):
    report_path = directory / 'preflight.json'
    guard_path = directory.with_name(directory.name + '_guard.json')
    phase = formal.read(directory / 'preflight_phase.json')
    report, guard = formal.read(report_path), formal.read(guard_path)
    config = formal.read(directory / 'trial_config.json')
    if (phase.get('phase') != 'closed' or guard.get('status') != 'exited'
            or guard.get('child_exit_code') != 0 or not guard.get('assigned_before_execution')
            or guard.get('memory_limit_notification_received') or report.get('model_calls') != 0
            or not config.get('preflight_only')):
        raise ValueError('Only closed, guarded, zero-model preflights can be exported here.')
    bridge = report.get('data_bridge', [])
    if not bridge or any(row.get('roundtrip_mismatches') != 0 for row in bridge):
        raise ValueError('The full relation bridge must retain exact round-trip verification.')
    if not report.get('ready_for_model') or not report.get('real_entry_offline_execution_success'):
        raise ValueError('Offline readiness is not verified by this preflight.')
    if report['sources'] != config['sources'] or report['harness_sources'] != config['harness_sources']:
        raise ValueError('Preflight/config source fingerprints disagree.')
    return {'task_id': report['task_id'], 'model_calls': 0,
        'ready_for_model': True, 'benchmark_score': None,
        'official_gold_self_match': report['official_gold_self_match'],
        'dbt_parse_returncode': report['dbt_parse_returncode'],
        'bridge_relations': bridge, 'bridge_relation_count': len(bridge),
        'sum_relation_rows_not_distinct_entities': sum(row['rows'] for row in bridge),
        'input_scope_probe': report['input_scope_probe'],
        'provided_relation_probe': report['provided_relation_probe'],
        'module_generation_policy': report['module_generation_policy'],
        'guard': guard, 'sources': report['sources'], 'harness_sources': report['harness_sources'],
        'preflight_sha256': formal.digest(report_path), 'guard_sha256': formal.digest(guard_path),
        'trial_config_sha256': formal.digest(directory / 'trial_config.json')}


def failed_trial_evidence(directory):
    guard_path = directory.with_name(directory.name + '_guard.json')
    phase_path = directory / 'preflight_phase.json'
    guard, phase = formal.read(guard_path), formal.read(phase_path)
    config = formal.read(directory / 'trial_config.json')
    if (guard.get('status') not in {'exited', 'resource_limit'}
            or guard.get('child_exit_code') in (None, 0) or phase.get('model_calls') != 0
            or not config.get('preflight_only')):
        raise ValueError('A closed failed offline attempt is required, not a running process.')
    log = directory.with_name(directory.name + '.log')
    return {'task_id': config['task_id'], 'model_calls': 0, 'benchmark_score': None,
        'last_phase': phase['phase'], 'guard': guard,
        'module_generation_policy': config['module_generation_policy'],
        'guard_sha256': formal.digest(guard_path), 'phase_sha256': formal.digest(phase_path),
        'trial_config_sha256': formal.digest(directory / 'trial_config.json'),
        'console_log_sha256': formal.digest(log) if log.is_file() else None,
        'interpretation': 'A failed offline attempt remains disclosed; no inferred model error or score.'}


def export(trials, tests, output, failed_trials=()):
    if output.exists():
        raise ValueError('Use a fresh immutable public evidence path.')
    suites = ET.parse(tests).getroot()
    suites = [suites] if suites.tag == 'testsuite' else list(suites.iter('testsuite'))
    counts = {key: sum(int(suite.attrib.get(key, 0)) for suite in suites)
              for key in ('tests', 'errors', 'failures', 'skipped')}
    if not counts['tests'] or counts['errors'] or counts['failures']:
        raise ValueError('A passing recorded test run is required.')
    rows = [trial_evidence(path.resolve(strict=True)) for path in trials]
    if len({row['task_id'] for row in rows}) != len(rows):
        raise ValueError('Duplicate task checks cannot inflate the evidence count.')
    result = {'kind': 'offline_compatibility_and_resource_readiness_not_benchmark_scores',
        'created_utc': datetime.now(timezone.utc).isoformat(), 'model_calls': 0,
        'original_results_changed': False, 'tests': {**counts, 'junit_sha256': formal.digest(tests)},
        'checks': rows, 'failed_offline_attempts': [failed_trial_evidence(path) for path in failed_trials],
        'interpretation': 'Deterministic preflight readiness only, not completed model tasks or accuracy gains. '
                          'The explicit bridge spill policy changes execution resources, not source rows, '
                          'prompts, model-call limits or SQL answers. Original results remain untouched.'}
    formal.write(output, result)
    print(json.dumps({'output': str(output), 'tests': counts,
                      'tasks': [row['task_id'] for row in rows], 'model_calls': 0}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trial', type=Path, required=True, action='append')
    parser.add_argument('--tests', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--failed-trial', type=Path, action='append', default=[])
    args = parser.parse_args()
    export(args.trial, args.tests, args.output, args.failed_trial)
